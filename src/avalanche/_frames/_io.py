"""Write a frame as Parquet chunks plus a manifest; read it back by annotation."""

from __future__ import annotations

import hashlib
import inspect
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, get_args, get_origin

from ._models import FrameChunk, FrameManifest, FrameOwner, FrameRef, FrameType
from ._store import FrameStore

if TYPE_CHECKING:
    import dataframely as dy
    import polars as pl
    import pyarrow as pa
    import pyarrow.parquet as pq
else:
    from avalanche._lazy_imports import lazy_module

    pl = lazy_module("polars")
    pa = lazy_module("pyarrow")
    pq = lazy_module("pyarrow.parquet")

# About 128 MiB of in-memory Arrow data per chunk, the block bound Ray Data uses.
DEFAULT_TARGET_BYTES = 128 * 2**20
ROW_GROUP_TARGET_BYTES = 16 * 2**20
# A chunk may grow to 1.5x the target before it is split (Ray splits past 192 MiB).
_SPLIT_FACTOR_NUMERATOR = 3
_SPLIT_FACTOR_DENOMINATOR = 2


class LazyFrameReturnError(TypeError):
    """A step returned (or declared it returns) a ``pl.LazyFrame``.

    A lazy frame is a query plan over data the step can see, not data; the next
    step may run elsewhere. Call ``.collect()`` and return the ``pl.DataFrame``.
    """


class FrameAnnotationError(TypeError):
    """A parameter receiving a frame has an annotation no frame reader serves."""


class Chunks[T]:
    """A stored frame read one chunk at a time.

    Annotate a step parameter ``ava.Chunks[pl.DataFrame]`` (or ``pa.Table``,
    ``pa.RecordBatch``, ``dy.DataFrame[Schema]``) to receive this instead of the
    whole frame. Iterating reads each chunk only when it is reached, so a step
    holds one chunk in memory, not the frame. It can be iterated more than once.
    """

    __slots__ = ("_element", "_manifest", "_ref", "_store")

    def __init__(
        self,
        ref: FrameRef,
        store: FrameStore,
        manifest: FrameManifest,
        element: _Element,
    ) -> None:
        self._ref = ref
        self._store = store
        self._manifest = manifest
        self._element = element

    @property
    def ref(self) -> FrameRef:
        return self._ref

    @property
    def rows(self) -> int:
        return self._manifest.rows

    def __len__(self) -> int:
        return len(self._manifest.chunks)

    def __iter__(self) -> Iterator[T]:
        for chunk in self._manifest.chunks:
            yield _read_chunk(self._ref, self._store, chunk, self._element)

    def __repr__(self) -> str:
        return f"Chunks(rows={self.rows}, chunks={len(self)}, type={self._ref.type!r})"


def is_frame_value(value: object) -> bool:
    """Whether ``value`` is a frame the codec stores by reference (lazy frames included).

    Never imports polars or pyarrow: a value of their types means they are loaded.
    """
    polars = sys.modules.get("polars")
    if polars is not None and isinstance(value, (polars.DataFrame, polars.LazyFrame)):
        return True
    pyarrow = sys.modules.get("pyarrow")
    return pyarrow is not None and isinstance(value, (pyarrow.Table, pyarrow.RecordBatch))


def write_frame(
    value: pl.DataFrame | pa.Table | pa.RecordBatch,
    owner: FrameOwner,
    store: FrameStore,
    *,
    target_bytes: int = DEFAULT_TARGET_BYTES,
) -> FrameRef:
    """Store ``value`` as Parquet chunks of about ``target_bytes`` Arrow data each.

    Chunks are written first, the manifest last, all create-only. A frame under
    the target is one chunk; a single row larger than the target is its own
    chunk. An empty frame is one empty chunk, so its schema is kept. A validated
    dataframely frame is a ``pl.DataFrame`` at run time and is recorded as one;
    a ``dy.DataFrame[Schema]`` parameter validates it again when read.
    """
    if target_bytes < 1:
        raise ValueError("target_bytes must be positive")
    frame_type, table = _as_arrow_table(value)
    chunks: list[FrameChunk] = []
    for piece in _split(table, target_bytes):
        info = store.put_chunk(owner, _parquet_bytes(piece))
        chunks.append(FrameChunk(**info.model_dump(), rows=piece.num_rows))
    manifest = FrameManifest(
        type=frame_type,
        schema_sha256=schema_digest(table.schema),
        rows=table.num_rows,
        bytes=sum(chunk.bytes for chunk in chunks),
        arrow_bytes=table.nbytes,
        chunks=tuple(chunks),
    )
    return store.put_manifest(owner, manifest)


def read_manifest(ref: FrameRef, store: FrameStore) -> FrameManifest:
    """Load ``ref``'s manifest and check it is the one the reference names."""
    with store.open_chunk(ref, ref.manifest) as handle:
        data = handle.read()
    if hashlib.sha256(data).hexdigest() != ref.sha256:
        raise ValueError(f"frame manifest {ref.manifest} does not match its reference digest")
    return FrameManifest.model_validate_json(data)


def read_frame(ref: FrameRef, store: FrameStore, annotation: object) -> object:
    """Read a stored frame in the shape a parameter's annotation asks for.

    - ``pl.DataFrame``, ``pa.Table``, ``pa.RecordBatch``, ``dy.DataFrame[S]``:
      the whole frame (a dataframely annotation validates it against ``S``);
    - ``ava.Chunks[T]`` with ``T`` one of those: an iterator, one chunk at a time;
    - ``pl.LazyFrame``: a lazy scan over every chunk;
    - no annotation (``inspect.Parameter.empty``) or ``object``: the whole frame
      as the type it was written as.
    """
    reader = _reader_for(annotation, ref)
    manifest = read_manifest(ref, store)
    if reader.shape == "chunks":
        return Chunks(ref, store, manifest, reader.element)
    if reader.shape == "lazy":
        return pl.scan_parquet([store.open_chunk(ref, chunk.key) for chunk in manifest.chunks])
    pieces = [_read_chunk(ref, store, chunk, reader.element) for chunk in manifest.chunks]
    return _concat(pieces, reader.element)


def schema_digest(schema: pa.Schema) -> str:
    """Digest of an Arrow schema's fields and types, ignoring schema-level metadata."""
    return hashlib.sha256(schema.remove_metadata().serialize().to_pybytes()).hexdigest()


@dataclass(frozen=True)
class _Element:
    kind: Literal["polars", "table", "batch"]
    # The dataframely schema a ``dy.DataFrame[S]`` annotation validates against.
    validate: type[dy.Schema] | None = None


@dataclass(frozen=True)
class _Reader:
    shape: Literal["whole", "chunks", "lazy"]
    element: _Element


_ELEMENT_BY_TYPE: dict[FrameType, _Element] = {
    "polars.DataFrame": _Element("polars"),
    "dataframely.DataFrame": _Element("polars"),
    "pyarrow.Table": _Element("table"),
    "pyarrow.RecordBatch": _Element("batch"),
}


def _reader_for(annotation: object, ref: FrameRef) -> _Reader:
    if annotation is inspect.Parameter.empty or annotation is object:
        return _Reader("whole", _ELEMENT_BY_TYPE[ref.type])
    if get_origin(annotation) is Chunks:
        (element,) = get_args(annotation)
        return _Reader("chunks", _element_for(element, annotation))
    polars = sys.modules.get("polars")
    if polars is not None and annotation is polars.LazyFrame:
        return _Reader("lazy", _Element("polars"))
    return _Reader("whole", _element_for(annotation, annotation))


def _element_for(element: object, annotation: object) -> _Element:
    polars = sys.modules.get("polars")
    if polars is not None and element is polars.DataFrame:
        return _Element("polars")
    pyarrow = sys.modules.get("pyarrow")
    if pyarrow is not None and element is pyarrow.Table:
        return _Element("table")
    if pyarrow is not None and element is pyarrow.RecordBatch:
        return _Element("batch")
    dataframely = sys.modules.get("dataframely")
    if dataframely is not None and get_origin(element) is dataframely.DataFrame:
        (schema,) = get_args(element)
        return _Element("polars", validate=schema)
    raise FrameAnnotationError(
        f"a frame cannot be read as {annotation!r}: annotate the parameter pl.DataFrame, "
        "pa.Table, pa.RecordBatch, dy.DataFrame[Schema], pl.LazyFrame, or ava.Chunks[T] "
        "of one of the eager types"
    )


def _as_arrow_table(value: object) -> tuple[FrameType, pa.Table]:
    polars = sys.modules.get("polars")
    if polars is not None:
        if isinstance(value, polars.LazyFrame):
            raise LazyFrameReturnError(
                "a step cannot return a pl.LazyFrame: call .collect() and return the "
                "pl.DataFrame"
            )
        if isinstance(value, polars.DataFrame):
            # Plain (non-view) Arrow types, so a slice's size counts only its rows.
            return "polars.DataFrame", value.to_arrow(compat_level=polars.CompatLevel.oldest())
    pyarrow = sys.modules.get("pyarrow")
    if pyarrow is not None:
        if isinstance(value, pyarrow.Table):
            return "pyarrow.Table", value
        if isinstance(value, pyarrow.RecordBatch):
            return "pyarrow.RecordBatch", pyarrow.Table.from_batches([value])
    raise TypeError(
        f"{type(value).__name__} is not a frame: return a pl.DataFrame, pa.Table, "
        "pa.RecordBatch or dataframely frame"
    )


def _split(table: pa.Table, target_bytes: int) -> Iterator[pa.Table]:
    rows = table.num_rows
    if rows == 0:
        yield table
        return
    rows_per_chunk = max(1, target_bytes * rows // max(table.nbytes, 1))
    start = 0
    while start < rows:
        piece = table.slice(start, rows_per_chunk)
        yield from _fit(piece, target_bytes)
        start += piece.num_rows


def _fit(piece: pa.Table, target_bytes: int) -> Iterator[pa.Table]:
    limit = target_bytes * _SPLIT_FACTOR_NUMERATOR // _SPLIT_FACTOR_DENOMINATOR
    if piece.num_rows > 1 and piece.nbytes > limit:
        half = piece.num_rows // 2
        yield from _fit(piece.slice(0, half), target_bytes)
        yield from _fit(piece.slice(half), target_bytes)
        return
    yield piece


def _parquet_bytes(piece: pa.Table) -> bytes:
    # Row groups of about 16 MiB of Arrow data: a reader decodes one row group at a
    # time, so it holds one compressed row group beside the chunk, not the whole file.
    row_group_rows = max(1, ROW_GROUP_TARGET_BYTES * piece.num_rows // max(piece.nbytes, 1))
    sink = pa.BufferOutputStream()
    pq.write_table(piece, sink, compression="zstd", row_group_size=row_group_rows)
    return sink.getvalue().to_pybytes()


def _read_chunk(
    ref: FrameRef, store: FrameStore, chunk: FrameChunk, element: _Element
) -> object:
    # Decode batch by batch: peak memory stays near the decoded chunk itself
    # (pl.read_parquet and pq.read_table hold the file and the result at once).
    with store.open_chunk(ref, chunk.key) as handle:
        parquet = pq.ParquetFile(handle)
        schema = parquet.schema_arrow
        if element.kind == "polars":
            frame = _polars_frame(parquet)
            if element.validate is not None:
                return element.validate.validate(frame)
            return frame
        batches = list(parquet.iter_batches(batch_size=_row_group_batch_rows(parquet)))
    table = pa.Table.from_batches(batches, schema=schema)
    if element.kind == "table":
        return table
    return _record_batch(table)


def _row_group_batch_rows(parquet: pq.ParquetFile) -> int:
    """One batch per row group (about 16 MiB): fewer, larger batches decode leaner."""
    metadata = parquet.metadata
    if metadata.num_row_groups == 0:
        return 1
    return max(1, max(metadata.row_group(i).num_rows for i in range(metadata.num_row_groups)))


def _polars_frame(parquet: pq.ParquetFile) -> pl.DataFrame:
    frames: list[pl.DataFrame] = []
    for batch in parquet.iter_batches(batch_size=_row_group_batch_rows(parquet)):
        frame = pl.from_arrow(batch, rechunk=False)
        if not isinstance(frame, pl.DataFrame):
            raise TypeError("a stored frame chunk must decode to a polars DataFrame")
        frames.append(frame)
    if not frames:
        empty = pl.from_arrow(parquet.schema_arrow.empty_table())
        if not isinstance(empty, pl.DataFrame):
            raise TypeError("a stored frame chunk must decode to a polars DataFrame")
        return empty
    return pl.concat(frames, rechunk=False)


def _concat(pieces: list[object], element: _Element) -> object:
    if element.kind == "polars":
        frames = [piece for piece in pieces if isinstance(piece, pl.DataFrame)]
        return frames[0] if len(frames) == 1 else pl.concat(frames, rechunk=False)
    tables = [
        piece if isinstance(piece, pa.Table) else pa.Table.from_batches([piece])
        for piece in pieces
        if isinstance(piece, (pa.Table, pa.RecordBatch))
    ]
    table = tables[0] if len(tables) == 1 else pa.concat_tables(tables)
    if element.kind == "table":
        return table
    return _record_batch(table)


def _record_batch(table: pa.Table) -> pa.RecordBatch:
    return pa.record_batch(
        [column.combine_chunks() for column in table.columns], schema=table.schema
    )
