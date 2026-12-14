"""Create/kill Direct-Origin deployments (preflight → host-agent container → URL)."""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from types import SimpleNamespace
from typing import List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.direct_endpoints import (
    DirectOriginDeploymentCreateRequest,
    DirectOriginDeploymentInfo,
    DirectOriginDeploymentKillResponse,
    DirectOriginDeploymentStatus,
    DirectOriginMachineStatus,
)
from dstack._internal.server.db import get_session_ctx
from dstack._internal.server.models import (
    DirectEndpointDnsModel,
    DirectEndpointModel,
    DirectOriginDeploymentModel,
    ProjectModel,
    UserModel,
)
from dstack._internal.server.services.direct_endpoints.activation import (
    activate_bound_endpoint,
    teardown_endpoint_infra,
)
from dstack._internal.server.services.direct_endpoints.allocation import allocate_direct_endpoint
from dstack._internal.server.services.direct_endpoints.apply_config import extract_image_and_port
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
    bind_direct_endpoint,
    force_release_direct_endpoint,
)
from dstack._internal.server.services.direct_endpoints.machines import (
    _get_pem,
    connect_machine,
    get_machine,
    resolve_agent_client_for_machine,
)
from dstack._internal.server.services.direct_endpoints.port_allocator import (
    allocate_host_port,
    parse_published_host_ports_from_inventory,
)
from dstack._internal.server.services.direct_endpoints.preflight import (
    append_deployment_log,
    get_deployment_logs_text,
    run_preflight_on_machine,
)
from dstack._internal.utils.common import get_current_datetime, run_async

logger = logging.getLogger(__name__)

# Keep strong refs so asyncio tasks are not GC'd before completion.
_background_deploy_tasks: set[asyncio.Task] = set()

_CONTAINER_NAME_RE = re.compile(r"[^a-zA-Z0-9_.-]+")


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
        container_id=dep.container_id,
        host_port=dep.host_port,
        private_target=dep.private_target,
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


def _container_name_for_deployment(
    *,
    run_name: Optional[str],
    deployment_id: uuid.UUID,
) -> str:
    raw = (run_name or f"dep-{deployment_id.hex[:12]}").strip().lower()
    cleaned = _CONTAINER_NAME_RE.sub("-", raw).strip("-.")
    if not cleaned:
        cleaned = f"dep-{deployment_id.hex[:12]}"
    # Docker name max ~63; keep prefix stable.
    return cleaned[:63]


async def create_deployment(
    session: AsyncSession,
    user: UserModel,
    project: ProjectModel,
    body: DirectOriginDeploymentCreateRequest,
) -> DirectOriginDeploymentInfo:
    """
    Validate inputs, persist a PENDING deployment, and start background work.

    Background job: preflight → allocate unique Direct-Origin hostname →
    host-agent container start on a unique loopback port → Caddy + CF DNS.
    Concurrent deploys on one machine do not use fleet blocks.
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

    if not profile.preflight_script_path or not get_artifact_store().exists(
        profile.preflight_script_path
    ):
        raise DirectOriginError("Profile has no preflight script stored")

    # Ensure control tunnel is reachable before accepting the deploy.
    conn = await connect_machine(session, project, machine.machine_id)
    await session.refresh(machine)
    if conn.control_tunnel != "up":
        raise DirectOriginError(
            f"machine control tunnel not up after connect ({conn.control_tunnel})"
        )

    dep = DirectOriginDeploymentModel(
        id=uuid.uuid4(),
        project_id=project.id,
        profile_id=profile.id,
        machine_id=machine.machine_id,
        run_name=body.run_name,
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
    """Background: preflight → allocate URL → start container → activate."""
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
            await session.refresh(profile)
            await session.refresh(machine)

            apply_yaml = get_profile_apply_yaml(profile)
            if not apply_yaml.strip():
                raise DirectOriginError("profile apply_yaml is empty")
            image, container_port = extract_image_and_port(apply_yaml)

            conn = await connect_machine(session, project, machine.machine_id)
            await session.refresh(machine)
            if conn.control_tunnel != "up":
                raise DirectOriginError(
                    f"machine control tunnel not up after connect ({conn.control_tunnel})"
                )

            agent, _agent_url = await resolve_agent_client_for_machine(
                session, machine.machine_id
            )
            if agent is None:
                raise DirectOriginError(
                    f"host-agent unavailable for machine {machine.machine_id}"
                )

            inventory_busy: set[int] = set()
            try:
                inv = await agent.list_containers()
                inventory_busy = parse_published_host_ports_from_inventory(
                    inv.get("containers") or []
                )
            except Exception:
                logger.warning(
                    "could not list containers for port allocation on %s",
                    machine.machine_id,
                    exc_info=True,
                )

            host_port = await allocate_host_port(
                session,
                machine_id=machine.machine_id,
                project_id=project.id,
                extra_busy=inventory_busy,
            )

            ep = await allocate_direct_endpoint(
                session,
                project,
                deployment_session_id=deployment_id,
                machine_id=machine.machine_id,
                owner_kind="managed_container",
            )
            await session.flush()

            container_name = _container_name_for_deployment(
                run_name=run_name or dep.run_name,
                deployment_id=deployment_id,
            )
            start_result = await agent.start_container(
                name=container_name,
                image=image,
                container_port=container_port,
                host_port=host_port,
                labels={
                    "dstack.deployment_id": str(deployment_id),
                    "dstack.endpoint_id": str(ep.id),
                    "dstack.machine_id": machine.machine_id,
                },
            )
            if not start_result.get("ok", True):
                raise DirectOriginError(
                    start_result.get("error") or "host-agent container start failed"
                )
            container_id = str(start_result.get("container_id") or "")
            private_target = str(
                start_result.get("private_target") or f"127.0.0.1:{host_port}"
            )

            origin_ip = machine.public_ipv4
            if not origin_ip:
                raise DirectOriginError("machine has no public_ipv4 for Direct-Origin DNS")

            await bind_direct_endpoint(
                session,
                project,
                endpoint_id=ep.id,
                expected_generation=ep.generation,
                private_http_target=private_target,
                machine_id=machine.machine_id,
                origin_ip=origin_ip,
                readiness_path="/",
            )
            await session.commit()

            await activate_bound_endpoint(
                session,
                project,
                ep.id,
                agent_client=agent,
                skip_public_verify=False,
            )
            await session.commit()

            ep = await session.get(DirectEndpointModel, ep.id)
            assert ep is not None

            dep = await get_deployment(session, project, deployment_id)
            dep.run_name = container_name
            dep.container_id = container_id or None
            dep.host_port = host_port
            dep.private_target = private_target
            dep.endpoint_id = ep.id
            dep.hostname = ep.hostname
            dep.public_url = f"https://{ep.hostname}/"
            dep.status = DirectOriginDeploymentStatus.ACTIVE.value
            dep.error = None
            dep.updated_at = get_current_datetime()
            await append_deployment_log(
                session,
                deployment_id=dep.id,
                phase="deploy",
                body=(
                    f"started container name={container_name} id={container_id} "
                    f"target={private_target} url={dep.public_url}"
                ),
                chunk_index=0,
            )
            await session.commit()
    except Exception as e:
        logger.exception("background deploy failed for %s", deployment_id)
        try:
            async with get_session_ctx() as session:
                project = await session.get(ProjectModel, project_id)
                if project is None:
                    return
                dep = await get_deployment(session, project, deployment_id)
                # Best-effort cleanup of a half-started container.
                if dep.run_name or dep.container_id:
                    try:
                        agent, _ = await resolve_agent_client_for_machine(
                            session, dep.machine_id
                        )
                        if agent is not None:
                            await agent.stop_container(
                                name=dep.run_name,
                                container_id=dep.container_id,
                            )
                    except Exception:
                        logger.warning(
                            "cleanup stop_container failed for %s",
                            deployment_id,
                            exc_info=True,
                        )
                if dep.endpoint_id is not None:
                    try:
                        await force_release_direct_endpoint(
                            session,
                            project,
                            endpoint_id=dep.endpoint_id,
                            reason="deploy_failed",
                        )
                    except Exception:
                        logger.warning(
                            "cleanup force_release failed for %s",
                            deployment_id,
                            exc_info=True,
                        )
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


async def kill_deployment(
    session: AsyncSession,
    user: UserModel,
    project: ProjectModel,
    deployment_id: uuid.UUID,
) -> DirectOriginDeploymentKillResponse:
    del user  # reserved for auth parity with other project APIs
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

    # Stop managed container via host-agent (fleet/apply path no longer used).
    try:
        agent, _ = await resolve_agent_client_for_machine(session, dep.machine_id)
        if agent is None:
            errors.append("host-agent unavailable to stop container")
        else:
            await agent.stop_container(
                name=dep.run_name,
                container_id=dep.container_id,
            )
            run_stopped = True
    except Exception as e:
        errors.append(f"stop_container: {e}")

    endpoint_id = dep.endpoint_id
    if endpoint_id is None and dep.id is not None:
        result = await session.execute(
            select(DirectEndpointModel).where(
                DirectEndpointModel.project_id == project.id,
                DirectEndpointModel.deployment_session_id == dep.id,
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

            teardown_agent = None
            if machine_id:
                try:
                    teardown_agent, _ = await resolve_agent_client_for_machine(
                        session, machine_id
                    )
                except Exception:
                    logger.warning(
                        "kill: could not reopen host-agent tunnel for %s",
                        machine_id,
                        exc_info=True,
                    )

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
                    machine_id=machine_id,
                    agent_client=teardown_agent,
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
            f"container_stopped={run_stopped} dns_freed={dns_freed} "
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
