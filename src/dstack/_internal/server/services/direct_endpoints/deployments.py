"""Create/kill Direct-Origin deployments (preflight → dstack apply_plan → URL)."""

from __future__ import annotations

import asyncio
import logging
import uuid
from types import SimpleNamespace
from typing import List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.direct_endpoints import (
    DirectEndpointState,
    DirectOriginDeploymentCreateRequest,
    DirectOriginDeploymentInfo,
    DirectOriginDeploymentKillResponse,
    DirectOriginDeploymentStatus,
    DirectOriginMachineStatus,
)
from dstack._internal.core.models.runs import ApplyRunPlanInput, RunSpec, RunStatus
from dstack._internal.server.db import get_session_ctx
from dstack._internal.server.models import (
    DirectEndpointDnsModel,
    DirectEndpointModel,
    DirectOriginDeploymentModel,
    DirectOriginMachineModel,
    ProjectModel,
    RunModel,
    UserModel,
)
from dstack._internal.server.services import users as users_services
from dstack._internal.server.services.direct_endpoints.activation import teardown_endpoint_infra
from dstack._internal.server.services.direct_endpoints.apply_config import (
    load_service_configuration_from_apply_yaml,
    parse_apply_yaml,
)
from dstack._internal.server.services.direct_endpoints.artifact_store import get_artifact_store
from dstack._internal.server.services.direct_endpoints.deploy_profiles import (
    get_profile,
    get_profile_apply_yaml,
)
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
    connect_machine,
    get_machine,
)
from dstack._internal.server.services.direct_endpoints.preflight import (
    append_deployment_log,
    get_deployment_logs_text,
    run_preflight_on_machine,
)
from dstack._internal.server.services.runs import apply_plan, stop_runs
from dstack._internal.utils.common import get_current_datetime, run_async

logger = logging.getLogger(__name__)

DEPLOY_ACTIVE_TIMEOUT_SECONDS = 600
DEPLOY_POLL_INTERVAL_SECONDS = 3

# Keep strong refs so asyncio tasks are not GC'd before completion.
_background_deploy_tasks: set[asyncio.Task] = set()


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


async def create_deployment(
    session: AsyncSession,
    user: UserModel,
    project: ProjectModel,
    body: DirectOriginDeploymentCreateRequest,
) -> DirectOriginDeploymentInfo:
    """
    Validate inputs, persist a PENDING deployment, and start background work.

    Background job: preflight → parse profile apply_yaml → ``runs.apply_plan``
    (same path as ``dstack apply``) → wait ACTIVE. Poll ``GET .../deployments/{id}``.
    """
    profile = await get_profile(session, project, body.profile_id)
    if not get_profile_apply_yaml(profile).strip():
        raise DirectOriginError(
            "Profile has no apply_yaml; recreate the profile with a `dstack apply` YAML"
        )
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

    dep = DirectOriginDeploymentModel(
        id=uuid.uuid4(),
        project_id=project.id,
        profile_id=profile.id,
        machine_id=machine.machine_id,
        status=DirectOriginDeploymentStatus.PENDING.value,
        created_at=get_current_datetime(),
        updated_at=get_current_datetime(),
    )
    session.add(dep)
    await session.commit()
    await session.refresh(dep)

    info = serialize_deployment(dep)
    _spawn_deployment_job(
        deployment_id=dep.id,
        user_id=user.id,
        project_id=project.id,
        run_name=body.run_name,
    )
    return info


def _spawn_deployment_job(
    *,
    deployment_id: uuid.UUID,
    user_id: uuid.UUID,
    project_id: uuid.UUID,
    run_name: Optional[str],
) -> None:
    task = asyncio.create_task(
        _run_deployment_job(
            deployment_id=deployment_id,
            user_id=user_id,
            project_id=project_id,
            run_name=run_name,
        ),
        name=f"direct-origin-deploy-{deployment_id}",
    )
    _background_deploy_tasks.add(task)
    task.add_done_callback(_background_deploy_tasks.discard)


async def _run_deployment_job(
    *,
    deployment_id: uuid.UUID,
    user_id: uuid.UUID,
    project_id: uuid.UUID,
    run_name: Optional[str],
) -> None:
    """Background: preflight → apply_plan (CLI apply cycle) → wait ACTIVE."""
    try:
        async with get_session_ctx() as session:
            project = await session.get(ProjectModel, project_id)
            user = await session.get(UserModel, user_id)
            if project is None or user is None:
                raise DirectOriginError("user or project not found for deploy job")
            dep = await get_deployment(session, project, deployment_id)
            profile = await get_profile(session, project, dep.profile_id)
            machine = await get_machine(session, project, dep.machine_id)
            script = get_artifact_store().read_text(profile.preflight_script_path)
            pem = _get_pem(machine)
            timeout_seconds = int(profile.preflight_timeout_seconds or 1800)

            dep.status = DirectOriginDeploymentStatus.PREFLIGHT.value
            dep.updated_at = get_current_datetime()
            await session.commit()
            await session.refresh(machine)
            machine_ssh = SimpleNamespace(
                public_ipv4=machine.public_ipv4,
                ssh_user=machine.ssh_user,
                ssh_port=machine.ssh_port,
            )

            exit_code, log = await run_async(
                run_preflight_on_machine,
                machine=machine_ssh,
                private_key_pem=pem,
                script=script,
                deployment_id=deployment_id,
                timeout_seconds=timeout_seconds,
            )

            dep = await get_deployment(session, project, deployment_id)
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
                return

            dep.status = DirectOriginDeploymentStatus.DEPLOYING.value
            dep.updated_at = get_current_datetime()
            await session.commit()
            await session.refresh(user)
            await session.refresh(profile)
            await session.refresh(machine)

            if not user.ssh_public_key:
                await users_services.refresh_ssh_key(session=session, actor=user)
                await session.refresh(user)

            apply_yaml = get_profile_apply_yaml(profile)
            if not apply_yaml.strip():
                raise DirectOriginError("profile apply_yaml is empty")

            if machine.direct_origin_capable:
                conn = await connect_machine(session, project, machine.machine_id)
                await session.refresh(machine)
                if conn.control_tunnel != "up":
                    raise DirectOriginError(
                        f"machine control tunnel not up after connect ({conn.control_tunnel})"
                    )

            service_cfg = load_service_configuration_from_apply_yaml(
                apply_yaml,
                run_name=run_name,
                fleet_name=machine.linked_fleet_name,
            )
            stop_names: set[str] = set()
            if run_name:
                stop_names.add(run_name)
            if service_cfg.name:
                stop_names.add(service_cfg.name)
            try:
                yaml_name = parse_apply_yaml(apply_yaml).get("name")
                if isinstance(yaml_name, str) and yaml_name.strip():
                    stop_names.add(yaml_name.strip())
            except DirectOriginError:
                pass
            for name in stop_names:
                try:
                    await stop_runs(
                        session=session,
                        user=user,
                        project=project,
                        runs_names=[name],
                        abort=True,
                    )
                except Exception:
                    pass
            if stop_names:
                await session.commit()
                await asyncio.sleep(12)
            # Same RunSpec shape the CLI builds for `dstack apply` (no synthetic config).
            run_spec = RunSpec(
                run_name=service_cfg.name,
                configuration=service_cfg,
                configuration_path=f"direct_origin/{profile.name}.dstack.yml",
                ssh_key_pub=user.ssh_public_key or "",
            )
            run = await apply_plan(
                session=session,
                user=user,
                project=project,
                plan=ApplyRunPlanInput(run_spec=run_spec),
                force=True,
            )

            dep = await get_deployment(session, project, deployment_id)
            dep.run_name = run.run_spec.run_name
            dep.run_id = run.id
            dep.updated_at = get_current_datetime()
            await append_deployment_log(
                session,
                deployment_id=dep.id,
                phase="deploy",
                body=f"applied run {dep.run_name} id={dep.run_id} (dstack apply_plan)",
                chunk_index=0,
            )
            await session.commit()
            run_id = dep.run_id
            submitted_run_name = dep.run_name

        public_url, endpoint_id, hostname = await _wait_for_active_endpoint(
            project_id=project_id,
            run_id=run_id,
        )

        async with get_session_ctx() as session:
            project = await session.get(ProjectModel, project_id)
            assert project is not None
            dep = await get_deployment(session, project, deployment_id)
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
                    f"(run={submitted_run_name})"
                )
                dep.finished_at = get_current_datetime()
            dep.updated_at = get_current_datetime()
            await session.commit()
    except Exception as e:
        logger.exception("background deploy failed for %s", deployment_id)
        try:
            async with get_session_ctx() as session:
                project = await session.get(ProjectModel, project_id)
                if project is None:
                    return
                dep = await get_deployment(session, project, deployment_id)
                dep.status = DirectOriginDeploymentStatus.FAILED.value
                dep.error = str(e)
                dep.updated_at = get_current_datetime()
                dep.finished_at = get_current_datetime()
                await append_deployment_log(
                    session, deployment_id=dep.id, phase="deploy", body=str(e), chunk_index=1
                )
                await session.commit()
        except Exception:
            logger.exception(
                "failed to persist deploy failure for %s", deployment_id
            )


async def _wait_for_active_endpoint(
    *,
    project_id: uuid.UUID,
    run_id: Optional[uuid.UUID],
) -> tuple[Optional[str], Optional[uuid.UUID], Optional[str]]:
    """
    Poll until Direct-Origin endpoint is ACTIVE.

    Raises DirectOriginError early if the underlying run reaches a terminal
    failure status so deploy does not wait the full timeout.
    """
    if run_id is None:
        return None, None, None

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

            run = await session.get(RunModel, run_id)
            if run is not None:
                status = RunStatus(run.status)
                if status in RunStatus.finished_statuses():
                    if status != RunStatus.DONE:
                        raw_reason = run.termination_reason
                        reason = (
                            raw_reason.value
                            if hasattr(raw_reason, "value")
                            else (raw_reason or status.value)
                        )
                        raise DirectOriginError(
                            f"run {run.run_name} finished as {status.value}"
                            f" ({reason}) before Direct-Origin became ACTIVE"
                        )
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
