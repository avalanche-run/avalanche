"""Frame references, manifests and owners: the JSON every host reads and writes."""

from __future__ import annotations

import hashlib
import json
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, model_validator

FRAME_FORMAT_VERSION = 1
FRAME_TYPES = (
    "polars.DataFrame",
    "pyarrow.Table",
    "pyarrow.RecordBatch",
    "dataframely.DataFrame",
)
type FrameType = Literal[
    "polars.DataFrame", "pyarrow.Table", "pyarrow.RecordBatch", "dataframely.DataFrame"
]
# How the bytes reach the next step: ``store`` (the frame store: the local lake, or
# object storage on Delta) or, on Delta, ``spill`` (the broker's spill store, for a
# frame of at most 8 MiB, archived to object storage when the step's output is).
type FrameVia = Literal["store", "spill"]

_SHA256 = r"[0-9a-f]{64}"
_RUN_ID = r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}"
# The ``.frame.`` suffixes let a storage lifecycle rule (matched by suffix) expire
# frames 30 days after they are written, on every host.
CHUNK_KEY_PATTERN = r"frames/sha256/[0-9a-f]{2}/[0-9a-f]{62}\.frame\.parquet"
MANIFEST_KEY_PATTERN = r"frames/sha256/[0-9a-f]{2}/[0-9a-f]{62}\.frame\.json"


def chunk_key(sha256: str) -> str:
    """Key of a chunk, relative to its owner's prefix."""
    return f"frames/sha256/{sha256[:2]}/{sha256[2:]}.frame.parquet"


def manifest_key(sha256: str) -> str:
    """Key of a manifest, relative to its owner's prefix."""
    return f"frames/sha256/{sha256[:2]}/{sha256[2:]}.frame.json"


class FrameOwner(BaseModel):
    """Who owns a frame: a run, or one state entry of a machine run.

    Workflow steps and agent steps write run-owned frames (``entry`` is null).
    Every hook of a machine state entry (entry, reactions, exit) writes frames
    owned by that entry, so they live as long as the entry that reads them.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    run: str = Field(pattern=_RUN_ID)
    entry: int | None = Field(default=None, ge=1)

    def prefix(self) -> str:
        """Relative prefix every key of this owner lives under, ending in ``/``."""
        if self.entry is None:
            return f"runs/{self.run}/"
        return f"runs/{self.run}/entries/{self.entry}/"


class ChunkInfo(BaseModel):
    """One stored chunk, as the store reports it."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    key: str = Field(pattern=CHUNK_KEY_PATTERN)
    sha256: str = Field(pattern=_SHA256)
    bytes: NonNegativeInt

    @model_validator(mode="after")
    def key_names_digest(self) -> Self:
        if self.key != chunk_key(self.sha256):
            raise ValueError("chunk key must name the chunk's sha256")
        return self


class FrameChunk(ChunkInfo):
    """One manifest entry: a stored chunk and its row count."""

    rows: NonNegativeInt


class FrameManifest(BaseModel):
    """Create-only list of a frame's chunks, written after every chunk."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    version: Literal[1] = FRAME_FORMAT_VERSION
    type: FrameType
    schema_sha256: str = Field(pattern=_SHA256)
    rows: NonNegativeInt
    bytes: NonNegativeInt
    arrow_bytes: NonNegativeInt
    chunks: tuple[FrameChunk, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def totals_match_chunks(self) -> Self:
        if self.rows != sum(chunk.rows for chunk in self.chunks):
            raise ValueError("manifest rows must equal the sum of its chunks' rows")
        if self.bytes != sum(chunk.bytes for chunk in self.chunks):
            raise ValueError("manifest bytes must equal the sum of its chunks' bytes")
        return self

    def canonical_bytes(self) -> bytes:
        """The exact bytes stored for this manifest; their sha256 names it."""
        return json.dumps(
            self.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")

    def digest(self) -> str:
        return hashlib.sha256(self.canonical_bytes()).hexdigest()


class FrameRef(BaseModel):
    """A frame by reference: the ``frame`` value kind of the result codec.

    ``manifest`` is relative to the owner's prefix; ``sha256`` is the digest of
    the manifest's stored bytes. ``bytes`` is the stored Parquet size and
    ``arrow_bytes`` the in-memory Arrow size of the whole frame.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["frame"] = "frame"
    version: Literal[1] = FRAME_FORMAT_VERSION
    owner: FrameOwner
    manifest: str = Field(pattern=MANIFEST_KEY_PATTERN)
    sha256: str = Field(pattern=_SHA256)
    rows: NonNegativeInt
    chunks: int = Field(ge=1)
    bytes: NonNegativeInt
    arrow_bytes: NonNegativeInt
    schema_sha256: str = Field(pattern=_SHA256)
    type: FrameType
    via: FrameVia

    @model_validator(mode="after")
    def manifest_names_digest(self) -> Self:
        if self.manifest != manifest_key(self.sha256):
            raise ValueError("frame manifest key must name the manifest's sha256")
        return self

    @classmethod
    def for_manifest(cls, owner: FrameOwner, manifest: FrameManifest, *, via: FrameVia) -> Self:
        """The reference to ``manifest`` once stored under ``owner``."""
        digest = manifest.digest()
        return cls(
            owner=owner,
            manifest=manifest_key(digest),
            sha256=digest,
            rows=manifest.rows,
            chunks=len(manifest.chunks),
            bytes=manifest.bytes,
            arrow_bytes=manifest.arrow_bytes,
            schema_sha256=manifest.schema_sha256,
            type=manifest.type,
            via=via,
        )
