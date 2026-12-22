"""The project file, ``avalanche.toml``: one reader shared by every host.

The file marks the root of an Avalanche project. Hosts take flow paths, declared
environment names, time budgets and the cloud link from here instead of parsing
the file themselves, so a project means the same thing wherever it runs.

This module imports only the standard library and pydantic, so a host that cannot
depend on the whole package can carry a copy of it. Keep it that way.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictStr,
    StringConstraints,
    ValidationError,
    field_validator,
)

PROJECT_FILE_NAME = "avalanche.toml"

_FLOWS_HINT = (
    "Add a line that lists the files or folders holding your flows, relative to "
    'this file, for example: flows = ["src"]'
)
_EXCLUDED_DIRECTORY_NAMES = frozenset({"__pycache__", "build", "dist", "node_modules", "venv"})
_AVALANCHE_IMPORT = re.compile(
    r"^[ \t]*(?:import[ \t]+avalanche\b|from[ \t]+avalanche(?:\.[\w.]+)?[ \t]+import\b)",
    re.MULTILINE,
)

_Text = Annotated[StrictStr, StringConstraints(min_length=1, pattern=r"^\S(.*\S)?$")]
_EnvName = Annotated[StrictStr, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
_Seconds = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]


class ProjectFileError(ValueError):
    """The project file is unreadable, or does not follow the format."""


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FlowTimeouts(_Section):
    """Time budgets of one flow, in seconds."""

    default_s: _Seconds | None = None
    steps: dict[_Text, _Seconds] = Field(default_factory=dict)


class CloudLink(_Section):
    """Where the project lives on Avalanche Cloud."""

    organization: _Text | None = None
    project: _Text | None = None
    api_url: _Text | None = None


class _Document(_Section):
    name: _Text | None = None
    flows: list[StrictStr] = Field(min_length=1)
    env: dict[_Text, list[_EnvName]] = Field(default_factory=dict)
    timeouts: dict[_Text, FlowTimeouts] = Field(default_factory=dict)
    cloud: CloudLink = Field(default_factory=CloudLink)

    @field_validator("flows")
    @classmethod
    def _flows_stay_in_the_project(cls, flows: list[str]) -> list[str]:
        normalized = [_project_relative(value) for value in flows]
        if len(set(normalized)) != len(normalized):
            raise ValueError("a path is listed twice")
        return normalized

    @field_validator("env")
    @classmethod
    def _env_names_are_listed_once(cls, env: dict[str, list[str]]) -> dict[str, list[str]]:
        for flow, names in env.items():
            if len(set(names)) != len(names):
                raise ValueError(f"{flow} lists a name twice")
        return env


@dataclass(frozen=True)
class ProjectFile:
    """A validated ``avalanche.toml`` and where it was read from."""

    path: Path
    name: str | None
    flows: tuple[str, ...]
    env: Mapping[str, tuple[str, ...]]
    timeouts: Mapping[str, FlowTimeouts]
    cloud: CloudLink

    @property
    def root(self) -> Path:
        """The project folder: the one that holds the file."""
        return self.path.parent

    @property
    def flow_paths(self) -> tuple[Path, ...]:
        """The files and folders to scan for flows, as absolute paths."""
        return tuple(self.root / flow for flow in self.flows)


def find_project_file(start: Path) -> Path | None:
    """Return the nearest ``avalanche.toml``, from ``start`` upward."""
    current = start.resolve()
    if current.is_file():
        current = current.parent
    for directory in (current, *current.parents):
        candidate = directory / PROJECT_FILE_NAME
        if candidate.is_file():
            return candidate
    return None


def load_project_file(path: Path) -> ProjectFile:
    """Read and validate one project file."""
    try:
        with path.open("rb") as project_file:
            document = tomllib.load(project_file)
    except tomllib.TOMLDecodeError as exc:
        raise ProjectFileError(f"Could not parse {path}: {exc}") from exc
    except OSError as exc:
        raise ProjectFileError(f"Could not read {path}: {exc}") from exc
    if document.get("flows") in (None, []):
        proposed = propose_flows(path.parent)
        if not proposed:
            raise ProjectFileError(f"{path} has no flows list. {_FLOWS_HINT}")
        raise ProjectFileError(
            f"{path} has no flows list. Add this line, which names what imports "
            f"Avalanche in this folder: {render_flows(proposed)}"
        )
    try:
        parsed = _Document.model_validate(document)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: "
            f"{'unknown key' if error['type'] == 'extra_forbidden' else error['msg']}"
            for error in exc.errors()
        )
        raise ProjectFileError(f"Invalid {path}: {problems}") from exc
    return ProjectFile(
        path=path.resolve(),
        name=parsed.name,
        flows=tuple(parsed.flows),
        env={flow: tuple(names) for flow, names in parsed.env.items()},
        timeouts=parsed.timeouts,
        cloud=parsed.cloud,
    )


def is_excluded_directory(name: str) -> bool:
    """Return whether a folder is outside a project's flow source: never scanned."""
    return name.startswith(".") or name.lower() in _EXCLUDED_DIRECTORY_NAMES


def propose_flows(root: Path) -> tuple[str, ...]:
    """Propose a ``flows`` list for a folder from the files that import Avalanche.

    Reads source text only and imports nothing, so it is safe on a folder nobody has
    run yet. A matching file directly in the folder is proposed by name. Matching files
    deeper down are proposed as one path per top-level folder: the deepest folder that
    holds them all, so a flow added beside them later is found too. Folders and files
    the scan skips are skipped here. The result is a proposal for a person to confirm.
    """
    matches: dict[str, list[PurePosixPath]] = {}
    for directory, subdirectories, file_names in os.walk(root):
        subdirectories[:] = sorted(
            name for name in subdirectories if not is_excluded_directory(name)
        )
        for name in sorted(file_names):
            if not name.endswith(".py") or name.startswith("_"):
                continue
            source = Path(directory, name)
            if not imports_avalanche(source):
                continue
            relative = PurePosixPath(source.relative_to(root).as_posix())
            matches.setdefault(relative.parts[0], []).append(relative)
    return tuple(
        sorted(
            top if len(files[0].parts) == 1 else _common_folder(files)
            for top, files in matches.items()
        )
    )


def imports_avalanche(source: Path) -> bool:
    """Whether a Python file imports Avalanche, read as text and never imported."""
    text = source.read_text("utf-8", errors="replace")
    return _AVALANCHE_IMPORT.search(text) is not None


def _common_folder(files: list[PurePosixPath]) -> str:
    shared: list[str] = []
    for level in zip(*(file.parent.parts for file in files), strict=False):
        if len(set(level)) != 1:
            break
        shared.append(level[0])
    return "/".join(shared)


def render_flows(flows: tuple[str, ...]) -> str:
    """Write a ``flows`` list as the line ``avalanche.toml`` holds."""
    return f"flows = [{', '.join(json.dumps(flow, ensure_ascii=False) for flow in flows)}]"


def _project_relative(value: str) -> str:
    """Normalize one ``flows`` entry to a POSIX path inside the project."""
    if not value.strip() or value != value.strip():
        raise ValueError(f"{value!r} is blank or padded with spaces")
    if "\\" in value or "=" in value or value.startswith(("/", "~")):
        raise ValueError(
            f"{value!r} must be a plain path relative to the project file, written with '/'"
        )
    path = PurePosixPath(value)
    if ".." in path.parts:
        raise ValueError(f"{value!r} leaves the project folder")
    return str(path)
