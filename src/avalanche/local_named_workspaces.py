"""The local host's named workspaces: a content-addressed store plus a SQLite version log.

Layout, inside the host's workspace store (``<state dir>/workspaces/named/``):

- ``objects/<sha256>``: file contents, shared by every version that has them.
- ``named.sqlite``: one row per workspace and one per version. A version row
  holds the version's file map. Inserting ``(slug, n+1)`` under the primary
  key is the compare-and-swap that publishes a version.
- ``mounts/<token>/``: one private copy per step attempt, removed afterwards.

Each attempt gets a private copy of the version it loads (APFS ``clonefile``
where available, a plain copy otherwise). When the step succeeds and changed
the copy, the host publishes the next version; if another run published first,
it merges with the same per-path rules as Delta and tries again.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .named_workspaces import (
    MAX_PUBLISH_ATTEMPTS,
    FileState,
    MergeConflict,
    NamedWorkspace,
    NamedWorkspaceConflictError,
    NamedWorkspaceContendedError,
    WorkspaceNotFound,
    has_named_workspace_host,
    merge_path_maps,
    named_workspace_host,
    validate_slug,
)
from .references import local_workspace_root
from .workspace import safe_relative_path

NAMED_FOLDER = "named"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS named_workspaces (
    slug TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS named_workspace_versions (
    slug TEXT NOT NULL REFERENCES named_workspaces(slug),
    version INTEGER NOT NULL,
    parent_version INTEGER,
    files TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL,
    merged INTEGER NOT NULL,
    file_count INTEGER NOT NULL,
    size_bytes INTEGER NOT NULL,
    PRIMARY KEY (slug, version)
);
"""


@dataclass(frozen=True)
class StoredFile:
    sha256: str
    executable: bool
    size_bytes: int


@dataclass(frozen=True)
class VersionRecord:
    slug: str
    version: int
    parent_version: int | None
    created_at: str
    created_by: dict[str, str]
    merged: bool
    file_count: int
    size_bytes: int


@dataclass(frozen=True)
class WorkspaceRecord:
    slug: str
    created_at: str
    head_version: int


def _now() -> str:
    return datetime.now(UTC).isoformat()


_libc: ctypes.CDLL | None = None


def _clone(source: Path, target: Path) -> None:
    """Copy-on-write clone where the filesystem supports it, else a plain copy."""
    global _libc
    if sys.platform == "darwin":
        if _libc is None:
            _libc = ctypes.CDLL(None, use_errno=True)
        if _libc.clonefile(os.fsencode(source), os.fsencode(target), 0) == 0:
            return
    shutil.copyfile(source, target)


class LocalNamedWorkspaceStore:
    """Named workspaces kept by one local host (operator or embedded run)."""

    def __init__(self, root: Path | None = None):
        self.root = root if root is not None else local_workspace_root() / NAMED_FOLDER
        self.objects = self.root / "objects"
        self.mounts = self.root / "mounts"
        for folder in (self.root, self.objects, self.mounts):
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Switching the journal mode needs an exclusive lock that the busy
        # timeout does not wait for, so concurrent attempts set it up in turn.
        with (self.root / ".init.lock").open("a") as lock:
            if sys.platform != "win32":
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX)
            with closing(sqlite3.connect(self.root / "named.sqlite", timeout=60)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.root / "named.sqlite", timeout=60)) as db:
            with db:
                yield db

    # --- Reads -----------------------------------------------------------------

    def list_workspaces(self) -> list[WorkspaceRecord]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT w.slug, w.created_at, MAX(v.version) FROM named_workspaces w "
                "JOIN named_workspace_versions v ON v.slug = w.slug "
                "GROUP BY w.slug ORDER BY w.slug"
            ).fetchall()
        return [WorkspaceRecord(slug, created, head) for slug, created, head in rows]

    def get(self, slug: str) -> WorkspaceRecord:
        for record in self.list_workspaces():
            if record.slug == validate_slug(slug):
                return record
        raise WorkspaceNotFound(f"named_workspace_not_found: {slug!r}")

    def head(self, slug: str) -> int | None:
        with self._connect() as db:
            (head,) = db.execute(
                "SELECT MAX(version) FROM named_workspace_versions WHERE slug = ?", (slug,)
            ).fetchone()
        return head

    def versions(self, slug: str) -> list[VersionRecord]:
        """Every version of ``slug``, newest first."""
        self.get(slug)
        with self._connect() as db:
            rows = db.execute(
                "SELECT version, parent_version, created_at, created_by, merged, file_count, "
                "size_bytes FROM named_workspace_versions WHERE slug = ? ORDER BY version DESC",
                (slug,),
            ).fetchall()
        return [
            VersionRecord(slug, v, p, c, json.loads(by), bool(m), n, s)
            for v, p, c, by, m, n, s in rows
        ]

    def files(self, slug: str, version: int) -> dict[str, StoredFile]:
        """The files of ``version``, in UTF-8 path order."""
        with self._connect() as db:
            row = db.execute(
                "SELECT files FROM named_workspace_versions WHERE slug = ? AND version = ?",
                (slug, version),
            ).fetchone()
        if row is None:
            raise WorkspaceNotFound(f"named_workspace_not_found: {slug!r} version {version}")
        files = {path: StoredFile(*entry) for path, entry in json.loads(row[0]).items()}
        return dict(sorted(files.items(), key=lambda item: item[0].encode()))

    def blob(self, sha256: str) -> Path:
        if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
            raise ValueError("Malformed blob id")
        return self.objects / sha256

    def file_path(self, slug: str, version: int, path: str) -> tuple[StoredFile, Path]:
        entry = self.files(slug, version).get(safe_relative_path(path))
        if entry is None:
            raise WorkspaceNotFound(f"named_workspace_not_found: {path!r} at version {version}")
        return entry, self.blob(entry.sha256)

    # --- Writes ----------------------------------------------------------------

    def create(self, slug: str, *, created_by: dict[str, str], exist_ok: bool = False) -> None:
        """Create ``slug`` with an empty version 0."""
        validate_slug(slug)
        with self._connect() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO named_workspaces VALUES (?, ?)", (slug, _now())
            ).rowcount
            if not inserted:
                if exist_ok:
                    return
                raise FileExistsError(f"named_workspace_exists: {slug!r}")
            db.execute(
                "INSERT INTO named_workspace_versions VALUES (?, 0, NULL, '{}', ?, ?, 0, 0, 0)",
                (slug, _now(), json.dumps(created_by)),
            )

    def put_blob(self, source: Path) -> tuple[str, int]:
        digest = hashlib.sha256()
        size = 0
        with source.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
                size += len(chunk)
        sha = digest.hexdigest()
        target = self.objects / sha
        if not target.exists():
            draft = self.objects / f".{uuid4().hex}.tmp"
            _clone(source, draft)
            os.chmod(draft, 0o444)
            os.replace(draft, target)
        return sha, size

    def publish(
        self,
        slug: str,
        base_version: int,
        ours: dict[str, StoredFile],
        *,
        created_by: dict[str, str],
    ) -> int:
        """Publish ``ours`` (edited from ``base_version``) as the next version.

        Merges with concurrent versions using Delta's per-path rules; raises
        :class:`NamedWorkspaceConflictError` or :class:`NamedWorkspaceContendedError`.
        """
        base = self.files(slug, base_version) if base_version >= 0 else {}
        candidate, parent, merged = ours, base_version, False
        for _ in range(MAX_PUBLISH_ATTEMPTS):
            try:
                with self._connect() as db:
                    db.execute(
                        "INSERT INTO named_workspace_versions "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            slug,
                            parent + 1,
                            parent,
                            json.dumps(
                                {
                                    p: [f.sha256, f.executable, f.size_bytes]
                                    for p, f in candidate.items()
                                }
                            ),
                            _now(),
                            json.dumps(created_by),
                            int(merged),
                            len(candidate),
                            sum(f.size_bytes for f in candidate.values()),
                        ),
                    )
                return parent + 1
            except sqlite3.IntegrityError:
                head = self.head(slug)
                assert head is not None and head > parent
                theirs = self.files(slug, head)
                sizes = {f.sha256: f.size_bytes for f in (*theirs.values(), *ours.values())}
                result = merge_path_maps(_states(base), _states(ours), _states(theirs))
                if isinstance(result, MergeConflict):
                    conflict = NamedWorkspaceConflictError(slug, result.path, result.reason)
                    raise conflict from None
                candidate = {
                    p: StoredFile(s.sha256, s.executable, sizes[s.sha256])
                    for p, s in result.items()
                }
                parent, merged = head, True
        raise NamedWorkspaceContendedError(
            f"named_workspace_contended: {slug!r} lost {MAX_PUBLISH_ATTEMPTS} publish attempts"
        )

    def materialize(
        self, slug: str, version: int, target: Path, *, read_only: bool
    ) -> dict[str, tuple[int, int, StoredFile]]:
        """Write ``version`` into the empty folder ``target``; return what was written.

        The result maps each path to ``(size, mtime_ns, file)`` so a later scan
        rehashes only files whose size or mtime changed.
        """
        written: dict[str, tuple[int, int, StoredFile]] = {}
        for relative, entry in self.files(slug, version).items():
            destination = target / relative
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            _clone(self.blob(entry.sha256), destination)
            mode = 0o755 if entry.executable else 0o644
            os.chmod(destination, mode & ~0o222 if read_only else mode)
            info = destination.stat()
            written[relative] = (info.st_size, info.st_mtime_ns, entry)
        if read_only:
            for folder, _, _ in os.walk(target):
                os.chmod(folder, 0o555)
        return written


def _states(files: dict[str, StoredFile]) -> dict[str, FileState]:
    return {p: FileState(f.sha256, f.executable) for p, f in files.items()}


def _scan(
    store: LocalNamedWorkspaceStore,
    root: Path,
    loaded: dict[str, tuple[int, int, StoredFile]],
) -> dict[str, StoredFile]:
    files: dict[str, StoredFile] = {}
    for folder, dirnames, filenames in os.walk(root):
        for name in (*dirnames, *filenames):
            if (Path(folder) / name).is_symlink():
                raise ValueError(f"Named workspaces cannot hold symlinks: {name!r}")
        for name in filenames:
            path = Path(folder) / name
            relative = path.relative_to(root).as_posix()
            info = path.stat()
            executable = bool(info.st_mode & stat.S_IXUSR)
            before = loaded.get(relative)
            if (
                before is not None
                and before[0] == info.st_size
                and before[1] == info.st_mtime_ns
                and before[2].executable == executable
            ):
                files[relative] = before[2]
                continue
            sha, size = store.put_blob(path)
            files[relative] = StoredFile(sha, executable, size)
    return files


@dataclass
class _Mount:
    handle: NamedWorkspace
    folder: Path
    loaded: dict[str, tuple[int, int, StoredFile]]
    create: bool


@dataclass
class LocalNamedWorkspaceAttempt:
    """The named workspaces one local step attempt loaded."""

    created_by: dict[str, str]
    store: LocalNamedWorkspaceStore | None = None
    mounts: dict[tuple[str, int | None], _Mount] = field(default_factory=dict)

    def load(self, slug: str, version: int | None, *, create: bool) -> NamedWorkspace:
        key = (slug, version)
        if key in self.mounts:
            return self.mounts[key].handle
        if self.store is None:
            self.store = LocalNamedWorkspaceStore()
        head = self.store.head(slug)
        if head is None and not create:
            raise WorkspaceNotFound(
                f"named_workspace_not_found: {slug!r} (create it with `ava workspaces create "
                f"{slug}` or load it with create=True)"
            )
        loaded_version = version if version is not None else (head if head is not None else 0)
        if head is not None and loaded_version > head:
            raise WorkspaceNotFound(f"named_workspace_not_found: {slug!r} version {version}")
        read_only = version is not None
        folder = self.store.mounts / uuid4().hex / slug
        folder.mkdir(mode=0o700, parents=True)
        loaded = (
            self.store.materialize(slug, loaded_version, folder, read_only=read_only)
            if head is not None
            else {}
        )
        handle = NamedWorkspace.bound(slug, loaded_version, folder, read_only=read_only)
        self.mounts[key] = _Mount(handle, folder, loaded, create)
        return handle

    def commit(self) -> list[tuple[str, int]]:
        """Publish every writable mount the step changed; return what was published."""
        published: list[tuple[str, int]] = []
        assert self.store is not None or not self.mounts
        for mount in self.mounts.values():
            if mount.handle.read_only:
                continue
            assert self.store is not None
            ours = _scan(self.store, mount.folder, mount.loaded)
            if ours == {path: entry for path, (_, _, entry) in mount.loaded.items()}:
                continue
            slug = mount.handle.slug
            if mount.create:
                self.store.create(slug, created_by=self.created_by, exist_ok=True)
            version = self.store.publish(
                slug, mount.handle.version, ours, created_by=self.created_by
            )
            published.append((slug, version))
        return published

    def discard(self) -> None:
        for mount in self.mounts.values():
            for folder, _, _ in os.walk(mount.folder):
                os.chmod(folder, 0o700)
            shutil.rmtree(mount.folder.parent, ignore_errors=True)
        self.mounts.clear()


@contextmanager
def local_named_workspace_attempt(created_by: dict[str, str]) -> Iterator[None]:
    """Give one local step attempt named workspaces, unless its host installed its own.

    The body's success publishes; an exception (failure or skip) publishes nothing.
    """
    if has_named_workspace_host():
        yield
        return
    attempt = LocalNamedWorkspaceAttempt(created_by=created_by)
    try:
        with named_workspace_host(attempt):
            yield
        attempt.commit()
    finally:
        attempt.discard()
