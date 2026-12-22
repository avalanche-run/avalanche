"""The folder ava dev starts in when nothing names flows: its projects, as they come and go.

The folder may be anything, a home folder too. So it is looked through breadth first, to a
small depth and a limited number of folders, and only those folders are watched, each on its
own, with the source folders of the projects found. Excluded and unreadable folders are
neither entered nor watched.
"""

from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
from pathlib import Path

from watchfiles import watch
from watchfiles._rust_notify import WatchfilesRustInternalError

from avalanche.project_file import PROJECT_FILE_NAME, load_project_file

from .project_roots import LaunchFolderListing, list_launch_folder
from .source import iter_source_folders, iter_source_paths

# How the watch library words a full inotify watch table, or too many inotify instances.
_LIMIT_SIGNS = ("limit", "os error 28", "os error 24", "MaxFilesWatch")

logger = logging.getLogger(__name__)


def watch_launch_folder(
    folder: Path,
    source_roots: Callable[[], tuple[Path, ...]],
    *,
    stop_event: threading.Event,
    keep: Callable[[str], bool],
) -> Iterator[tuple[str, ...]]:
    """Yield changed paths, and an empty tuple whenever nothing changed for a moment.

    ``source_roots`` are the source folders of the projects served now. Folders that appear
    are watched from then on, and what changed in them before that is yielded too. When the
    system refuses that many watches, only the served projects stay watched, or nothing;
    either way one warning says so and the caller goes on serving.
    """
    # macOS and Windows watch a whole tree at no cost per folder.
    recursive = sys.platform != "linux"
    projects_only = False
    problem = f"Too many folders to watch in {folder}"
    told = ""
    before: dict[Path, tuple[int, int]] | None = None
    while not stop_event.is_set():
        listing = list_launch_folder(folder)
        if before is None:
            before = _source_state(listing, source_roots())
        served = _served_folders(folder, listing, source_roots())
        watched = {folder} if recursive else served
        if not recursive and not projects_only:
            watched = watched | set(listing.folders)
        try:
            with closing(
                watch(
                    *sorted(watched),
                    stop_event=stop_event,
                    watch_filter=lambda _, path: keep(path),
                    rust_timeout=50,
                    yield_on_timeout=True,
                    recursive=recursive,
                    # True would hide every error, the watch limit too.
                    ignore_permission_denied=False,
                )
            ) as batches:
                for batch in batches:
                    # Told once the watch stands, so one line names what it does not cover.
                    if projects_only:
                        consequence = "new projects may not be picked up until you restart"
                    elif not listing.complete:
                        consequence = "some projects may not be found"
                    else:
                        consequence = told
                    if consequence != told:
                        told = consequence
                        _warn(problem, consequence)
                    changed = {path for _, path in batch}
                    moved = not recursive and _moves_folders(changed, watched)
                    if before is not None:
                        # The watch just began: add what changed since the last look.
                        listing = list_launch_folder(folder)
                        changed |= _differences(before, _source_state(listing, source_roots()))
                        before = None
                        moved = moved or not (
                            recursive or projects_only or watched.issuperset(listing.folders)
                        )
                    if moved:
                        # Read before the caller reloads, so nothing falls between watches.
                        before = _source_state(listing, source_roots())
                    yield tuple(sorted(changed))
                    if moved:
                        break
                else:
                    return
        except FileNotFoundError:
            # A folder went between the look and the watch.
            stop_event.wait(0.1)
        except (OSError, WatchfilesRustInternalError) as exc:
            logger.info("Could not watch %d folders: %s", len(watched), exc)
            if not any(sign in str(exc) for sign in _LIMIT_SIGNS):
                problem = f"Could not watch {folder} ({exc})"
            if projects_only or recursive:
                _warn(problem, "changes are not picked up until you restart")
                return
            projects_only = True


def _warn(problem: str, consequence: str) -> None:
    logger.warning("%s: %s. Start ava dev in your project folder.", problem, consequence)


def _served_folders(
    folder: Path, listing: LaunchFolderListing, source_roots: tuple[Path, ...]
) -> set[Path]:
    """The launch folder, each project's folder, and the folders its flows lie in."""
    folders = {folder, *listing.projects, *iter_source_folders(source_roots)}
    for project in listing.projects:
        try:
            flow_paths = load_project_file(project / PROJECT_FILE_NAME).flow_paths
        except ValueError:
            continue
        for path in flow_paths:
            # A flow path still to be made: watch where it will appear.
            while not path.is_dir() and path != project:
                path = path.parent
            folders.add(path)
    return folders


def _moves_folders(changed: Iterable[str], watched: set[Path]) -> bool:
    return any(
        path.name == PROJECT_FILE_NAME or path in watched or path.is_dir()
        for path in map(Path, changed)
    )


def _source_state(
    listing: LaunchFolderListing, source_roots: tuple[Path, ...]
) -> dict[Path, tuple[int, int]]:
    """What a missed change would alter: the project files and the flow source."""
    state = {}
    for path in (
        *(project / PROJECT_FILE_NAME for project in listing.projects),
        *iter_source_paths(source_roots),
    ):
        try:
            stat = path.stat()
        except OSError:
            continue
        state[path] = (stat.st_mtime_ns, stat.st_size)
    return state


def _differences(
    before: dict[Path, tuple[int, int]], now: dict[Path, tuple[int, int]]
) -> set[str]:
    return {
        str(path) for path in before.keys() | now.keys() if before.get(path) != now.get(path)
    }
