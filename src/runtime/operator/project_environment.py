"""The env names a project's flows declare, and whether this operator has them set."""

from __future__ import annotations

import os
from dataclasses import dataclass

from avalanche.project_file import PROJECT_FILE_NAME, load_project_file

from .discovery import ConfiguredRoot, project_folder

__all__ = [
    "DeclaredEnvName",
    "FlowEnvironment",
    "UnknownEnvironmentProjectError",
    "project_environment",
]


class UnknownEnvironmentProjectError(LookupError):
    """The operator scans no project with this name."""


@dataclass(frozen=True)
class DeclaredEnvName:
    """One declared name. Its value is never kept here."""

    name: str
    is_set: bool


@dataclass(frozen=True)
class FlowEnvironment:
    """What ``[env]`` lists for one flow, named as in the project file."""

    flow: str
    names: tuple[DeclaredEnvName, ...]


def project_environment(
    roots: tuple[ConfiguredRoot, ...], name: str
) -> tuple[FlowEnvironment, ...]:
    """Read ``[env]`` of a scanned project as the file is now.

    A step sees the operator's whole environment, so that is where a name is looked up.
    An empty value counts as not set. Raises ``ValueError`` for a file that cannot be read.
    """
    root = next((root for root in roots if root.project == name), None)
    if root is None:
        known = ", ".join(sorted({root.project for root in roots})) or "none"
        raise UnknownEnvironmentProjectError(
            f"No local project is named {name!r}. Local projects: {known}."
        )
    path = project_folder(root) / PROJECT_FILE_NAME
    if not path.is_file():
        return ()
    return tuple(
        FlowEnvironment(
            flow=flow,
            names=tuple(
                DeclaredEnvName(name=declared, is_set=bool(os.environ.get(declared)))
                for declared in names
            ),
        )
        for flow, names in sorted(load_project_file(path).env.items())
    )
