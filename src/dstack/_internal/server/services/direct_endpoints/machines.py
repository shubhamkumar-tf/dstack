"""Direct-Origin BYO machine save / connect / prepare orchestration."""

from __future__ import annotations

import asyncio
import logging
import secrets
import uuid
from typing import List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.errors import SSHProvisioningError
from dstack._internal.core.models.direct_endpoints import (
    DirectOriginMachineConnectResponse,
    DirectOriginMachineInfo,
    DirectOriginMachinePrepareResponse,
    DirectOriginMachineSaveResponse,
    DirectOriginMachineStatus,
)
from dstack._internal.host_agent.install import (
    HOST_AGENT_CADDY_DIR,
    HOST_AGENT_OPT_DIR,
    get_full_prepare_script,
    get_host_agent_package_files,
    hash_agent_token,
)
from dstack._internal.server.models import (
    DecryptedString,
    DirectOriginMachineModel,
    ProjectModel,
)
from dstack._internal.server.services.direct_endpoints.cloudflare_tls import CloudflareTlsClient
from dstack._internal.server.services.direct_endpoints.control_tunnel import (
    get_control_tunnel_manager,
)
from dstack._internal.server.services.direct_endpoints.errors import (
    DirectEndpointNotFound,
    DirectOriginError,
)
from dstack._internal.server.services.direct_endpoints.host_routes import HostAgentClient
from dstack._internal.server.services.direct_endpoints.machine_ssh import (
    exec_remote,
    open_machine_ssh,
    probe_ssh,
    upload_text,
)
from dstack._internal.utils.common import get_current_datetime
from dstack._internal.utils.ssh import pkey_from_str

logger = logging.getLogger(__name__)


def _new_machine_id() -> str:
    return f"m-{uuid.uuid4().hex}"


def _pem_fingerprint(pem: str) -> Optional[str]:
    try:
        return pkey_from_str(pem).fingerprint
    except Exception:
        return None


def _get_pem(machine: DirectOriginMachineModel) -> str:
    enc = machine.ssh_private_key_encrypted
    if enc is None:
        raise DirectOriginError("Machine has no SSH private key stored")
    return enc.get_plaintext_or_error()


def _get_agent_token(machine: DirectOriginMachineModel) -> Optional[str]:
    enc = machine.agent_token_encrypted
    if enc is None:
        return None
    return enc.get_plaintext_or_error()


def serialize_machine(
    machine: DirectOriginMachineModel,
    *,
    project_name: Optional[str] = None,
    ssh_ok: Optional[bool] = None,
) -> DirectOriginMachineInfo:
    status = DirectOriginMachineStatus(machine.status)
    return DirectOriginMachineInfo(
        machine_id=machine.machine_id,
        project_name=project_name,
        ip=machine.public_ipv4,
        ssh_user=machine.ssh_user,
        ssh_port=int(machine.ssh_port or 22),
        ssh_fingerprint=machine.ssh_fingerprint,
        status=status,
        ssh_ok=ssh_ok,
        ssh_error=machine.ssh_last_error,
        prepare_status=machine.prepare_status,
        prepare_error=machine.prepare_error,
        direct_origin_capable=bool(machine.direct_origin_capable),
        control_tunnel=machine.control_tunnel_status or "down",
        agent_base_url=machine.agent_base_url,
        created_at=machine.created_at,
        updated_at=machine.updated_at,
        prepared_at=machine.prepared_at,
    )


async def get_machine(
    session: AsyncSession,
    project: ProjectModel,
    machine_id: str,
) -> DirectOriginMachineModel:
    machine = await session.get(DirectOriginMachineModel, machine_id)
    if machine is None:
        raise DirectEndpointNotFound(f"Machine {machine_id} not found")
    if machine.project_id is not None and machine.project_id != project.id:
        raise DirectEndpointNotFound(f"Machine {machine_id} not found")
    return machine


async def list_machines(
    session: AsyncSession,
    project: ProjectModel,
) -> List[DirectOriginMachineModel]:
    result = await session.execute(
        select(DirectOriginMachineModel).where(
            DirectOriginMachineModel.project_id == project.id
        )
    )
    return list(result.scalars().all())


async def save_machine(
    session: AsyncSession,
    project: ProjectModel,
    *,
    ip: str,
    ssh_user: str,
    ssh_private_key: str,
    ssh_port: int = 22,
    save_only: bool = True,
) -> DirectOriginMachineSaveResponse:
    machine_id = _new_machine_id()
    fingerprint = _pem_fingerprint(ssh_private_key)
    now = get_current_datetime()
    machine = DirectOriginMachineModel(
        machine_id=machine_id,
        project_id=project.id,
        provider="ssh",
        public_ipv4=ip,
        ingress_type="caddy",
        direct_origin_capable=False,
        capabilities_json="{}",
        status=DirectOriginMachineStatus.SAVED.value,
        ssh_user=ssh_user,
        ssh_port=ssh_port,
        ssh_private_key_encrypted=DecryptedString(plaintext=ssh_private_key),
        ssh_fingerprint=fingerprint,
        control_tunnel_status="down",
        created_at=now,
        updated_at=now,
    )
    session.add(machine)
    await session.commit()
    await session.refresh(machine)

    if save_only:
        return DirectOriginMachineSaveResponse(
            machine_id=machine_id,
            status=DirectOriginMachineStatus.SAVED,
            ssh_ok=None,
            ssh_error=None,
        )

    # Network outside transaction (already committed)
    ok, err = probe_ssh(
        host=ip, port=ssh_port, user=ssh_user, private_key_pem=ssh_private_key
    )
    machine.status = (
        DirectOriginMachineStatus.SSH_OK.value
        if ok
        else DirectOriginMachineStatus.SSH_FAILED.value
    )
    machine.ssh_last_ok_at = now if ok else None
    machine.ssh_last_error = None if ok else err
    machine.updated_at = get_current_datetime()
    await session.commit()
    return DirectOriginMachineSaveResponse(
        machine_id=machine_id,
        status=DirectOriginMachineStatus(machine.status),
        ssh_ok=ok,
        ssh_error=err,
    )


async def connect_machine(
    session: AsyncSession,
    project: ProjectModel,
    machine_id: str,
) -> DirectOriginMachineConnectResponse:
    machine = await get_machine(session, project, machine_id)
    if not machine.public_ipv4 or not machine.ssh_user:
        raise DirectOriginError("Machine missing IP or SSH user")
    pem = _get_pem(machine)

    # Commit before network
    await session.commit()

    ok, err = probe_ssh(
        host=machine.public_ipv4,
        port=int(machine.ssh_port or 22),
        user=machine.ssh_user,
        private_key_pem=pem,
    )
    now = get_current_datetime()
    machine = await get_machine(session, project, machine_id)
    if ok:
        machine.status = (
            DirectOriginMachineStatus.READY.value
            if machine.direct_origin_capable
            else DirectOriginMachineStatus.SSH_OK.value
        )
        machine.ssh_last_ok_at = now
        machine.ssh_last_error = None
    else:
        machine.status = DirectOriginMachineStatus.SSH_FAILED.value
        machine.ssh_last_error = err
        machine.control_tunnel_status = "down"
    machine.updated_at = now

    control_tunnel = machine.control_tunnel_status or "down"
    if ok:
        try:
            from dstack._internal.server.services.direct_endpoints.machine_fleet_link import (
                link_machine_to_fleet_instance,
            )

            await link_machine_to_fleet_instance(session, project, machine)
        except Exception:
            logger.warning(
                "Could not link machine %s to fleet instance on connect",
                machine_id,
                exc_info=True,
            )

    if ok and machine.direct_origin_capable:
        try:
            local_port, url = get_control_tunnel_manager().ensure_tunnel(
                machine_id=machine.machine_id,
                host=machine.public_ipv4,
                port=int(machine.ssh_port or 22),
                user=machine.ssh_user,
                private_key_pem=pem,
                preferred_local_port=machine.agent_local_port,
            )
            machine.agent_local_port = local_port
            machine.agent_base_url = url
            machine.control_tunnel_status = "up"
            control_tunnel = "up"
            token = _get_agent_token(machine)
            client = HostAgentClient(url, token=token)
            await client.heartbeat()
            machine.last_agent_heartbeat = get_current_datetime()
        except Exception as e:
            logger.warning("Control tunnel refresh failed for %s: %s", machine_id, e)
            machine.control_tunnel_status = "error"
            control_tunnel = "error"

    await session.commit()
    return DirectOriginMachineConnectResponse(
        connected=ok,
        status=DirectOriginMachineStatus(machine.status),
        control_tunnel=control_tunnel,
        ssh_error=err,
    )


async def prepare_machine(
    session: AsyncSession,
    project: ProjectModel,
    machine_id: str,
) -> DirectOriginMachinePrepareResponse:
    machine = await get_machine(session, project, machine_id)
    if not machine.public_ipv4 or not machine.ssh_user:
        raise DirectOriginError("Machine missing IP or SSH user")
    pem = _get_pem(machine)
    host = machine.public_ipv4
    port = int(machine.ssh_port or 22)
    user = machine.ssh_user

    machine.status = DirectOriginMachineStatus.PREPARING.value
    machine.prepare_status = "running"
    machine.prepare_error = None
    machine.updated_at = get_current_datetime()
    await session.commit()

    agent_token = secrets.token_urlsafe(32)
    prepare_error: Optional[str] = None
    ready = False
    control_tunnel = "down"
    agent_base_url: Optional[str] = None

    try:
        # Origin CA before SSH install so new certs can be uploaded. If the
        # Cloudflare token lacks SSL/Certificates Edit (common for DNS-only
        # tokens), reuse certs already on the host when present.
        tls = CloudflareTlsClient()
        cert_id: Optional[str] = None
        cert_pem: Optional[str] = None
        key_pem: Optional[str] = None
        expires = None
        reuse_host_origin_ca = False
        try:
            created = await tls.create_origin_certificate()
            cert_id = created["id"]
            cert_pem = created["certificate"]
            key_pem = created["private_key"]
            expires = tls.parse_expires_on(created.get("expires_on"))
        except Exception as e:
            logger.warning(
                "Origin CA create failed for machine %s (%s); will try host certs",
                machine_id,
                e,
            )
            reuse_host_origin_ca = True

        with open_machine_ssh(
            host=host, port=port, user=user, private_key_pem=pem
        ) as client:
            if reuse_host_origin_ca:
                out, _ = exec_remote(
                    client,
                    f"test -s {HOST_AGENT_CADDY_DIR}/certs/origin.pem && "
                    f"test -s {HOST_AGENT_CADDY_DIR}/certs/origin.key && "
                    f"echo ORIGIN_CA_OK",
                    timeout=30,
                )
                if "ORIGIN_CA_OK" not in out:
                    raise DirectOriginError(
                        "Cloudflare Origin CA create failed and host has no "
                        f"{HOST_AGENT_CADDY_DIR}/certs/origin.pem+.key. "
                        "Grant the API token SSL and Certificates Edit, or "
                        "install Origin CA files on the host first."
                    )
                logger.info(
                    "Reusing existing Origin CA files on %s for machine %s",
                    host,
                    machine_id,
                )

            # Upload host-agent package
            for rel, body in get_host_agent_package_files().items():
                remote = f"{HOST_AGENT_OPT_DIR}/src/{rel}"
                # Ensure parent dirs then upload via tmp + move
                parent = "/".join(remote.split("/")[:-1])
                exec_remote(client, f"mkdir -p {parent}", timeout=60)
                tmp = f"/tmp/dstack-ha-{secrets.token_hex(8)}"
                upload_text(client, tmp, body)
                exec_remote(client, f"mv {tmp} {remote}", timeout=60)

            script = get_full_prepare_script(agent_token=agent_token)
            exec_remote(client, script, timeout=900)

            if cert_pem and key_pem:
                upload_text(client, "/tmp/origin.pem", cert_pem)
                upload_text(client, "/tmp/origin.key", key_pem)
                exec_remote(
                    client,
                    f"mkdir -p {HOST_AGENT_CADDY_DIR}/certs && "
                    f"mv /tmp/origin.pem {HOST_AGENT_CADDY_DIR}/certs/origin.pem && "
                    f"mv /tmp/origin.key {HOST_AGENT_CADDY_DIR}/certs/origin.key && "
                    f"chmod 644 {HOST_AGENT_CADDY_DIR}/certs/origin.pem && "
                    f"chmod 600 {HOST_AGENT_CADDY_DIR}/certs/origin.key && "
                    f"(chown caddy:caddy {HOST_AGENT_CADDY_DIR}/certs/origin.* 2>/dev/null || true) && "
                    f"(caddy validate --config {HOST_AGENT_CADDY_DIR}/Caddyfile 2>/dev/null || true) && "
                    f"(systemctl reload caddy 2>/dev/null || systemctl restart caddy 2>/dev/null || true)",
                    timeout=120,
                )

        local_port, url = get_control_tunnel_manager().ensure_tunnel(
            machine_id=machine_id,
            host=host,
            port=port,
            user=user,
            private_key_pem=pem,
        )
        agent_base_url = url
        client_http = HostAgentClient(url, token=agent_token)
        # Agent may need a moment after systemd restart
        last_err: Optional[str] = None
        for _ in range(15):
            try:
                await client_http.heartbeat()
                last_err = None
                break
            except Exception as e:
                last_err = str(e)
                await asyncio.sleep(2)
        if last_err:
            raise DirectOriginError(f"host-agent health failed: {last_err}")

        try:
            await tls.ensure_ssl_strict()
        except Exception as e:
            logger.warning("Could not set Cloudflare SSL mode to strict: %s", e)

        ready = True
        control_tunnel = "up"
        machine = await get_machine(session, project, machine_id)
        machine.status = DirectOriginMachineStatus.READY.value
        machine.prepare_status = "ok"
        machine.prepare_error = None
        machine.prepared_at = get_current_datetime()
        machine.direct_origin_capable = True
        machine.agent_token_hash = hash_agent_token(agent_token)
        machine.agent_token_encrypted = DecryptedString(plaintext=agent_token)
        machine.agent_local_port = local_port
        machine.agent_base_url = url
        machine.control_tunnel_status = "up"
        machine.origin_ca_cert_id = cert_id
        machine.origin_ca_expires_on = expires
        machine.last_agent_heartbeat = get_current_datetime()
        machine.ssh_last_ok_at = get_current_datetime()
        machine.ssh_last_error = None
        machine.updated_at = get_current_datetime()
        try:
            from dstack._internal.server.services.direct_endpoints.machine_fleet_link import (
                link_machine_to_fleet_instance,
            )

            await link_machine_to_fleet_instance(session, project, machine)
        except Exception:
            logger.warning(
                "Could not link machine %s to fleet instance after prepare",
                machine_id,
                exc_info=True,
            )
        await session.commit()
    except Exception as e:
        prepare_error = str(e)
        logger.exception("prepare_machine failed for %s", machine_id)
        machine = await get_machine(session, project, machine_id)
        machine.status = DirectOriginMachineStatus.FAILED.value
        machine.prepare_status = "failed"
        machine.prepare_error = prepare_error
        machine.control_tunnel_status = "down"
        machine.direct_origin_capable = False
        machine.updated_at = get_current_datetime()
        await session.commit()
        get_control_tunnel_manager().close_tunnel(machine_id)

    return DirectOriginMachinePrepareResponse(
        ready=ready,
        status=DirectOriginMachineStatus.READY if ready else DirectOriginMachineStatus.FAILED,
        control_tunnel=control_tunnel,
        prepare_error=prepare_error,
        agent_base_url=agent_base_url,
    )


async def delete_machine(
    session: AsyncSession,
    project: ProjectModel,
    machine_id: str,
) -> None:
    machine = await get_machine(session, project, machine_id)
    get_control_tunnel_manager().close_tunnel(machine_id)
    await session.delete(machine)
    await session.commit()


async def _machine_for_agent_lookup(
    session: AsyncSession,
    machine_id: str,
) -> Optional[DirectOriginMachineModel]:
    """Resolve DirectOrigin machine row from endpoint / fleet machine_id."""
    machine = await session.get(DirectOriginMachineModel, machine_id)
    if machine is not None:
        return machine
    # SSH fleet jobs use machine_id host-<public_ip>; map to onboarded Machines row.
    if machine_id.startswith("host-"):
        ip = machine_id.removeprefix("host-")
        result = await session.execute(
            select(DirectOriginMachineModel).where(
                DirectOriginMachineModel.public_ipv4 == ip,
            )
        )
        return result.scalar_one_or_none()
    return None


async def resolve_agent_client_for_machine(
    session: AsyncSession,
    machine_id: str,
) -> Tuple[Optional[HostAgentClient], Optional[str]]:
    """Return HostAgentClient using per-machine tunnel URL when available."""
    machine = await _machine_for_agent_lookup(session, machine_id)
    if machine is None:
        return None, None
    token = _get_agent_token(machine) if machine.agent_token_encrypted else None
    # Always re-open the SSH forward when we have credentials: after a server
    # restart the DB may still say tunnel "up" while the local forward is gone.
    if (
        machine.public_ipv4
        and machine.ssh_user
        and machine.ssh_private_key_encrypted is not None
        and machine.direct_origin_capable
    ):
        try:
            pem = _get_pem(machine)
            local_port, url = get_control_tunnel_manager().ensure_tunnel(
                machine_id=machine.machine_id,
                host=machine.public_ipv4,
                port=int(machine.ssh_port or 22),
                user=machine.ssh_user,
                private_key_pem=pem,
                preferred_local_port=machine.agent_local_port,
            )
            machine.agent_local_port = local_port
            machine.agent_base_url = url
            machine.control_tunnel_status = "up"
            machine.updated_at = get_current_datetime()
            await session.commit()
            return HostAgentClient(url, token=token), url
        except (SSHProvisioningError, Exception) as e:
            logger.warning("Failed to open control tunnel for %s: %s", machine_id, e)
            machine.control_tunnel_status = "error"
            await session.commit()
            # Do not return a stale agent_base_url from a previous process — the
            # local forward is gone and upsert would only produce ConnectError spam.
            return None, None
    # No credentials / not capable: cannot prove a live forward exists.
    return None, None
