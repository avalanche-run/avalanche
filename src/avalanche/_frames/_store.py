"""Where frame chunks and manifests live: the store protocol and the local store."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import BinaryIO, Protocol
from uuid import uuid4

from ._models import ChunkInfo, FrameManifest, FrameOwner, FrameRef, chunk_key, manifest_key

LAKE_FOLDER_NAME = "lake"


class FrameStore(Protocol):
    """Create-only storage for frame chunks and manifests.

    Keys are relative to the owner's prefix (``FrameOwner.prefix``). Writes are
    create-only and content-addressed, so writing the same bytes twice (a retried
    attempt) lands on the same key and is not an error.
    """

    def put_chunk(self, owner: FrameOwner, data: bytes) -> ChunkInfo:
        """Store one Parquet chunk; return its key, digest and size."""
        ...

    def put_manifest(self, owner: FrameOwner, manifest: FrameManifest) -> FrameRef:
        """Store a manifest after all its chunks; return the frame's reference."""
        ...

    def open_chunk(self, ref: FrameRef, key: str) -> BinaryIO:
        """Open a stored object of ``ref``'s owner for reading: a chunk or its manifest."""
        ...


class LocalFrameStore:
    """Frames under ``lake/`` beside the operator's ``state.db``.

    ``lake/runs/{run}/frames/sha256/{aa}/{rest}.frame.parquet`` for chunks and ``.frame.json``
    for manifests; entry-owned frames go under ``runs/{run}/entries/{n}/``.
    Each object is written to a temporary file, flushed to disk, then linked
    into place, so a reader never sees a partial object.
    """

    def __init__(self, lake_root: Path) -> None:
        self.lake_root = lake_root

    @classmethod
    def beside_state_db(cls, state_db: Path) -> LocalFrameStore:
        return cls(state_db.parent / LAKE_FOLDER_NAME)

    def path(self, owner: FrameOwner, key: str) -> Path:
        return self.lake_root / owner.prefix() / key

    def put_chunk(self, owner: FrameOwner, data: bytes) -> ChunkInfo:
        digest = hashlib.sha256(data).hexdigest()
        key = chunk_key(digest)
        self._create(self.path(owner, key), data)
        return ChunkInfo(key=key, sha256=digest, bytes=len(data))

    def put_manifest(self, owner: FrameOwner, manifest: FrameManifest) -> FrameRef:
        data = manifest.canonical_bytes()
        digest = hashlib.sha256(data).hexdigest()
        self._create(self.path(owner, manifest_key(digest)), data)
        return FrameRef.for_manifest(owner, manifest, via="store")

    def open_chunk(self, ref: FrameRef, key: str) -> BinaryIO:
        return self.path(ref.owner, key).open("rb")

    def _create(self, target: Path, data: bytes) -> None:
        if target.exists():
            # Content-addressed: the same key always holds the same bytes.
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.parent / f".{target.name}.{uuid4().hex}.tmp"
        try:
            with temporary.open("xb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temporary, target)
            except FileExistsError:
                pass
        finally:
            temporary.unlink(missing_ok=True)
