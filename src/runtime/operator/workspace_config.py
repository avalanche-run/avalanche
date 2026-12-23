"""Workspace-scoped default flow target resolution for local CLI commands."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

from avalanche.project_file import PROJECT_FILE_NAME, load_project_file

from .discovery import ConfiguredRoot, configure_roots, project_folder
from .project_roots import load_flow_targets

_NO_PROJECT = (
    f"No {PROJECT_FILE_NAME} here or in a parent folder: start ava dev inside a project, "
    "or run ava init."
)
_NO_TARGETS = (
    "No workflow targets configured. Pass FLOW [FLOW ...], or add an "
    f'{PROJECT_FILE_NAME} with a flows list, for example: flows = ["src"]'
)


@dataclass(frozen=True)
class WorkflowTargetSelection:
    """Validated workflow targets and the workspace configuration that supplied them."""

    paths: tuple[str, ...]
    roots: tuple[ConfiguredRoot, ...]
    config_path: Path | None = None

    @property
    def started_in(self) -> str | None:
        """The folder name of the project that supplied the targets, if one did."""
        return None if self.config_path is None else self.config_path.parent.name


def load_project_env(selection: WorkflowTargetSelection) -> Path | None:
    """Add the project's ``.env`` to this process's environment, which runs inherit.

    The file sits at the project root, next to the project file; a missing one is fine.
    A name the shell already sets keeps the shell's value, as with other .env readers.
    Values are never logged. Returns the file read, if any.
    """
    if not selection.roots:
        return None
    path = project_folder(selection.roots[0]) / ".env"
    if not path.is_file():
        return None
    for name, value in dotenv_values(path).items():
        if value is not None:
            os.environ.setdefault(name, value)
    return path


def format_scan_targets(selection: WorkflowTargetSelection) -> tuple[str, ...]:
    """Render the validated absolute targets that discovery will scan."""
    source = (
        "command line"
        if selection.config_path is None
        else f"workspace config: {selection.config_path}"
    )
    return (
        f"  Scan targets ({source}):",
        *(
            f"    - {root.target} " f"({'directory' if root.target.is_dir() else 'file'})"
            for root in selection.roots
        ),
    )


def select_workflow_targets(
    explicit_paths: list[str],
    *,
    working_directory: Path | None = None,
    allow_none: bool = False,
) -> WorkflowTargetSelection:
    """Resolve explicit targets or safe workspace defaults without a CWD fallback.

    Without explicit targets, the nearest folder that configures some wins, searching
    upward: its ``avalanche.toml``, else ``[tool.avalanche].flow_targets`` in its
    ``pyproject.toml``, which older projects still use. When no folder does, the command
    stops; with ``allow_none``, as ava dev does, it says to start inside a project.
    """
    if explicit_paths:
        roots = configure_roots(explicit_paths)
        return WorkflowTargetSelection(paths=tuple(explicit_paths), roots=roots)

    directory = (working_directory or Path.cwd()).resolve()
    for candidate_directory in (directory, *directory.parents):
        project_path = candidate_directory / PROJECT_FILE_NAME
        if project_path.is_file():
            project = load_project_file(project_path)
            return _selection(
                tuple(str(path) for path in project.flow_paths), project_path, "flows"
            )
        pyproject_path = candidate_directory / "pyproject.toml"
        if not pyproject_path.is_file():
            continue
        flow_targets = load_flow_targets(pyproject_path)
        if flow_targets is None:
            continue
        if not flow_targets:
            raise ValueError(_NO_TARGETS)
        return _selection(
            tuple(_workspace_target_path(value, candidate_directory) for value in flow_targets),
            pyproject_path,
            "[tool.avalanche].flow_targets",
        )
    raise ValueError(_NO_PROJECT if allow_none else _NO_TARGETS)


def _selection(paths: tuple[str, ...], config_path: Path, key: str) -> WorkflowTargetSelection:
    try:
        roots = configure_roots(list(paths))
    except ValueError as exc:
        raise ValueError(f"Invalid {key} in {config_path}: {exc}") from exc
    return WorkflowTargetSelection(paths=paths, roots=roots, config_path=config_path)


def _workspace_target_path(value: str, workspace_root: Path) -> str:
    alias, raw_path = _split_alias(value)
    if not raw_path.strip():
        raise ValueError("Workspace flow target must not be empty")
    try:
        path = Path(raw_path).expanduser()
    except RuntimeError as exc:
        raise ValueError(
            f"Workspace flow target has an unresolved home directory: {raw_path}"
        ) from exc
    if not path.is_absolute():
        path = workspace_root / path
    if alias is None:
        return str(path)
    return f"{alias}={path}"


def _split_alias(value: str) -> tuple[str | None, str]:
    if "=" not in value:
        return None, value
    alias, path = value.split("=", 1)
    if alias and path:
        return alias, path
    return None, value
