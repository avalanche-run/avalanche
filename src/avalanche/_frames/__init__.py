"""Data frames returned by steps, stored in chunks and passed by reference.

Internal until the frames local proof passes; the public names (``ava.Chunks``,
frame returns and parameters) are exported from ``avalanche`` only then.

A step that returns a ``pl.DataFrame``, ``pa.Table``, ``pa.RecordBatch`` or
dataframely frame has it written as Parquet chunks of about 128 MiB of Arrow
data plus a create-only manifest. The step's result holds only a ``FrameRef``
(the codec's ``frame`` value kind); the next step reads it whole, chunk by
chunk (``Chunks[T]``) or as a lazy scan (``pl.LazyFrame``), as its parameter's
annotation asks.

Keys are relative to the owner's prefix: ``runs/{run}/`` for a run-owned frame,
``runs/{run}/entries/{n}/`` for one owned by a machine state entry. Locally the
store lives in ``lake/`` beside ``state.db``.
"""

from ._bind import (
    annotation_has_frames,
    frame_fallback,
    frame_ref_of,
    frame_type_adapter,
    is_frame_annotation,
    restore_frames,
    restore_step_value,
    with_frame_arguments,
)
from ._io import (
    DEFAULT_TARGET_BYTES,
    Chunks,
    FrameAnnotationError,
    LazyFrameReturnError,
    is_frame_value,
    parquet_bytes,
    read_frame,
    read_manifest,
    read_parquet_files,
    schema_digest,
    split_table,
    write_frame,
)
from ._models import (
    CHUNK_KEY_PATTERN,
    FRAME_FORMAT_VERSION,
    FRAME_TYPES,
    MANIFEST_KEY_PATTERN,
    ChunkInfo,
    FrameChunk,
    FrameManifest,
    FrameOwner,
    FrameRef,
    FrameType,
    FrameVia,
    chunk_key,
    manifest_key,
)
from ._preview import (
    MAX_PREVIEW_ROWS,
    MAX_PREVIEW_ROWS_BYTES,
    FrameColumn,
    FramePreview,
    preview_frame,
)
from ._scope import (
    FrameScope,
    FrameScopeError,
    current_frame_scope,
    frame_scope,
    require_frame_scope,
)
from ._store import LAKE_FOLDER_NAME, FrameStore, LocalFrameStore

__all__ = [
    "annotation_has_frames",
    "frame_fallback",
    "frame_ref_of",
    "frame_type_adapter",
    "is_frame_annotation",
    "restore_frames",
    "restore_step_value",
    "with_frame_arguments",
    "CHUNK_KEY_PATTERN",
    "MAX_PREVIEW_ROWS",
    "MAX_PREVIEW_ROWS_BYTES",
    "FrameColumn",
    "FramePreview",
    "preview_frame",
    "DEFAULT_TARGET_BYTES",
    "FRAME_FORMAT_VERSION",
    "FRAME_TYPES",
    "LAKE_FOLDER_NAME",
    "MANIFEST_KEY_PATTERN",
    "ChunkInfo",
    "Chunks",
    "FrameAnnotationError",
    "FrameChunk",
    "FrameManifest",
    "FrameOwner",
    "FrameRef",
    "FrameScope",
    "FrameScopeError",
    "FrameStore",
    "FrameType",
    "FrameVia",
    "LazyFrameReturnError",
    "LocalFrameStore",
    "chunk_key",
    "current_frame_scope",
    "frame_scope",
    "is_frame_value",
    "manifest_key",
    "parquet_bytes",
    "read_frame",
    "read_manifest",
    "read_parquet_files",
    "require_frame_scope",
    "schema_digest",
    "split_table",
    "write_frame",
]
