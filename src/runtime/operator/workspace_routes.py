"""Routes for the workspaces kept by this operator's workspace store.

Workspaces: list workspaces, versions, files at a version, one file's bytes,
and delete workspaces by name or prefix. Run directories: the files of a run's
directory folder and one file's bytes. Field names follow the hosted workspace
contract; a local operator serves bytes directly instead of a signed link.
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
from pydantic import BaseModel, Field

from avalanche.directory import safe_relative_path
from avalanche.local_workspaces import LocalWorkspaceStore, WorkspaceRecord
from avalanche.references import RUN_DIRECTORY_FOLDER, local_workspace_root, store_token
from avalanche.workspace import SLUG_PATTERN, WorkspaceNotFound, validate_slug


class WorkspaceFile(BaseModel):
    path: str
    size_bytes: int
    sha256: str
    executable: bool


class WorkspaceItem(BaseModel):
    object: str = "workspace"
    slug: str
    head_version: int
    created_at: str
    expire_after_seconds: int | None = None
    expires_at: str | None = None


class WorkspaceVersionItem(BaseModel):
    object: str = "workspace_version"
    slug: str
    version: int
    parent_version: int | None
    file_count: int
    size_bytes: int
    merged: bool
    created_at: str
    created_by: dict[str, str]


class WorkspaceList(BaseModel):
    object: str = "workspace_list"
    workspaces: list[WorkspaceItem]
    next_cursor: str | None = None


class WorkspaceDeletionRequest(BaseModel):
    prefix: str = Field(pattern=SLUG_PATTERN.pattern)
    confirm: bool = False


class WorkspaceDeletion(BaseModel):
    """The workspaces starting with the prefix; deleted only when ``confirmed``."""

    object: str = "workspace_deletion"
    confirmed: bool
    slugs: list[str]
    next_cursor: str | None = None


class WorkspaceVersionList(BaseModel):
    object: str = "workspace_version_list"
    slug: str
    versions: list[WorkspaceVersionItem]
    next_cursor: str | None = None


class WorkspaceFileList(BaseModel):
    object: str = "workspace_file_list"
    slug: str
    version: int
    files: list[WorkspaceFile]
    next_cursor: str | None = None


class RunDirectoryFileList(BaseModel):
    object: str = "run_directory_file_list"
    run_id: str
    files: list[WorkspaceFile]


def _store() -> LocalWorkspaceStore:
    return LocalWorkspaceStore()


def _item(record: WorkspaceRecord) -> WorkspaceItem:
    return WorkspaceItem(
        slug=record.slug,
        head_version=record.head_version,
        created_at=record.created_at,
        expire_after_seconds=record.expire_after_seconds,
        expires_at=record.expires_at,
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _run_folder(run_id: str) -> Path:
    return local_workspace_root() / RUN_DIRECTORY_FOLDER / store_token(run_id)


def create_workspace_router() -> APIRouter:
    router = APIRouter()

    @router.get("/v1/workspaces", summary="List workspaces")
    def list_workspaces(
        prefix: Annotated[str, Query(max_length=64)] = "",
    ) -> WorkspaceList:
        return WorkspaceList(workspaces=[_item(w) for w in _store().list_workspaces(prefix)])

    @router.get("/v1/workspaces/{slug}", summary="Get a workspace")
    def get_workspace(slug: str) -> WorkspaceItem:
        return _item(_store().get(validate_slug(slug)))

    @router.delete("/v1/workspaces/{slug}", status_code=204, summary="Delete a workspace")
    def delete_workspace(slug: str) -> None:
        store = _store()
        store.delete([store.get(validate_slug(slug))])

    @router.post(
        "/v1/workspace-deletions",
        summary="Show, or with confirm delete, the workspaces starting with a prefix",
    )
    def delete_workspaces(request: WorkspaceDeletionRequest) -> WorkspaceDeletion:
        store = _store()
        found = store.list_workspaces(request.prefix)
        slugs = store.delete(found) if request.confirm else [w.slug for w in found]
        return WorkspaceDeletion(confirmed=request.confirm, slugs=slugs)

    @router.get("/v1/workspaces/{slug}/versions", summary="List a workspace's versions")
    def list_versions(slug: str) -> WorkspaceVersionList:
        versions = _store().versions(validate_slug(slug))
        return WorkspaceVersionList(
            slug=slug,
            versions=[
                WorkspaceVersionItem(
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
        summary="List the files of a workspace version",
    )
    def list_files(
        slug: str,
        version: Annotated[int, PathParam(ge=0)],
        prefix: Annotated[str, Query()] = "",
    ) -> WorkspaceFileList:
        files = _store().files(validate_slug(slug), version)
        return WorkspaceFileList(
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
        summary="Download a file of a workspace version",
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

    @router.get("/v1/runs/{run_id}/directory/files", summary="List a run directory's files")
    def list_run_files(run_id: str) -> RunDirectoryFileList:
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
        return RunDirectoryFileList(run_id=run_id, files=files)

    @router.get(
        "/v1/runs/{run_id}/directory/files/{path:path}",
        summary="Download a file of a run directory",
    )
    def download_run_file(run_id: str, path: str) -> FileResponse:
        root = _run_folder(run_id).resolve()
        target = (root / safe_relative_path(path)).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise WorkspaceNotFound(f"run directory file not found: {path!r}")
        return FileResponse(target, media_type="application/octet-stream", filename=target.name)

    return router
