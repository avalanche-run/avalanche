"""Storage usage: what counts, by kind, computed from records only.

Every host sums usage from its own records (frame manifests, table commits),
never by listing storage, so the cost grows with records, not stored objects.
The rules, shared by every host:

* A frame counts its manifest plus each of its chunks once per owner: two
  frames of one owner that share a chunk share its key, so the chunk counts
  once. Chunks no manifest lists (a write that never finished) do not count.
* A table counts the data files its commits add (until cleanup deletes them),
  every Delta Lake log entry from version 0, each checkpoint the log names
  (one per :data:`~avalanche._tables.CHECKPOINT_INTERVAL` versions) plus
  ``_last_checkpoint``, and its ``table.json``. Data files no commit lists
  (an upload never committed) do not count. Metadata of the optional Iceberg
  extra is not counted.
* ``other`` is a host's bookkeeping: on the local operator, table name records
  and the table catalog and frame index databases.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Literal

from pydantic import BaseModel, ConfigDict, NonNegativeInt, computed_field

from avalanche._frames import FrameManifest

type UsageKind = Literal["frames", "tables", "other"]


class StoredObject(BaseModel):
    """One stored object a record names, by key relative to its owner, and its size."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    key: str
    bytes: NonNegativeInt


def frame_objects(manifest_key: str, manifest: FrameManifest) -> Iterator[StoredObject]:
    """The objects a stored frame occupies: its manifest, then each distinct chunk.

    ``manifest_key`` is the manifest's key relative to the owner's prefix;
    the manifest's stored size is the length of its canonical bytes.
    """
    yield StoredObject(key=manifest_key, bytes=len(manifest.canonical_bytes()))
    seen: set[str] = set()
    for chunk in manifest.chunks:
        if chunk.key not in seen:
            seen.add(chunk.key)
            yield StoredObject(key=chunk.key, bytes=chunk.bytes)


class TableUsage(BaseModel):
    """Bytes one table occupies, from its commit records."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str
    table_id: str
    versions: NonNegativeInt
    files: NonNegativeInt
    data_bytes: NonNegativeInt
    """Data files the table's commits add."""
    log_bytes: NonNegativeInt
    """Delta Lake log entries (version 0 included), checkpoints and ``_last_checkpoint``."""
    definition_bytes: NonNegativeInt
    """The table's ``table.json``."""
    name_record_bytes: NonNegativeInt
    """The record mapping the table's name to its id; counted as ``other``."""

    @computed_field
    @property
    def bytes(self) -> int:
        return self.data_bytes + self.log_bytes + self.definition_bytes


class StorageUsage(BaseModel):
    """A host's storage usage: the total, by kind, and by table."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    frames: NonNegativeInt
    """Frame chunks and manifests."""
    frame_count: NonNegativeInt
    tables: tuple[TableUsage, ...]
    database_bytes: NonNegativeInt
    """The host's bookkeeping databases (locally: table catalog and frame index)."""

    @computed_field
    @property
    def table_bytes(self) -> int:
        return sum(table.bytes for table in self.tables)

    @computed_field
    @property
    def other(self) -> int:
        """Bookkeeping: the databases plus every table's name record."""
        return self.database_bytes + sum(table.name_record_bytes for table in self.tables)

    @computed_field
    @property
    def total(self) -> int:
        return self.frames + self.table_bytes + self.other

    def by_kind(self) -> dict[UsageKind, int]:
        return {"frames": self.frames, "tables": self.table_bytes, "other": self.other}
