"""Read routes for workspace files kept by this operator's workspace store.

Named workspaces: list workspaces, versions, files at a version, and one file's
bytes. Run workspaces: the files of a run's workspace folder and one file's
bytes. Field names follow the hosted named-workspace contract; a local operator
serves bytes directly instead of a signed link.
"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Query
from fastapi import Path as PathParam
from fastapi.responses import FileResponse
from pydantic import BaseModel

from avalanche.local_named_workspaces import LocalNamedWorkspaceStore
from avalanche.named_workspaces import WorkspaceNotFound, validate_slug
from avalanche.references import RUN_WORKSPACE_FOLDER, local_workspace_root, store_token
from avalanche.workspace import safe_relative_path


class WorkspaceFile(BaseModel):
    path: str
    size_bytes: int
    sha256: str
    executable: bool


class NamedWorkspaceItem(BaseModel):
    object: str = "named_workspace"
    slug: str
    head_version: int
    created_at: str


class NamedWorkspaceVersionItem(BaseModel):
    object: str = "named_workspace_version"
    slug: str
    version: int
    parent_version: int | None
    file_count: int
    size_bytes: int
    merged: bool
    created_at: str
    created_by: dict[str, str]


class NamedWorkspaceList(BaseModel):
    object: str = "named_workspace_list"
    workspaces: list[NamedWorkspaceItem]
    next_cursor: str | None = None


class NamedWorkspaceVersionList(BaseModel):
    object: str = "named_workspace_version_list"
    slug: str
    versions: list[NamedWorkspaceVersionItem]
    next_cursor: str | None = None


class NamedWorkspaceFileList(BaseModel):
    object: str = "named_workspace_file_list"
    slug: str
    version: int
    files: list[WorkspaceFile]
    next_cursor: str | None = None


class RunWorkspaceFileList(BaseModel):
    object: str = "run_workspace_file_list"
    run_id: str
    files: list[WorkspaceFile]


def _store() -> LocalNamedWorkspaceStore:
    return LocalNamedWorkspaceStore()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _run_folder(run_id: str) -> Path:
    return local_workspace_root() / RUN_WORKSPACE_FOLDER / store_token(run_id)


def create_workspace_router() -> APIRouter:
    router = APIRouter()

    @router.get("/v1/workspaces", summary="List named workspaces")
    def list_workspaces() -> NamedWorkspaceList:
        return NamedWorkspaceList(
            workspaces=[
                NamedWorkspaceItem(
                    slug=w.slug, head_version=w.head_version, created_at=w.created_at
                )
                for w in _store().list_workspaces()
            ]
        )

    @router.get("/v1/workspaces/{slug}", summary="Get a named workspace")
    def get_workspace(slug: str) -> NamedWorkspaceItem:
        w = _store().get(validate_slug(slug))
        return NamedWorkspaceItem(
            slug=w.slug, head_version=w.head_version, created_at=w.created_at
        )

    @router.get("/v1/workspaces/{slug}/versions", summary="List a named workspace's versions")
    def list_versions(slug: str) -> NamedWorkspaceVersionList:
        versions = _store().versions(validate_slug(slug))
        return NamedWorkspaceVersionList(
            slug=slug,
            versions=[
                NamedWorkspaceVersionItem(
                    slug=v.slug,
                    version=v.version,
                    parent_version=v.parent_version,
                    file_count=v.file_count,
                    size_bytes=v.size_bytes,
                    merged=v.merged,
                    created_at=v.created_at,
                    created_by=v.created_by,
                )
                for v in versions
            ],
        )

    @router.get(
        "/v1/workspaces/{slug}/versions/{version}/files",
        summary="List the files of a named workspace version",
    )
    def list_files(
        slug: str,
        version: Annotated[int, PathParam(ge=0)],
        prefix: Annotated[str, Query()] = "",
    ) -> NamedWorkspaceFileList:
        files = _store().files(validate_slug(slug), version)
        return NamedWorkspaceFileList(
            slug=slug,
            version=version,
            files=[
                WorkspaceFile(
                    path=p, size_bytes=f.size_bytes, sha256=f.sha256, executable=f.executable
                )
                for p, f in files.items()
                if p.startswith(prefix)
            ],
        )

    @router.get(
        "/v1/workspaces/{slug}/versions/{version}/files/{path:path}",
        summary="Download a file of a named workspace version",
    )
    def download_file(
        slug: str, version: Annotated[int, PathParam(ge=0)], path: str
    ) -> FileResponse:
        entry, blob = _store().file_path(validate_slug(slug), version, path)
        return FileResponse(
            blob,
            media_type="application/octet-stream",
            filename=Path(path).name,
            headers={"X-Content-SHA256": entry.sha256},
        )

    @router.get("/v1/runs/{run_id}/workspace/files", summary="List a run workspace's files")
    def list_run_files(run_id: str) -> RunWorkspaceFileList:
        root = _run_folder(run_id)
        files: list[WorkspaceFile] = []
        if root.is_dir():
            for folder, _, names in os.walk(root):
                for name in names:
                    path = Path(folder) / name
                    info = path.lstat()
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    files.append(
                        WorkspaceFile(
                            path=path.relative_to(root).as_posix(),
                            size_bytes=info.st_size,
                            sha256=_sha256(path),
                            executable=bool(info.st_mode & stat.S_IXUSR),
                        )
                    )
        files.sort(key=lambda f: f.path.encode())
        return RunWorkspaceFileList(run_id=run_id, files=files)

    @router.get(
        "/v1/runs/{run_id}/workspace/files/{path:path}",
        summary="Download a file of a run workspace",
    )
    def download_run_file(run_id: str, path: str) -> FileResponse:
        root = _run_folder(run_id).resolve()
        target = (root / safe_relative_path(path)).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise WorkspaceNotFound(f"run workspace file not found: {path!r}")
        return FileResponse(target, media_type="application/octet-stream", filename=target.name)

    return router
