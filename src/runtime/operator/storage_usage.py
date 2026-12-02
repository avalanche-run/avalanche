"""Storage the local operator's lake uses, summed from its records.

Frames come from the frame index, tables from the table catalog; nothing lists
the lake's folders (see ``avalanche._usage`` for what counts). Both records are
their own SQLite files, so this works with or without a running operator.
"""

from __future__ import annotations

from pathlib import Path

from avalanche._tables import LocalTableCatalog
from avalanche._usage import StorageUsage

from .frame_lake import FrameIndex

_DATABASE_SUFFIXES = ("", "-wal", "-shm")


def local_storage_usage(lake_root: Path) -> StorageUsage:
    """Usage of the lake at ``lake_root`` (``lake/`` beside ``state.db``)."""
    index = FrameIndex(lake_root)
    index.ensure_built()
    frame_count, frame_bytes = index.totals()
    catalog = LocalTableCatalog(lake_root)
    tables = catalog.usage()
    # Read after both databases' connections closed: a last close folds and
    # removes the write-ahead log, so the sizes are those left on disk.
    databases = sum(
        _size(Path(f"{database}{suffix}"))
        for database in (catalog.path, index.path)
        for suffix in _DATABASE_SUFFIXES
    )
    return StorageUsage(
        frames=frame_bytes, frame_count=frame_count, tables=tables, database_bytes=databases
    )


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0
