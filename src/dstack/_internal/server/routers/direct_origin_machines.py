"""Direct-Origin BYO machines API (save / connect / prepare)."""

from typing import List, Tuple

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.direct_endpoints import (
    DirectOriginMachineConnectResponse,
    DirectOriginMachineCreateRequest,
    DirectOriginMachineInfo,
    DirectOriginMachinePrepareResponse,
    DirectOriginMachineSaveResponse,
)
from dstack._internal.server import settings
from dstack._internal.server.db import get_session, is_db_postgres
from dstack._internal.server.models import ProjectModel, UserModel
from dstack._internal.server.security.permissions import ProjectMember
from dstack._internal.server.services.direct_endpoints.errors import (
    DirectOriginsDisabled,
    DirectOriginsRequirePostgres,
)
from dstack._internal.server.services.direct_endpoints.machines import (
    connect_machine,
    delete_machine,
    get_machine,
    list_machines,
    prepare_machine,
    save_machine,
    serialize_machine,
)
from dstack._internal.server.utils.routers import (
    CustomJSONResponse,
    get_base_api_additional_responses,
)

router = APIRouter(
    prefix="/api/project/{project_name}/direct_origin/machines",
    tags=["direct_origin_machines"],
    responses=get_base_api_additional_responses(),
)


def _ensure_enabled_postgres() -> None:
    if not settings.DIRECT_ORIGINS_ENABLED:
        raise DirectOriginsDisabled()
    if not is_db_postgres():
        raise DirectOriginsRequirePostgres()


@router.post("", summary="Save Direct-Origin machine", response_model=DirectOriginMachineSaveResponse)
async def create_machine(
    body: DirectOriginMachineCreateRequest,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    result = await save_machine(
        session,
        project,
        ip=body.ip,
        ssh_user=body.ssh_user,
        ssh_private_key=body.ssh_private_key,
        ssh_port=body.ssh_port,
        save_only=body.save_only,
    )
    return CustomJSONResponse(result)


@router.get("", summary="List Direct-Origin machines", response_model=List[DirectOriginMachineInfo])
async def list_project_machines(
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    machines = await list_machines(session, project)
    return CustomJSONResponse(
        [serialize_machine(m, project_name=project.name) for m in machines]
    )


@router.get(
    "/{machine_id}",
    summary="Get Direct-Origin machine",
    response_model=DirectOriginMachineInfo,
)
async def get_project_machine(
    machine_id: str,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    machine = await get_machine(session, project, machine_id)
    return CustomJSONResponse(serialize_machine(machine, project_name=project.name))


@router.post(
    "/{machine_id}/connect",
    summary="SSH-connect / probe saved machine",
    response_model=DirectOriginMachineConnectResponse,
)
async def connect_project_machine(
    machine_id: str,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    result = await connect_machine(session, project, machine_id)
    return CustomJSONResponse(result)


@router.post(
    "/{machine_id}/prepare",
    summary="Prepare machine for Direct-Origin (Docker/Caddy/agent/TLS)",
    response_model=DirectOriginMachinePrepareResponse,
)
async def prepare_project_machine(
    machine_id: str,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    result = await prepare_machine(session, project, machine_id)
    return CustomJSONResponse(result)


@router.delete("/{machine_id}", summary="Delete Direct-Origin machine")
async def delete_project_machine(
    machine_id: str,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    await delete_machine(session, project, machine_id)
    return CustomJSONResponse({"ok": True, "machine_id": machine_id})
