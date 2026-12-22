"""Which project a scanned path belongs to."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, StrictStr, ValidationError

from avalanche.project_file import (
    PROJECT_FILE_NAME,
    ProjectFile,
    imports_avalanche,
    is_excluded_directory,
    load_project_file,
)

# How far below the launch folder a project is found, and how many folders are looked at.
PROJECT_DEPTH = 4
FOLDER_LIMIT = 4000

__all__ = [
    "PROJECT_FILE_NAME",
    "FileProject",
    "LaunchFolderListing",
    "ScanProject",
    "launch_folder_projects",
    "list_launch_folder",
    "load_flow_targets",
    "project_for",
    "projects_under",
]


class _AvalancheToolConfig(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    flow_targets: list[StrictStr] | None = None


class _ToolConfig(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    avalanche: _AvalancheToolConfig | None = None


class _PyprojectConfig(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    tool: _ToolConfig | None = None


@dataclass(frozen=True)
class ScanProject:
    """A project of the local scan: its name and the folder that holds it."""

    name: str
    root: Path


@dataclass(frozen=True)
class FileProject(ScanProject):
    """A project marked by a project file."""

    file: ProjectFile


def project_for(target: Path) -> ScanProject | None:
    """Return the project at or above a path, or None for a path in no project.

    The nearest folder wins: its project file, else a ``pyproject.toml`` that sets
    ``[tool.avalanche].flow_targets``, which older projects use. A project is named
    by its file, else after its folder.
    """
    start = target if target.is_dir() else target.parent
    for directory in (start, *start.parents):
        project_path = directory / PROJECT_FILE_NAME
        if project_path.is_file():
            return _file_project(project_path)
        pyproject_path = directory / "pyproject.toml"
        if not pyproject_path.is_file():
            continue
        try:
            marked = load_flow_targets(pyproject_path) is not None
        except ValueError:
            # A pyproject.toml this code cannot read marks no Avalanche project.
            marked = False
        if marked:
            return ScanProject(name=directory.name or "root", root=directory)
    return None


def launch_folder_projects(folder: Path) -> tuple[FileProject, ...]:
    """The projects a look through the launch folder finds."""
    return tuple(
        _file_project(project / PROJECT_FILE_NAME)
        for project in list_launch_folder(folder).projects
    )


def projects_under(folder: Path) -> tuple[tuple[FileProject, ...], bool]:
    """Return every project below a folder, and whether flow files lie outside them all.

    A project is not searched for another one inside it. A file outside every project
    counts when it imports Avalanche, so scripts beside the projects are not run.
    """
    found: list[FileProject] = []
    loose = False
    for directory, subdirectories, file_names in os.walk(folder):
        if PROJECT_FILE_NAME in file_names:
            found.append(_file_project(Path(directory, PROJECT_FILE_NAME)))
            subdirectories[:] = []
            continue
        subdirectories[:] = sorted(
            name for name in subdirectories if not is_excluded_directory(name)
        )
        loose = loose or any(
            name.endswith(".py")
            and not name.startswith("_")
            and imports_avalanche(Path(directory, name))
            for name in file_names
        )
    return tuple(sorted(found, key=lambda project: project.root)), loose


def load_flow_targets(config_path: Path) -> list[str] | None:
    """Read ``[tool.avalanche].flow_targets``; None when the file does not set it."""
    try:
        with config_path.open("rb") as config_file:
            document = tomllib.load(config_file)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(
            f"Could not parse workspace configuration {config_path}: {exc}"
        ) from exc
    except OSError as exc:
        raise ValueError(
            f"Could not read workspace configuration {config_path}: {exc}"
        ) from exc
    try:
        config = _PyprojectConfig.model_validate(document)
    except ValidationError as exc:
        raise ValueError(
            f"Invalid [tool.avalanche] configuration in {config_path}: {exc}"
        ) from exc
    if config.tool is None or config.tool.avalanche is None:
        return None
    return config.tool.avalanche.flow_targets


@dataclass(frozen=True)
class LaunchFolderListing:
    """The folders looked at, those that hold a project file, and whether that was all."""

    folders: tuple[Path, ...]
    projects: tuple[Path, ...]
    complete: bool


def list_launch_folder(folder: Path) -> LaunchFolderListing:
    """Look for project files, nearest folders first, never inside a project."""
    folders: list[Path] = []
    projects: list[Path] = []
    level = [folder]
    for depth in range(PROJECT_DEPTH + 1):
        below: list[Path] = []
        for directory in level:
            if len(folders) == FOLDER_LIMIT:
                return LaunchFolderListing(tuple(folders), tuple(sorted(projects)), False)
            try:
                with os.scandir(directory) as entries:
                    names = {
                        entry.name: entry.is_dir(follow_symlinks=False) for entry in entries
                    }
            except OSError:
                # Unreadable, or gone since its parent was read.
                continue
            folders.append(directory)
            if names.get(PROJECT_FILE_NAME) is False:
                projects.append(directory)
            elif depth < PROJECT_DEPTH:
                below.extend(
                    directory / name
                    for name in sorted(names)
                    if names[name] and not is_excluded_directory(name)
                )
        level = below
    return LaunchFolderListing(tuple(folders), tuple(sorted(projects)), True)


def _file_project(project_path: Path) -> FileProject:
    project = load_project_file(project_path)
    return FileProject(
        name=project.name or project.root.name or "root", root=project.root, file=project
    )
