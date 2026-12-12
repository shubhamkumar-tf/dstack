"""Link Direct-Origin machines to SSH fleet instances for deploy pinning."""

from __future__ import annotations

import logging
from typing import Optional, Tuple

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.instances import InstanceStatus
from dstack._internal.core.models.profiles import InstanceHostnameSelector
from dstack._internal.server.models import (
    DirectOriginMachineModel,
    FleetModel,
    InstanceModel,
    ProjectModel,
)
from dstack._internal.server.services.instances import instance_matches_hostname_selector
from dstack._internal.utils.common import get_current_datetime

logger = logging.getLogger(__name__)


async def find_instance_for_machine_ip(
    session: AsyncSession,
    project: ProjectModel,
    ip: str,
) -> Tuple[Optional[InstanceModel], Optional[str]]:
    """Return (instance, fleet_name) matching hostname/IP, if any."""
    selector = InstanceHostnameSelector(hostname=ip)
    result = await session.execute(
        select(InstanceModel)
        .where(
            InstanceModel.project_id == project.id,
            InstanceModel.deleted == False,  # noqa: E712
            InstanceModel.status.notin_(
                [
                    InstanceStatus.TERMINATED,
                    InstanceStatus.TERMINATING,
                ]
            ),
            or_(
                InstanceModel.job_provisioning_data.icontains(ip, autoescape=True),
                InstanceModel.remote_connection_info.icontains(ip, autoescape=True),
            ),
        )
        .limit(50)
    )
    for instance in result.scalars().all():
        if instance_matches_hostname_selector(instance, selector):
            fleet_name: Optional[str] = None
            if instance.fleet_id is not None:
                fleet = await session.get(FleetModel, instance.fleet_id)
                if fleet is not None:
                    fleet_name = fleet.name
            return instance, fleet_name
    return None, None


async def link_machine_to_fleet_instance(
    session: AsyncSession,
    project: ProjectModel,
    machine: DirectOriginMachineModel,
) -> bool:
    """
    Resolve and store linked_instance_id / linked_fleet_name on the machine.
    Returns True if linked.
    """
    if not machine.public_ipv4:
        return False
    instance, fleet_name = await find_instance_for_machine_ip(
        session, project, machine.public_ipv4
    )
    if instance is None:
        machine.linked_instance_id = None
        machine.linked_fleet_name = None
        machine.updated_at = get_current_datetime()
        return False
    machine.linked_instance_id = instance.id
    machine.linked_fleet_name = fleet_name
    machine.updated_at = get_current_datetime()
    logger.info(
        "Linked machine %s to instance %s fleet=%s",
        machine.machine_id,
        instance.name,
        fleet_name,
    )
    return True


async def ensure_machine_fleet_link_or_error(
    session: AsyncSession,
    project: ProjectModel,
    machine: DirectOriginMachineModel,
) -> None:
    from dstack._internal.server.services.direct_endpoints.errors import DirectOriginError

    linked = await link_machine_to_fleet_instance(session, project, machine)
    if linked:
        return
    # Allow deploy pin by hostname even without stored link if IP is set —
    # submit_run uses instances=[{hostname: ip}]. Still warn via error if IP missing.
    if not machine.public_ipv4:
        raise DirectOriginError(
            "Machine not linked to an SSH fleet instance and has no public IP; "
            "register an SSH fleet host for this machine or re-run prepare/connect."
        )
