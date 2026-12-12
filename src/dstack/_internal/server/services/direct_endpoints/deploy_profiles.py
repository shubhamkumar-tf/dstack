"""CRUD for Direct-Origin deploy profiles (config + preflight script)."""

from __future__ import annotations

import json
import uuid
from typing import List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.direct_endpoints import (
    DirectOriginDeployProfileCreateRequest,
    DirectOriginDeployProfileInfo,
)
from dstack._internal.server.models import DirectOriginDeployProfileModel, ProjectModel
from dstack._internal.server.services.direct_endpoints.artifact_store import (
    get_artifact_store,
    profile_preflight_relative_path,
)
from dstack._internal.server.services.direct_endpoints.errors import (
    DirectEndpointNotFound,
    DirectOriginError,
)
from dstack._internal.utils.common import get_current_datetime


def serialize_profile(
    profile: DirectOriginDeployProfileModel,
    *,
    include_script: bool = True,
) -> DirectOriginDeployProfileInfo:
    script: Optional[str] = None
    if include_script and profile.preflight_script_path:
        store = get_artifact_store()
        if store.exists(profile.preflight_script_path):
            script = store.read_text(profile.preflight_script_path)
    try:
        configuration = json.loads(profile.configuration_json or "{}")
    except json.JSONDecodeError:
        configuration = {}
    return DirectOriginDeployProfileInfo(
        profile_id=profile.id,
        name=profile.name,
        image=profile.image,
        port=int(profile.port),
        preflight_script=script,
        preflight_sha256=profile.preflight_sha256,
        preflight_timeout_seconds=int(profile.preflight_timeout_seconds or 1800),
        configuration=configuration,
        created_at=profile.created_at,
        updated_at=profile.updated_at,
    )


async def get_profile(
    session: AsyncSession,
    project: ProjectModel,
    profile_id: uuid.UUID,
) -> DirectOriginDeployProfileModel:
    profile = await session.get(DirectOriginDeployProfileModel, profile_id)
    if profile is None or profile.project_id != project.id:
        raise DirectEndpointNotFound(f"Deploy profile {profile_id} not found")
    return profile


async def list_profiles(
    session: AsyncSession,
    project: ProjectModel,
) -> List[DirectOriginDeployProfileModel]:
    result = await session.execute(
        select(DirectOriginDeployProfileModel).where(
            DirectOriginDeployProfileModel.project_id == project.id
        )
    )
    return list(result.scalars().all())


async def create_or_update_profile(
    session: AsyncSession,
    project: ProjectModel,
    body: DirectOriginDeployProfileCreateRequest,
) -> DirectOriginDeployProfileInfo:
    if not body.name.strip():
        raise DirectOriginError("profile name is required")
    if not body.image.strip():
        raise DirectOriginError("image is required")
    if not body.preflight_script.strip():
        raise DirectOriginError("preflight_script is required")

    result = await session.execute(
        select(DirectOriginDeployProfileModel).where(
            DirectOriginDeployProfileModel.project_id == project.id,
            DirectOriginDeployProfileModel.name == body.name,
        )
    )
    profile = result.scalar_one_or_none()
    now = get_current_datetime()
    configuration = dict(body.configuration or {})
    if body.env:
        configuration["env"] = body.env

    if profile is None:
        profile = DirectOriginDeployProfileModel(
            id=uuid.uuid4(),
            project_id=project.id,
            name=body.name,
            image=body.image,
            port=body.port,
            configuration_json=json.dumps(configuration),
            preflight_timeout_seconds=body.preflight_timeout_seconds,
            created_at=now,
            updated_at=now,
        )
        session.add(profile)
        await session.flush()
    else:
        profile.image = body.image
        profile.port = body.port
        profile.configuration_json = json.dumps(configuration)
        profile.preflight_timeout_seconds = body.preflight_timeout_seconds
        profile.updated_at = now

    rel = profile_preflight_relative_path(project.id, profile.id)
    digest = get_artifact_store().write_text(rel, body.preflight_script)
    profile.preflight_script_path = rel
    profile.preflight_sha256 = digest
    profile.updated_at = get_current_datetime()
    await session.commit()
    await session.refresh(profile)
    return serialize_profile(profile)


async def delete_profile(
    session: AsyncSession,
    project: ProjectModel,
    profile_id: uuid.UUID,
) -> None:
    profile = await get_profile(session, project, profile_id)
    if profile.preflight_script_path:
        get_artifact_store().delete(profile.preflight_script_path)
    await session.delete(profile)
    await session.commit()
