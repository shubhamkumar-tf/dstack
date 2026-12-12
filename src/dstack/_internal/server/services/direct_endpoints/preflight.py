"""Run deploy preflight scripts over SSH; persist full logs."""

from __future__ import annotations

import logging
import uuid
from typing import Optional, Tuple

from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.server.models import (
    DirectOriginDeploymentLogModel,
    DirectOriginMachineModel,
)
from dstack._internal.server.services.direct_endpoints.machine_ssh import (
    open_machine_ssh,
    upload_text,
)
from dstack._internal.utils.common import get_current_datetime

logger = logging.getLogger(__name__)

MAX_LOG_BYTES = 8 * 1024 * 1024


async def append_deployment_log(
    session: AsyncSession,
    *,
    deployment_id: uuid.UUID,
    phase: str,
    body: str,
    chunk_index: int = 0,
) -> None:
    truncated = body
    note = ""
    raw = body.encode("utf-8", errors="replace")
    if len(raw) > MAX_LOG_BYTES:
        truncated = raw[:MAX_LOG_BYTES].decode("utf-8", errors="replace")
        note = f"\n\n[truncated: log exceeded {MAX_LOG_BYTES} bytes]"
    session.add(
        DirectOriginDeploymentLogModel(
            deployment_id=deployment_id,
            phase=phase,
            chunk_index=chunk_index,
            body=truncated + note,
            created_at=get_current_datetime(),
        )
    )


def run_preflight_on_machine(
    *,
    machine: DirectOriginMachineModel,
    private_key_pem: str,
    script: str,
    deployment_id: uuid.UUID,
    timeout_seconds: int,
) -> Tuple[int, str]:
    """
    Upload and execute preflight script (may install missing deps).
    Returns (exit_code, combined_log).
    """
    if not machine.public_ipv4 or not machine.ssh_user:
        return 1, "machine missing IP or SSH user"

    remote_script = f"/tmp/dstack-preflight-{deployment_id}.sh"
    remote_log = f"/tmp/dstack-preflight-{deployment_id}.log"
    wrapper = (
        "set -euo pipefail\n"
        f"chmod +x {remote_script}\n"
        f"set +e\n"
        f"bash {remote_script} >{remote_log} 2>&1\n"
        "ec=$?\n"
        f"cat {remote_log}\n"
        "exit $ec\n"
    )
    try:
        with open_machine_ssh(
            host=machine.public_ipv4,
            port=int(machine.ssh_port or 22),
            user=machine.ssh_user,
            private_key_pem=private_key_pem,
        ) as client:
            upload_text(client, remote_script, script if script.endswith("\n") else script + "\n")
            upload_text(client, f"/tmp/dstack-preflight-wrap-{deployment_id}.sh", wrapper)
            _, stdout, stderr = client.exec_command(
                f"sudo bash /tmp/dstack-preflight-wrap-{deployment_id}.sh",
                timeout=timeout_seconds,
            )
            out = stdout.read().decode("utf-8", errors="replace")
            err = stderr.read().decode("utf-8", errors="replace")
            exit_code = stdout.channel.recv_exit_status()
            log = out
            if err.strip():
                log = f"{out}\n[stderr]\n{err}" if out else err
            return exit_code, log
    except Exception as e:
        logger.exception("preflight failed for deployment %s", deployment_id)
        return 1, f"preflight execution error: {e}"


async def get_deployment_logs_text(
    session: AsyncSession,
    deployment_id: uuid.UUID,
    phase: Optional[str] = None,
) -> str:
    from sqlalchemy import select

    q = select(DirectOriginDeploymentLogModel).where(
        DirectOriginDeploymentLogModel.deployment_id == deployment_id
    )
    if phase:
        q = q.where(DirectOriginDeploymentLogModel.phase == phase)
    q = q.order_by(
        DirectOriginDeploymentLogModel.phase,
        DirectOriginDeploymentLogModel.chunk_index,
        DirectOriginDeploymentLogModel.id,
    )
    result = await session.execute(q)
    chunks = list(result.scalars().all())
    return "\n".join(c.body for c in chunks)
