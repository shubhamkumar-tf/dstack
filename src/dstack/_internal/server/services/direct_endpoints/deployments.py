"""Create/kill Direct-Origin deployments (preflight → submit_run → URL)."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.configurations import ServiceConfiguration
from dstack._internal.core.models.direct_endpoints import (
    DirectEndpointState,
    DirectOriginDeploymentCreateRequest,
    DirectOriginDeploymentInfo,
    DirectOriginDeploymentKillResponse,
    DirectOriginDeploymentStatus,
    DirectOriginMachineStatus,
)
from dstack._internal.core.models.profiles import CreationPolicy, InstanceHostnameSelector, Profile
from dstack._internal.core.models.runs import RunSpec
from dstack._internal.server.models import (
    DirectEndpointDnsModel,
    DirectEndpointModel,
    DirectOriginDeploymentModel,
    DirectOriginMachineModel,
    ProjectModel,
    UserModel,
)
from dstack._internal.server.services import users as users_services
from dstack._internal.server.services.direct_endpoints.activation import teardown_endpoint_infra
from dstack._internal.server.services.direct_endpoints.artifact_store import get_artifact_store
from dstack._internal.server.services.direct_endpoints.deploy_profiles import get_profile
from dstack._internal.server.services.direct_endpoints.errors import (
    DirectEndpointNotFound,
    DirectOriginError,
)
from dstack._internal.server.services.direct_endpoints.lifecycle import (
    force_release_direct_endpoint,
)
from dstack._internal.server.services.direct_endpoints.machine_fleet_link import (
    ensure_machine_fleet_link_or_error,
    link_machine_to_fleet_instance,
)
from dstack._internal.server.services.direct_endpoints.machines import (
    _get_pem,
    get_machine,
)
from dstack._internal.server.services.direct_endpoints.preflight import (
    append_deployment_log,
    get_deployment_logs_text,
    run_preflight_on_machine,
)
from dstack._internal.server.services.runs import stop_runs, submit_run
from dstack._internal.server.services.runs.spec import validate_run_spec_and_set_defaults
from dstack._internal.utils.common import get_current_datetime

logger = logging.getLogger(__name__)

DEPLOY_ACTIVE_TIMEOUT_SECONDS = 600
DEPLOY_POLL_INTERVAL_SECONDS = 3


def serialize_deployment(dep: DirectOriginDeploymentModel) -> DirectOriginDeploymentInfo:
    return DirectOriginDeploymentInfo(
        deployment_id=dep.id,
        profile_id=dep.profile_id,
        machine_id=dep.machine_id,
        status=DirectOriginDeploymentStatus(dep.status),
        run_name=dep.run_name,
        run_id=dep.run_id,
        endpoint_id=dep.endpoint_id,
        public_url=dep.public_url,
        hostname=dep.hostname,
        preflight_exit_code=dep.preflight_exit_code,
        error=dep.error,
        created_at=dep.created_at,
        updated_at=dep.updated_at,
        finished_at=dep.finished_at,
    )


async def get_deployment(
    session: AsyncSession,
    project: ProjectModel,
    deployment_id: uuid.UUID,
) -> DirectOriginDeploymentModel:
    dep = await session.get(DirectOriginDeploymentModel, deployment_id)
    if dep is None or dep.project_id != project.id:
        raise DirectEndpointNotFound(f"Deployment {deployment_id} not found")
    return dep


async def list_deployments(
    session: AsyncSession,
    project: ProjectModel,
) -> List[DirectOriginDeploymentModel]:
    result = await session.execute(
        select(DirectOriginDeploymentModel)
        .where(DirectOriginDeploymentModel.project_id == project.id)
        .order_by(DirectOriginDeploymentModel.created_at.desc())
    )
    return list(result.scalars().all())


def _build_service_configuration(
    *,
    image: str,
    port: int,
    configuration: dict,
    run_name: Optional[str],
    machine_ip: str,
    fleet_name: Optional[str],
) -> ServiceConfiguration:
    extras = dict(configuration or {})
    env = extras.pop("env", None)
    data = {
        "type": "service",
        "name": run_name,
        "image": image,
        "port": port,
        "gateway": False,
        "auth": False,
        "direct_endpoints": {
            "enabled": True,
            "mode": "per-replica",
        },
        "creation_policy": CreationPolicy.REUSE.value,
        "instances": [InstanceHostnameSelector(hostname=machine_ip)],
        "retry": False,
    }
    if fleet_name:
        data["fleets"] = [fleet_name]
    if env:
        data["env"] = env
    # Merge remaining extras carefully
    for key, value in extras.items():
        if key in ("type", "gateway", "direct_endpoints", "instances", "creation_policy"):
            continue
        data[key] = value
    return ServiceConfiguration.model_validate(data)


async def create_deployment(
    session: AsyncSession,
    user: UserModel,
    project: ProjectModel,
    body: DirectOriginDeploymentCreateRequest,
) -> DirectOriginDeploymentInfo:
    profile = await get_profile(session, project, body.profile_id)
    machine = await get_machine(session, project, body.machine_id)
    if machine.status != DirectOriginMachineStatus.READY.value or not machine.direct_origin_capable:
        raise DirectOriginError(
            f"Machine {body.machine_id} is not ready for deploy (status={machine.status})"
        )
    await ensure_machine_fleet_link_or_error(session, project, machine)
    await link_machine_to_fleet_instance(session, project, machine)

    if not profile.preflight_script_path or not get_artifact_store().exists(
        profile.preflight_script_path
    ):
        raise DirectOriginError("Profile has no preflight script stored")

    script = get_artifact_store().read_text(profile.preflight_script_path)
    pem = _get_pem(machine)

    dep = DirectOriginDeploymentModel(
        id=uuid.uuid4(),
        project_id=project.id,
        profile_id=profile.id,
        machine_id=machine.machine_id,
        status=DirectOriginDeploymentStatus.PREFLIGHT.value,
        created_at=get_current_datetime(),
        updated_at=get_current_datetime(),
    )
    session.add(dep)
    await session.commit()

    # Network: preflight (outside long DB work)
    exit_code, log = run_preflight_on_machine(
        machine=machine,
        private_key_pem=pem,
        script=script,
        deployment_id=dep.id,
        timeout_seconds=int(profile.preflight_timeout_seconds or 1800),
    )

    dep = await get_deployment(session, project, dep.id)
    dep.preflight_exit_code = exit_code
    await append_deployment_log(
        session, deployment_id=dep.id, phase="preflight", body=log, chunk_index=0
    )

    if exit_code != 0:
        dep.status = DirectOriginDeploymentStatus.FAILED.value
        dep.error = f"preflight failed with exit code {exit_code}"
        dep.updated_at = get_current_datetime()
        dep.finished_at = get_current_datetime()
        await session.commit()
        return serialize_deployment(dep)

    dep.status = DirectOriginDeploymentStatus.DEPLOYING.value
    dep.updated_at = get_current_datetime()
    await session.commit()

    try:
        if not user.ssh_public_key:
            await users_services.refresh_ssh_key(session=session, actor=user)
            await session.refresh(user)

        try:
            configuration = json.loads(profile.configuration_json or "{}")
        except json.JSONDecodeError:
            configuration = {}

        assert machine.public_ipv4 is not None
        service_cfg = _build_service_configuration(
            image=profile.image,
            port=int(profile.port),
            configuration=configuration,
            run_name=body.run_name,
            machine_ip=machine.public_ipv4,
            fleet_name=machine.linked_fleet_name,
        )
        run_spec = RunSpec(
            configuration=service_cfg,
            profile=Profile(name="direct-origin-deploy"),
            ssh_key_pub=user.ssh_public_key or "",
        )
        validate_run_spec_and_set_defaults(user, run_spec)

        run = await submit_run(
            session=session,
            user=user,
            project=project,
            run_spec=run_spec,
        )

        dep = await get_deployment(session, project, dep.id)
        dep.run_name = run.run_spec.run_name
        dep.run_id = run.id
        dep.updated_at = get_current_datetime()
        await append_deployment_log(
            session,
            deployment_id=dep.id,
            phase="deploy",
            body=f"submitted run {dep.run_name} id={dep.run_id}",
            chunk_index=0,
        )
        await session.commit()
        # Do not hold the request DB session while waiting — background
        # pipelines need pool connections to provision and activate.
        run_id = dep.run_id
        run_name = dep.run_name
        deployment_id = dep.id
        await session.close()

        public_url, endpoint_id, hostname = await _wait_for_active_endpoint(
            project_id=project.id,
            run_id=run_id,
        )

        from dstack._internal.server.db import get_session_ctx

        async with get_session_ctx() as wait_session:
            dep = await get_deployment(wait_session, project, deployment_id)
            if public_url:
                dep.status = DirectOriginDeploymentStatus.ACTIVE.value
                dep.public_url = public_url
                dep.endpoint_id = endpoint_id
                dep.hostname = hostname
                dep.error = None
            else:
                dep.status = DirectOriginDeploymentStatus.FAILED.value
                dep.error = (
                    "timed out waiting for Direct-Origin endpoint to become ACTIVE "
                    f"(run={run_name})"
                )
                dep.finished_at = get_current_datetime()
            dep.updated_at = get_current_datetime()
            await wait_session.commit()
            return serialize_deployment(dep)
    except Exception as e:
        logger.exception("deploy failed for %s", dep.id)
        from dstack._internal.server.db import get_session_ctx

        async with get_session_ctx() as err_session:
            dep = await get_deployment(err_session, project, dep.id)
            dep.status = DirectOriginDeploymentStatus.FAILED.value
            dep.error = str(e)
            dep.updated_at = get_current_datetime()
            dep.finished_at = get_current_datetime()
            await append_deployment_log(
                err_session, deployment_id=dep.id, phase="deploy", body=str(e), chunk_index=1
            )
            await err_session.commit()
            return serialize_deployment(dep)


async def _wait_for_active_endpoint(
    *,
    project_id: uuid.UUID,
    run_id: Optional[uuid.UUID],
) -> tuple[Optional[str], Optional[uuid.UUID], Optional[str]]:
    if run_id is None:
        return None, None, None
    from dstack._internal.server.db import get_session_ctx

    deadline = asyncio.get_event_loop().time() + DEPLOY_ACTIVE_TIMEOUT_SECONDS
    while asyncio.get_event_loop().time() < deadline:
        async with get_session_ctx() as session:
            result = await session.execute(
                select(DirectEndpointModel).where(
                    DirectEndpointModel.project_id == project_id,
                    DirectEndpointModel.owner_run_id == run_id,
                    DirectEndpointModel.state == DirectEndpointState.ACTIVE.value,
                )
            )
            ep = result.scalar_one_or_none()
            if ep is not None:
                return f"https://{ep.hostname}/", ep.id, ep.hostname
        await asyncio.sleep(DEPLOY_POLL_INTERVAL_SECONDS)
    return None, None, None


async def kill_deployment(
    session: AsyncSession,
    user: UserModel,
    project: ProjectModel,
    deployment_id: uuid.UUID,
) -> DirectOriginDeploymentKillResponse:
    dep = await get_deployment(session, project, deployment_id)
    if dep.status == DirectOriginDeploymentStatus.KILLED.value:
        return DirectOriginDeploymentKillResponse(
            deployment_id=dep.id,
            status=DirectOriginDeploymentStatus.KILLED,
            run_stopped=True,
            dns_freed=True,
            route_removed=True,
        )

    dep.status = DirectOriginDeploymentStatus.KILLING.value
    dep.updated_at = get_current_datetime()
    await session.commit()

    run_stopped = False
    dns_freed = False
    route_removed = False
    errors: list[str] = []

    if dep.run_name:
        try:
            await stop_runs(
                session=session,
                user=user,
                project=project,
                runs_names=[dep.run_name],
                abort=False,
            )
            run_stopped = True
        except Exception as e:
            errors.append(f"stop_run: {e}")

    endpoint_id = dep.endpoint_id
    if endpoint_id is None and dep.run_id is not None:
        result = await session.execute(
            select(DirectEndpointModel).where(
                DirectEndpointModel.project_id == project.id,
                DirectEndpointModel.owner_run_id == dep.run_id,
            )
        )
        ep = result.scalar_one_or_none()
        if ep is not None:
            endpoint_id = ep.id

    if endpoint_id is not None:
        try:
            ep = await session.get(DirectEndpointModel, endpoint_id)
            dns = await session.get(DirectEndpointDnsModel, endpoint_id)
            record_id = dns.cloudflare_record_id if dns else None
            hostname = ep.hostname if ep else None
            generation = ep.generation if ep else 0
            route_revision = ep.route_revision if ep else 0
            machine_id = ep.machine_id if ep else dep.machine_id

            agent_base_url = None
            if machine_id:
                machine = await session.get(DirectOriginMachineModel, machine_id)
                if machine is not None:
                    agent_base_url = machine.agent_base_url

            await force_release_direct_endpoint(
                session,
                project,
                endpoint_id=endpoint_id,
                reason="deployment_kill",
            )
            await session.commit()

            if hostname:
                await teardown_endpoint_infra(
                    hostname=hostname,
                    origin_record_id=record_id,
                    generation=generation,
                    route_revision=route_revision,
                    agent_base_url=agent_base_url,
                )
                route_removed = True
                dns_freed = record_id is not None
        except Exception as e:
            logger.exception("kill teardown failed for %s", deployment_id)
            errors.append(f"teardown: {e}")

    dep = await get_deployment(session, project, deployment_id)
    dep.status = DirectOriginDeploymentStatus.KILLED.value
    dep.finished_at = get_current_datetime()
    dep.updated_at = get_current_datetime()
    if errors:
        dep.error = "; ".join(errors)
    await append_deployment_log(
        session,
        deployment_id=dep.id,
        phase="kill",
        body=(
            f"run_stopped={run_stopped} dns_freed={dns_freed} "
            f"route_removed={route_removed} errors={errors}"
        ),
        chunk_index=0,
    )
    await session.commit()
    return DirectOriginDeploymentKillResponse(
        deployment_id=dep.id,
        status=DirectOriginDeploymentStatus.KILLED,
        run_stopped=run_stopped,
        dns_freed=dns_freed,
        route_removed=route_removed,
        error="; ".join(errors) if errors else None,
    )


async def get_logs(
    session: AsyncSession,
    project: ProjectModel,
    deployment_id: uuid.UUID,
    phase: Optional[str] = None,
) -> str:
    await get_deployment(session, project, deployment_id)
    return await get_deployment_logs_text(session, deployment_id, phase=phase)
