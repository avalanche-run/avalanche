"""Live workflow source resolution and watcher policy."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

from .discovery import ConfiguredRoot, resolve_import_root
from .models import WorkflowLocator
from .source_policy import is_excluded_directory, is_path_in_excluded_directory

_CREDENTIAL_NAMES = {
    ".npmrc",
    ".netrc",
    "terraform.tfstate",
    "terraform.tfstate.backup",
    "credentials",
    "credentials.json",
    "id_dsa",
    "id_ed25519",
    "id_rsa",
}
_CREDENTIAL_SUFFIXES = {
    ".db",
    ".key",
    ".p12",
    ".pem",
    ".pfx",
    ".pyc",
    ".pyo",
    ".sqlite",
    ".sqlite3",
    ".tfstate",
}


def resolve_watch_roots(
    configured_roots: tuple[ConfiguredRoot, ...],
    locators: tuple[WorkflowLocator, ...],
) -> tuple[Path, ...]:
    """Return deterministic, non-overlapping roots covering live imports."""
    roots_by_alias = {root.alias: root for root in configured_roots}
    resolved = {resolve_import_root(root) for root in configured_roots}
    for locator in locators:
        configured_root = roots_by_alias[locator.root_alias]
        source_file = configured_root.path / locator.relative_file
        resolved.add(resolve_import_root(configured_root, source_file))
    candidates = sorted(
        resolved,
        key=lambda path: (len(path.parts), path.as_posix()),
    )
    roots: list[Path] = []
    for candidate in candidates:
        if any(candidate == root or candidate.is_relative_to(root) for root in roots):
            continue
        roots.append(candidate)
    return tuple(roots)


def iter_source_folders(source_roots: tuple[Path, ...]) -> Iterator[Path]:
    """Yield the source folders at and below each root, without the excluded ones."""
    for root in source_roots:
        for directory, subdirectories, _ in os.walk(root):
            subdirectories[:] = [
                name for name in subdirectories if not is_excluded_directory(name)
            ]
            yield Path(directory)


def iter_source_paths(source_roots: tuple[str | Path, ...]) -> tuple[Path, ...]:
    """Return watched source files while pruning generated and sensitive directories."""
    paths: list[Path] = []
    for source_root in source_roots:
        root = Path(source_root).resolve()
        if not root.is_dir():
            continue
        for directory, subdirectories, file_names in os.walk(root):
            subdirectories[:] = sorted(
                name for name in subdirectories if not is_excluded_directory(name)
            )
            paths.extend(
                candidate
                for name in sorted(file_names)
                if (candidate := Path(directory, name)).is_file()
                and not _exclude_file(candidate.name)
            )
    return tuple(sorted(paths))


def resolve_live_source(
    configured_root: ConfiguredRoot, locator: WorkflowLocator
) -> tuple[Path, str]:
    """Return the normal live import root and workflow path within it."""
    configured_path = configured_root.path.resolve()
    source_file = (configured_path / locator.relative_file).resolve()
    if not source_file.is_relative_to(configured_path) or not source_file.is_file():
        raise FileNotFoundError(f"Workflow source is unavailable: {locator.relative_file}")

    import_root = resolve_import_root(configured_root, source_file)
    return import_root, source_file.relative_to(import_root).as_posix()


def is_source_path_included(path: str | Path, source_roots: tuple[str | Path, ...]) -> bool:
    """Return whether a changed Python source belongs to watched development source."""
    included_path = _included_source_path(path, source_roots)
    return included_path is not None and included_path[0].suffix == ".py"


def is_watch_path_included(path: str | Path, source_roots: tuple[str | Path, ...]) -> bool:
    """Return whether a source-root change should refresh workflow discovery."""
    return _included_source_path(path, source_roots) is not None


def _included_source_path(
    path: str | Path, source_roots: tuple[str | Path, ...]
) -> tuple[Path, Path] | None:
    """Return a safe source-root path and its relative location."""
    candidate = Path(path).resolve()
    roots = tuple(Path(root).resolve() for root in source_roots)
    containing_root = next(
        (root for root in roots if candidate == root or candidate.is_relative_to(root)),
        None,
    )
    if containing_root is None:
        return None
    relative = candidate.relative_to(containing_root)
    if not relative.parts or is_path_in_excluded_directory(relative):
        return None
    if _exclude_file(relative.name):
        return None
    return candidate, relative


def _exclude_file(name: str) -> bool:
    lowered = name.lower()
    stem = Path(lowered).stem
    return (
        lowered.startswith(".env")
        or lowered.startswith("secrets.")
        or stem == "secrets"
        or lowered.endswith(".tfstate.backup")
        or lowered in _CREDENTIAL_NAMES
        or Path(lowered).suffix in _CREDENTIAL_SUFFIXES
    )
