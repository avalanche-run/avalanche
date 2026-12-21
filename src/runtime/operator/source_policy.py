"""Shared directory filtering for workflow discovery and source watching."""

from __future__ import annotations

from pathlib import Path

from avalanche.project_file import is_excluded_directory

__all__ = ["is_excluded_directory", "is_path_in_excluded_directory"]


def is_path_in_excluded_directory(relative_path: Path) -> bool:
    """Return whether a relative file path lies under an excluded directory."""
    return any(is_excluded_directory(part) for part in relative_path.parts[:-1])
