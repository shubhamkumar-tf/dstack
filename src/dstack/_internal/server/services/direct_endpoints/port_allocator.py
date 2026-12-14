"""Allocate unique loopback host ports per Direct-Origin machine."""

from __future__ import annotations

from typing import Iterable, Optional, Set

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.host_agent.docker_ops import HOST_PORT_MAX, HOST_PORT_MIN
from dstack._internal.server.models import DirectOriginDeploymentModel
from dstack._internal.server.services.direct_endpoints.errors import DirectOriginError

# Statuses that still hold a published host port on the machine.
_BUSY_DEPLOY_STATUSES = (
    "pending",
    "preflight",
    "deploying",
    "active",
    "killing",
)


async def list_busy_host_ports(
    session: AsyncSession,
    *,
    machine_id: str,
    project_id,
) -> Set[int]:
    result = await session.execute(
        select(DirectOriginDeploymentModel.host_port).where(
            DirectOriginDeploymentModel.project_id == project_id,
            DirectOriginDeploymentModel.machine_id == machine_id,
            DirectOriginDeploymentModel.status.in_(_BUSY_DEPLOY_STATUSES),
            DirectOriginDeploymentModel.host_port.isnot(None),
        )
    )
    return {int(p) for p in result.scalars().all() if p is not None}


def pick_host_port(
    busy: Iterable[int],
    *,
    preferred: Optional[int] = None,
) -> int:
    busy_set = {int(p) for p in busy}
    if preferred is not None:
        if preferred < HOST_PORT_MIN or preferred > HOST_PORT_MAX:
            raise DirectOriginError(
                f"preferred host_port must be in {HOST_PORT_MIN}-{HOST_PORT_MAX}"
            )
        if preferred not in busy_set:
            return preferred
    for port in range(HOST_PORT_MIN, HOST_PORT_MAX + 1):
        if port not in busy_set:
            return port
    raise DirectOriginError(
        f"no free host ports in {HOST_PORT_MIN}-{HOST_PORT_MAX} on this machine"
    )


async def allocate_host_port(
    session: AsyncSession,
    *,
    machine_id: str,
    project_id,
    preferred: Optional[int] = None,
    extra_busy: Optional[Iterable[int]] = None,
) -> int:
    """
    Pick the next free host port for ``machine_id``.

    Combines DB busy ports with optional agent-reported busy ports (``extra_busy``).
    """
    busy = await list_busy_host_ports(
        session, machine_id=machine_id, project_id=project_id
    )
    if extra_busy:
        busy |= {int(p) for p in extra_busy}
    return pick_host_port(busy, preferred=preferred)


def parse_published_host_ports_from_inventory(containers: list) -> Set[int]:
    """Best-effort parse host ports from host-agent inventory ``ports`` strings."""
    found: Set[int] = set()
    for c in containers or []:
        ports = c.get("ports") if isinstance(c, dict) else None
        if not ports or not isinstance(ports, str):
            continue
        # Examples: "127.0.0.1:18081->80/tcp", "0.0.0.0:18082->8080/tcp"
        for part in ports.replace(",", " ").split():
            if "->" not in part:
                continue
            left = part.split("->", 1)[0]
            if ":" not in left:
                continue
            maybe = left.rsplit(":", 1)[-1]
            if maybe.isdigit():
                port = int(maybe)
                if HOST_PORT_MIN <= port <= HOST_PORT_MAX:
                    found.add(port)
    return found
