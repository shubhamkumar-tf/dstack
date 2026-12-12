"""Local artifact store for Direct-Origin deploy profiles (S3 later)."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Optional, Protocol
from uuid import UUID

from dstack._internal.server import settings


def get_direct_origin_artifacts_dir() -> Path:
    path = settings.SERVER_DIR_PATH / "direct_origin_artifacts"
    path.mkdir(parents=True, exist_ok=True)
    return path


class ArtifactStore(Protocol):
    def write_text(self, relative_path: str, content: str) -> str:
        """Write content; return sha256 hex digest."""

    def read_text(self, relative_path: str) -> str: ...

    def delete(self, relative_path: str) -> None: ...

    def exists(self, relative_path: str) -> bool: ...


class LocalArtifactStore:
    def __init__(self, root: Optional[Path] = None):
        self.root = root or get_direct_origin_artifacts_dir()

    def _abs(self, relative_path: str) -> Path:
        rel = Path(relative_path)
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError(f"invalid artifact path: {relative_path}")
        return self.root / rel

    def write_text(self, relative_path: str, content: str) -> str:
        path = self._abs(relative_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8")
        path.write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def read_text(self, relative_path: str) -> str:
        return self._abs(relative_path).read_text(encoding="utf-8")

    def delete(self, relative_path: str) -> None:
        path = self._abs(relative_path)
        if path.exists():
            path.unlink()

    def exists(self, relative_path: str) -> bool:
        return self._abs(relative_path).exists()


def profile_preflight_relative_path(project_id: UUID, profile_id: UUID) -> str:
    return f"projects/{project_id}/deploy_profiles/{profile_id}/preflight.sh"


def get_artifact_store() -> LocalArtifactStore:
    return LocalArtifactStore()
