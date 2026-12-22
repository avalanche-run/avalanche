"""Workspaces: org-level, slug-addressed, versioned directories shared across runs.

Step code loads one with ``ava.Workspace.load("slug")``. The host mounts a
private copy of a version for the attempt; when the step succeeds and changed
it, the host publishes the next version. A pinned load (``version=N``) is
read-only. This module is host-neutral: a host (the local operator, or Delta's
runtime) implements :class:`WorkspaceHost` and installs it around each
step attempt with :func:`workspace_host`.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Literal, Protocol
from uuid import UUID

SLUG_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
MAX_PUBLISH_ATTEMPTS = 8
"""How many times a host tries to publish the next version before giving up."""

MergeConflictReason = Literal[
    "edit_edit", "delete_edit", "file_tree", "name_collision", "executable_bit"
]


def validate_slug(slug: str) -> str:
    """Return ``slug`` if it is a valid workspace slug, else raise ``ValueError``."""
    if type(slug) is not str or SLUG_PATTERN.fullmatch(slug) is None:
        raise ValueError(
            f"Invalid workspace slug {slug!r}: use lowercase letters, digits, '-' and '_', "
            "start with a letter, at most 64 characters"
        )
    return slug


_SLUG_DIGEST = 16
_KEPT_PART = re.compile(r"[a-z0-9_-]+")
_LOOKS_HASHED = re.compile(rf"-[0-9a-f]{{{_SLUG_DIGEST}}}$")
_SLUG_PREFIX = re.compile(r"[a-z][a-z0-9_-]{0,31}")


def workspace_slug(*parts: str | int | UUID, prefix: str | None = None) -> str:
    """Turn a key (an email, a customer id, a title) into a valid workspace slug.

    A key that already fits is kept: ``workspace_slug("acme", prefix="customer")``
    is ``customer-acme``. Otherwise the key is lowercased, other characters become
    ``-``, and a hash of the original key is appended, so ``ACME Corp`` and
    ``acme-corp`` get different slugs. The same call always returns the same slug.
    Slugs differ for different keys passed the same way: same ``prefix``, same
    number of parts.
    """
    if not parts:
        raise ValueError("workspace_slug() needs at least one key part")
    if prefix is not None and _SLUG_PREFIX.fullmatch(prefix) is None:
        raise ValueError(
            f"Invalid workspace slug prefix {prefix!r}: use lowercase letters, digits, "
            "'-' and '_', start with a letter, at most 32 characters"
        )
    keys = [_slug_key(part) for part in parts]
    head = "" if prefix is None else f"{prefix}-"
    kept = head + "-".join(keys)
    if (
        all(_KEPT_PART.fullmatch(key) for key in keys)
        and not any("-" in key for key in keys[:-1])
        and SLUG_PATTERN.fullmatch(kept)
        and not _LOOKS_HASHED.search(kept)
    ):
        return kept
    # ASCII rules only: Unicode tables change between Python versions, slugs must not.
    digest = hashlib.sha256(json.dumps(keys).encode("ascii")).hexdigest()[:_SLUG_DIGEST]
    stem = "-".join(re.sub(r"[^a-z0-9_]+", "-", _ascii_lower(key)).strip("-") for key in keys)
    stem = re.sub(r"-{2,}", "-", stem).strip("-")
    if not head and not re.match(r"[a-z]", stem):
        stem = f"k-{stem}" if stem else "k"
    body = (head + stem)[: 64 - 1 - _SLUG_DIGEST].rstrip("-")
    return f"{body}-{digest}"


def _slug_key(part: str | int | UUID) -> str:
    if isinstance(part, str):
        key = str.__str__(part)
    elif isinstance(part, UUID):
        key = str(part)
    elif isinstance(part, int) and not isinstance(part, bool):
        key = int.__repr__(part)
    else:
        raise TypeError(
            f"workspace_slug() takes str, int or UUID key parts, not {type(part).__name__}; "
            "convert it to a string that never changes for the same key"
        )
    if not key:
        raise ValueError("workspace_slug() key parts cannot be empty")
    return key


def _ascii_lower(key: str) -> str:
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in key)


class WorkspaceNotFound(LookupError):  # noqa: N818 (name fixed by the design note)
    """The workspace (or the pinned version) does not exist."""

    code = "workspace_not_found"


class WorkspaceConflictError(RuntimeError):
    """Publishing would overwrite a concurrent change to the same path."""

    code = "workspace_conflict"

    def __init__(self, slug: str, path: str, reason: MergeConflictReason):
        super().__init__(f"{self.code}: workspace {slug!r} path {path!r} ({reason})")
        self.slug, self.path, self.reason = slug, path, reason


class WorkspaceContendedError(RuntimeError):
    """Too many concurrent writers: the publish lost every compare-and-swap."""

    code = "workspace_contended"


NOT_AN_IO_TYPE = (
    "Workspace is not an input/output type; use ava.Directory to pass files "
    "between steps and runs"
)
"""Why ``ava.Workspace`` is refused in a step, input or output type."""


class Workspace:
    """A loaded version of a workspace, mounted for the current step attempt.

    Step code loads one with ``ava.Workspace.load(slug)``. ``path`` is the
    mounted directory, ``version`` the version loaded and ``slug`` its name. A
    workspace is shared state, never a value: it is not a step argument, run
    input or output type, and ``ava.Workspace()`` does not name the run's files
    (that is ``ava.Directory()``).
    """

    __slots__ = ("_path", "read_only", "slug", "version")

    def __init__(self, *args: object, **kwargs: object) -> None:
        raise TypeError(
            "ava.Workspace() is not a constructor: load a workspace in step code with "
            "ava.Workspace.load(slug); the run's own files are ava.Directory()"
        )

    @classmethod
    def bound(cls, slug: str, version: int, path: Path, *, read_only: bool) -> Workspace:
        """A handle a host returns after mounting ``version`` at ``path``."""
        if type(version) is not int or version < 0:
            raise ValueError("Workspace version must be a non-negative integer")
        handle = object.__new__(cls)
        handle.slug = validate_slug(slug)
        handle.version = version
        handle.read_only = read_only
        handle._path = path
        return handle

    @classmethod
    def load(
        cls,
        slug: str,
        *,
        version: int | None = None,
        create: bool = False,
        expire_after: timedelta | Literal["never"] | None = None,
    ) -> Workspace:
        """Load the workspace ``slug`` inside step code.

        Loads the latest version, or ``version`` pinned read-only. The step's
        changes publish the next version when it succeeds. An unknown slug raises
        ``WorkspaceNotFound`` unless ``create=True``.

        ``expire_after`` deletes the workspace once nothing has loaded or saved it
        for that long. It is kept with the workspace: a load without it leaves it as
        it is, and ``"never"`` clears it.
        """
        return load_workspace(slug, version=version, create=create, expire_after=expire_after)

    @property
    def path(self) -> Path:
        """The mounted directory to read and (unless pinned) write."""
        return self._path

    def __repr__(self) -> str:
        return f"Workspace(slug={self.slug!r}, version={self.version})"

    @classmethod
    def __get_pydantic_core_schema__(cls, source: object, handler: object) -> object:
        raise TypeError(NOT_AN_IO_TYPE)

    def __reduce__(self) -> object:
        raise TypeError(NOT_AN_IO_TYPE)


def refuse_workspace_annotation(
    annotation: object, where: str, _seen: set | None = None
) -> None:
    """Raise ``TypeError`` if ``annotation`` names ``Workspace`` anywhere inside it.

    Follows ``type`` aliases, generic arguments, and the fields of dataclasses,
    pydantic models and TypedDicts, so a nested or aliased Workspace is refused too.
    """
    import dataclasses
    import typing

    seen = set() if _seen is None else _seen
    if id(annotation) in seen:
        return
    seen.add(id(annotation))
    if annotation is Workspace:
        raise TypeError(f"{where}: {NOT_AN_IO_TYPE}")
    if isinstance(annotation, typing.TypeAliasType):
        refuse_workspace_annotation(annotation.__value__, where, seen)
    origin = typing.get_origin(annotation)
    if isinstance(origin, typing.TypeAliasType):
        refuse_workspace_annotation(origin, where, seen)
    for argument in typing.get_args(annotation):
        refuse_workspace_annotation(argument, where, seen)
    if isinstance(origin, type) and origin is not annotation:
        # A specialized generic (GenericBundle[int]): its class's own fields count too.
        refuse_workspace_annotation(origin, where, seen)
    if isinstance(annotation, type):
        fields: list[object] = []
        if dataclasses.is_dataclass(annotation):
            try:
                hints = typing.get_type_hints(annotation)
            except Exception:  # noqa: BLE001 - unresolved names fall back to raw fields
                hints = {}
            fields = [hints.get(f.name, f.type) for f in dataclasses.fields(annotation)]
        elif typing.is_typeddict(annotation):
            fields = list(typing.get_type_hints(annotation).values())
        elif isinstance(getattr(annotation, "model_fields", None), dict):
            fields = [f.annotation for f in annotation.model_fields.values()]
        for field in fields:
            refuse_workspace_annotation(field, where, seen)


def refuse_workspace_value(value: object, where: str, _depth: int = 0) -> None:
    """Raise ``TypeError`` if a loaded ``Workspace`` is inside a step's arguments or result.

    Its mount ends with the attempt, so it must never cross a step boundary.
    """
    import dataclasses

    if isinstance(value, Workspace):
        raise TypeError(f"{where}: {NOT_AN_IO_TYPE}")
    if _depth > 64 or isinstance(value, (str, bytes, int, float, bool, type(None))):
        return
    if isinstance(value, dict):
        children = list(value.values())
    elif isinstance(value, (list, tuple, set, frozenset)):
        children = list(value)
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        children = [getattr(value, f.name, None) for f in dataclasses.fields(value)]
    elif isinstance(getattr(type(value), "model_fields", None), dict):
        children = [getattr(value, name, None) for name in type(value).model_fields]
    else:
        return
    for child in children:
        refuse_workspace_value(child, where, _depth + 1)


class WorkspaceHost(Protocol):
    """What a host provides so steps can load workspaces."""

    def load(
        self,
        slug: str,
        version: int | None,
        *,
        create: bool,
        expire_after_seconds: int | None = None,
    ) -> Workspace:
        """Mount ``version`` (latest when ``None``) for this attempt and return it bound.

        ``create`` makes an unknown slug load as an empty version 0 that is
        created on first publish. Raises :class:`WorkspaceNotFound` otherwise.
        ``expire_after_seconds`` sets the workspace's expiry, ``0`` clears it and
        ``None`` leaves it; every load and publish renews it.
        """
        ...


_host: ContextVar[WorkspaceHost | None] = ContextVar("avalanche_workspace_host", default=None)


def current_workspace_host() -> WorkspaceHost:
    host = _host.get()
    if host is None:
        raise RuntimeError(
            "Workspace.load() is available only inside step code run by an Avalanche host"
        )
    return host


def has_workspace_host() -> bool:
    return _host.get() is not None


@contextmanager
def workspace_host(host: WorkspaceHost) -> Iterator[WorkspaceHost]:
    """Install ``host`` for the step attempt running in this context."""
    token = _host.set(host)
    try:
        yield host
    finally:
        _host.reset(token)


MIN_EXPIRY_SECONDS = 60
MAX_EXPIRY_SECONDS = 10 * 366 * 86400


def expiry_seconds(expire_after: timedelta | Literal["never"] | None) -> int | None:
    """``expire_after`` in whole seconds; ``0`` for ``"never"``, ``None`` when not given."""
    if expire_after is None:
        return None
    if expire_after == "never":
        return 0
    if not isinstance(expire_after, timedelta):
        raise TypeError('expire_after must be a datetime.timedelta or "never"')
    seconds = int(expire_after.total_seconds())
    if not MIN_EXPIRY_SECONDS <= seconds <= MAX_EXPIRY_SECONDS:
        raise ValueError("expire_after must be between 1 minute and 10 years")
    return seconds


def load_workspace(
    slug: str,
    *,
    version: int | None = None,
    create: bool = False,
    expire_after: timedelta | Literal["never"] | None = None,
) -> Workspace:
    validate_slug(slug)
    if version is not None and (type(version) is not int or version < 0):
        raise ValueError("Workspace version must be a non-negative integer")
    if version is not None and create:
        raise ValueError("create=True cannot be combined with a pinned version")
    if version is not None and expire_after is not None:
        raise ValueError("expire_after cannot be combined with a pinned version")
    expiry = expiry_seconds(expire_after)
    host = current_workspace_host()
    if expiry is None:
        return host.load(slug, version, create=create)
    return host.load(slug, version, create=create, expire_after_seconds=expiry)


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

    Paths are POSIX relative file paths. Rules match Delta's per-path directory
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
