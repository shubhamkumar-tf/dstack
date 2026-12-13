"""Direct-Origin deploy profiles + deployments API."""

from typing import List, Optional, Tuple
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.direct_endpoints import (
    DirectOriginDeploymentCreateRequest,
    DirectOriginDeploymentInfo,
    DirectOriginDeploymentKillResponse,
    DirectOriginDeploymentLogsResponse,
    DirectOriginDeployProfileCreateRequest,
    DirectOriginDeployProfileInfo,
)
from dstack._internal.server import settings
from dstack._internal.server.db import get_session, is_db_postgres
from dstack._internal.server.models import ProjectModel, UserModel
from dstack._internal.server.security.permissions import ProjectMember
from dstack._internal.server.services.direct_endpoints.deploy_profiles import (
    create_or_update_profile,
    delete_profile,
    get_profile,
    list_profiles,
    serialize_profile,
)
from dstack._internal.server.services.direct_endpoints.deployments import (
    create_deployment,
    get_deployment,
    get_logs,
    kill_deployment,
    list_deployments,
    serialize_deployment,
)
from dstack._internal.server.services.direct_endpoints.errors import (
    DirectOriginsDisabled,
    DirectOriginsRequirePostgres,
)
from dstack._internal.server.utils.routers import (
    CustomJSONResponse,
    get_base_api_additional_responses,
)

router = APIRouter(
    prefix="/api/project/{project_name}/direct_origin",
    tags=["direct_origin_deployments"],
    responses=get_base_api_additional_responses(),
)


def _ensure_enabled_postgres() -> None:
    if not settings.DIRECT_ORIGINS_ENABLED:
        raise DirectOriginsDisabled()
    if not is_db_postgres():
        raise DirectOriginsRequirePostgres()


@router.post(
    "/deploy_profiles",
    summary="Create/update profile from dstack apply YAML",
    response_model=DirectOriginDeployProfileInfo,
)
async def upsert_deploy_profile(
    body: DirectOriginDeployProfileCreateRequest,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    result = await create_or_update_profile(session, project, body)
    return CustomJSONResponse(result)


@router.get(
    "/deploy_profiles",
    summary="List deploy profiles",
    response_model=List[DirectOriginDeployProfileInfo],
)
async def list_deploy_profiles(
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    profiles = await list_profiles(session, project)
    return CustomJSONResponse([serialize_profile(p) for p in profiles])


@router.get(
    "/deploy_profiles/{profile_id}",
    summary="Get deploy profile",
    response_model=DirectOriginDeployProfileInfo,
)
async def get_deploy_profile(
    profile_id: UUID,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    profile = await get_profile(session, project, profile_id)
    return CustomJSONResponse(serialize_profile(profile))


@router.delete("/deploy_profiles/{profile_id}", summary="Delete deploy profile")
async def delete_deploy_profile(
    profile_id: UUID,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    await delete_profile(session, project, profile_id)
    return CustomJSONResponse({"ok": True, "profile_id": str(profile_id)})


@router.post(
    "/deployments",
    summary="Async deploy via apply_plan (poll GET for status/URL)",
    response_model=DirectOriginDeploymentInfo,
)
async def create_direct_origin_deployment(
    body: DirectOriginDeploymentCreateRequest,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    user, project = user_project
    result = await create_deployment(session, user, project, body)
    return CustomJSONResponse(result)


@router.get(
    "/deployments",
    summary="List deployments",
    response_model=List[DirectOriginDeploymentInfo],
)
async def list_direct_origin_deployments(
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    deps = await list_deployments(session, project)
    return CustomJSONResponse([serialize_deployment(d) for d in deps])


@router.get(
    "/deployments/{deployment_id}",
    summary="Poll deployment status from DB (pending/preflight/deploying/active/failed)",
    response_model=DirectOriginDeploymentInfo,
)
async def get_direct_origin_deployment(
    deployment_id: UUID,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    dep = await get_deployment(session, project, deployment_id)
    return CustomJSONResponse(serialize_deployment(dep))


@router.get(
    "/deployments/{deployment_id}/logs",
    summary="Get deployment logs",
    response_model=DirectOriginDeploymentLogsResponse,
)
async def get_direct_origin_deployment_logs(
    deployment_id: UUID,
    phase: Optional[str] = Query(default=None),
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    body = await get_logs(session, project, deployment_id, phase=phase)
    return CustomJSONResponse(
        DirectOriginDeploymentLogsResponse(
            deployment_id=deployment_id, phase=phase, body=body
        )
    )


@router.post(
    "/deployments/{deployment_id}/kill",
    summary="Kill deployment and free Cloudflare DNS",
    response_model=DirectOriginDeploymentKillResponse,
)
async def kill_direct_origin_deployment(
    deployment_id: UUID,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    user, project = user_project
    result = await kill_deployment(session, user, project, deployment_id)
    return CustomJSONResponse(result)
