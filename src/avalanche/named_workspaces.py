"""Named workspaces: org-level, slug-addressed, versioned directories shared across runs.

Step code loads one with ``ava.Workspace.named("slug")``. The host mounts a
private copy of a version for the attempt; when the step succeeds and changed
it, the host publishes the next version. A pinned load (``version=N``) is
read-only. This module is host-neutral: a host (the local operator, or Delta's
runtime) implements :class:`NamedWorkspaceHost` and installs it around each
step attempt with :func:`named_workspace_host`.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, PrivateAttr, model_serializer

SLUG_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
MAX_PUBLISH_ATTEMPTS = 8
"""How many times a host tries to publish the next version before giving up."""

MergeConflictReason = Literal[
    "edit_edit", "delete_edit", "file_tree", "name_collision", "executable_bit"
]


def validate_slug(slug: str) -> str:
    """Return ``slug`` if it is a valid named workspace slug, else raise ``ValueError``."""
    if type(slug) is not str or SLUG_PATTERN.fullmatch(slug) is None:
        raise ValueError(
            f"Invalid workspace slug {slug!r}: use lowercase letters, digits, '-' and '_', "
            "start with a letter, at most 64 characters"
        )
    return slug


class WorkspaceNotFound(LookupError):  # noqa: N818 (name fixed by the design note)
    """The named workspace (or the pinned version) does not exist."""

    code = "named_workspace_not_found"


class NamedWorkspaceConflictError(RuntimeError):
    """Publishing would overwrite a concurrent change to the same path."""

    code = "named_workspace_conflict"

    def __init__(self, slug: str, path: str, reason: MergeConflictReason):
        super().__init__(f"{self.code}: workspace {slug!r} path {path!r} ({reason})")
        self.slug, self.path, self.reason = slug, path, reason


class NamedWorkspaceContendedError(RuntimeError):
    """Too many concurrent writers: the publish lost every compare-and-swap."""

    code = "named_workspace_contended"


class NamedWorkspace(BaseModel):
    """A loaded version of a named workspace, mounted for the current step attempt.

    ``path`` is the mounted directory, ``version`` the version loaded and
    ``slug`` its name. Across a step boundary it travels as its
    ``(slug, version)`` reference and loads again pinned, read-only.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    slug: str
    version: int
    read_only: bool = True
    _directory_path: Path | None = PrivateAttr(default=None)

    @classmethod
    def bound(cls, slug: str, version: int, path: Path, *, read_only: bool) -> NamedWorkspace:
        """A handle a host returns after mounting ``version`` at ``path``."""
        handle = cls(slug=validate_slug(slug), version=version, read_only=read_only)
        handle._directory_path = path
        return handle

    @property
    def path(self) -> Path:
        if self._directory_path is None:
            loaded = current_named_workspace_host().load(self.slug, self.version, create=False)
            self._directory_path = loaded.path
        return self._directory_path

    @model_serializer(mode="plain")
    def _serialize(self) -> dict[str, str | int]:
        return {"kind": "named_workspace", "slug": self.slug, "version": self.version}


class NamedWorkspaceHost(Protocol):
    """What a host provides so steps can load named workspaces."""

    def load(self, slug: str, version: int | None, *, create: bool) -> NamedWorkspace:
        """Mount ``version`` (latest when ``None``) for this attempt and return it bound.

        ``create`` makes an unknown slug load as an empty version 0 that is
        created on first publish. Raises :class:`WorkspaceNotFound` otherwise.
        """
        ...


_host: ContextVar[NamedWorkspaceHost | None] = ContextVar(
    "avalanche_named_workspace_host", default=None
)


def current_named_workspace_host() -> NamedWorkspaceHost:
    host = _host.get()
    if host is None:
        raise RuntimeError(
            "Workspace.named() is available only inside step code run by an Avalanche host"
        )
    return host


def has_named_workspace_host() -> bool:
    return _host.get() is not None


@contextmanager
def named_workspace_host(host: NamedWorkspaceHost) -> Iterator[NamedWorkspaceHost]:
    """Install ``host`` for the step attempt running in this context."""
    token = _host.set(host)
    try:
        yield host
    finally:
        _host.reset(token)


def load_named_workspace(
    slug: str, *, version: int | None = None, create: bool = False
) -> NamedWorkspace:
    validate_slug(slug)
    if version is not None and (type(version) is not int or version < 0):
        raise ValueError("Named workspace version must be a non-negative integer")
    if version is not None and create:
        raise ValueError("create=True cannot be combined with a pinned version")
    return current_named_workspace_host().load(slug, version, create=create)


# --- Host-neutral merge (same rules and reasons as Delta's ``_merge_trees``) ---


@dataclass(frozen=True)
class FileState:
    sha256: str
    executable: bool


PathMap = Mapping[str, FileState]


@dataclass(frozen=True)
class MergeConflict:
    path: str
    reason: MergeConflictReason


def _as_tree(files: PathMap) -> dict[str, object]:
    root: dict[str, object] = {}
    for path, state in files.items():
        parts = path.split("/")
        node = root
        for part in parts[:-1]:
            child = node.setdefault(part, {})
            if not isinstance(child, dict):
                raise ValueError(f"Path {path!r} is below file {part!r}")
            node = child
        node[parts[-1]] = state
    return root


def _flatten(tree: Mapping[str, object], prefix: str, out: dict[str, FileState]) -> None:
    for name, entry in tree.items():
        path = f"{prefix}{name}"
        if isinstance(entry, FileState):
            out[path] = entry
        else:
            assert isinstance(entry, dict)
            _flatten(entry, f"{path}/", out)


def _merge_dir(
    base: Mapping[str, object] | None,
    branches: tuple[Mapping[str, object] | None, ...],
    prefix: str,
) -> dict[str, object]:
    base_entries = base or {}
    branch_entries = tuple(b or {} for b in branches)
    names = sorted(
        set(base_entries).union(*(set(b) for b in branch_entries)),
        key=lambda name: name.encode("utf-8"),
    )
    merged: dict[str, object] = {}
    for name in names:
        base_entry = base_entries.get(name)
        candidates = tuple(b.get(name) for b in branch_entries)
        changed = [entry for entry in candidates if entry != base_entry]
        distinct: list[object] = []
        for entry in changed:
            if entry not in distinct:
                distinct.append(entry)
        path = f"{prefix}{name}"
        if not distinct:
            entry = base_entry
        elif len(distinct) == 1:
            entry = distinct[0]
        else:
            if None in distinct:
                raise _ConflictError(path, "delete_edit")
            kinds = {isinstance(e, FileState) for e in distinct}
            if base_entry is not None:
                kinds.add(isinstance(base_entry, FileState))
            if len(kinds) != 1:
                raise _ConflictError(path, "file_tree")
            if isinstance(distinct[0], FileState):
                if len({e.executable for e in distinct if isinstance(e, FileState)}) > 1:
                    raise _ConflictError(path, "executable_bit")
                raise _ConflictError(path, "edit_edit")
            entry = _merge_dir(
                base_entry if isinstance(base_entry, dict) else None,
                tuple(c if isinstance(c, dict) else None for c in candidates),
                f"{path}/",
            )
        if entry is not None:
            merged[name] = entry
    folded: dict[str, str] = {}
    for name in merged:
        prior = folded.get(name.casefold())
        if prior is not None and prior != name:
            canonical = min((prior, name), key=lambda n: n.encode("utf-8"))
            raise _ConflictError(f"{prefix}{canonical}", "name_collision")
        folded[name.casefold()] = name
    return merged


class _ConflictError(Exception):
    def __init__(self, path: str, reason: MergeConflictReason):
        self.conflict = MergeConflict(path, reason)


def merge_path_maps(
    base: PathMap, ours: PathMap, theirs: PathMap
) -> dict[str, FileState] | MergeConflict:
    """Three-way merge of file maps; returns the merged map or the first conflict.

    Paths are POSIX relative file paths. Rules match Delta's per-path workspace
    merge: one-sided changes win, identical changes agree, divergent edits to
    the same path conflict.
    """
    try:
        tree = _merge_dir(_as_tree(base), (_as_tree(ours), _as_tree(theirs)), "")
    except _ConflictError as conflict:
        return conflict.conflict
    out: dict[str, FileState] = {}
    _flatten(tree, "", out)
    return out
