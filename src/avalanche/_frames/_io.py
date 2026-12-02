"""Write a frame as Parquet chunks plus a manifest; read it back by annotation."""

from __future__ import annotations

import hashlib
import inspect
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Literal, get_args, get_origin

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
    A named table read this way yields one data file per chunk.
    """

    __slots__ = ("_element", "_parts", "_ref", "_rows", "_schema", "_type")

    def __init__(
        self,
        ref: FrameRef,
        store: FrameStore,
        manifest: FrameManifest,
        element: _Element,
    ) -> None:
        self._ref: FrameRef | None = ref
        self._rows = manifest.rows
        self._type: FrameType = ref.type
        self._element = element
        self._schema: pa.Schema | None = None
        self._parts: tuple[Callable[[], BinaryIO], ...] = tuple(
            partial(store.open_chunk, ref, chunk.key) for chunk in manifest.chunks
        )

    @classmethod
    def _of_files(
        cls, paths: Sequence[Path], rows: int, element: _Element, schema: pa.Schema
    ) -> Chunks[T]:
        """Chunks over plain Parquet files (a table version's data files), in order."""
        chunks = cls.__new__(cls)
        chunks._ref = None
        chunks._rows = rows
        chunks._type = "polars.DataFrame"
        chunks._element = element
        chunks._schema = schema
        chunks._parts = tuple(partial(path.open, "rb") for path in paths)
        return chunks

    @property
    def ref(self) -> FrameRef:
        if self._ref is None:
            raise TypeError("chunks of a table version have no frame reference")
        return self._ref

    @property
    def rows(self) -> int:
        return self._rows

    def __len__(self) -> int:
        return len(self._parts)

    def __iter__(self) -> Iterator[T]:
        for open_part in self._parts:
            with open_part() as handle:
                piece = _read_parquet(handle, self._element, self._schema)
            yield piece

    def __repr__(self) -> str:
        return f"Chunks(rows={self.rows}, chunks={len(self)}, type={self._type!r})"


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


def split_table(
    table: pa.Table, target_bytes: int = DEFAULT_TARGET_BYTES
) -> Iterator[pa.Table]:
    """Split an Arrow table into pieces of about ``target_bytes`` Arrow data each.

    The pieces frames are chunked into; an empty table is one empty piece, so its
    schema is kept. Named-table data files are split the same way.
    """
    if target_bytes < 1:
        raise ValueError("target_bytes must be positive")
    return _split(table, target_bytes)


def parquet_bytes(piece: pa.Table) -> bytes:
    """One piece as the Parquet file frames and tables store (zstd, ~16 MiB row groups)."""
    return _parquet_bytes(piece)


def read_parquet_files(
    paths: Sequence[Path], rows: int, schema: pa.Schema, annotation: object
) -> object:
    """Read plain Parquet files (a table version) in the shape ``annotation`` asks.

    The same shapes as ``read_frame``: whole, ``ava.Chunks[T]`` (one file per
    chunk) or ``pl.LazyFrame``. No annotation or ``object`` reads a whole
    ``pl.DataFrame``. Rows come back in ``schema``'s types (files may store wider
    ones, e.g. int16 for uint8); no files reads as an empty frame of ``schema``.
    """
    if annotation is inspect.Parameter.empty or annotation is object:
        reader = _Reader("whole", _Element("polars"))
    else:
        reader = _reader_for(annotation, None)
    if reader.shape == "chunks":
        return Chunks._of_files(paths, rows, reader.element, schema)
    if reader.shape == "lazy":
        declared = _polars_from_arrow(schema.empty_table())
        if not paths:
            return declared.lazy()
        scan = pl.scan_parquet([str(path) for path in paths])
        if scan.collect_schema() != declared.schema:
            scan = scan.cast(dict(declared.schema))
        return scan
    pieces: list[object] = []
    for path in paths:
        with path.open("rb") as handle:
            pieces.append(_read_parquet(handle, reader.element, schema))
    if not pieces:
        empty = schema.empty_table()
        pieces.append(_polars_from_arrow(empty) if reader.element.kind == "polars" else empty)
        if reader.element.validate is not None:
            pieces[0] = reader.element.validate.validate(pieces[0])
    return _concat(pieces, reader.element)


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


def _reader_for(annotation: object, ref: FrameRef | None) -> _Reader:
    if ref is not None and (annotation is inspect.Parameter.empty or annotation is object):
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
    # Row groups of about 16 MiB of Arrow data: a reader decodes one column of one
    # row group at a time, so it holds a few MiB beside the chunk, not the whole file.
    row_group_rows = max(1, ROW_GROUP_TARGET_BYTES * piece.num_rows // max(piece.nbytes, 1))
    sink = pa.BufferOutputStream()
    pq.write_table(piece, sink, compression="zstd", row_group_size=row_group_rows)
    return sink.getvalue().to_pybytes()


def _read_chunk(
    ref: FrameRef, store: FrameStore, chunk: FrameChunk, element: _Element
) -> object:
    with store.open_chunk(ref, chunk.key) as handle:
        return _read_parquet(handle, element)


def _read_parquet(
    handle: BinaryIO, element: _Element, schema: pa.Schema | None = None
) -> object:
    table = _decode_table(pq.ParquetFile(handle))
    if schema is not None and not table.schema.equals(schema):
        table = table.cast(schema)
    if element.kind == "polars":
        frame = pl.from_arrow(table, rechunk=False)
        if not isinstance(frame, pl.DataFrame):
            raise TypeError("a stored frame chunk must decode to a polars DataFrame")
        if element.validate is not None:
            return element.validate.validate(frame)
        return frame
    if element.kind == "table":
        return table
    return _record_batch(table)


def _decode_table(parquet: pq.ParquetFile) -> pa.Table:
    """Decode one column of one row group at a time, on the calling thread.

    The decoded columns are the chunk itself; besides them the reader holds one
    column's compressed pages (a few MiB), not a whole row group or the file, so a
    chunk read peaks near the chunk's own size. Arrays are kept as decoded (no
    concatenation copy): the result's columns have one piece per row group.
    """
    schema = parquet.schema_arrow
    metadata = parquet.metadata
    leaves = _leaf_columns(schema)
    pieces: list[list[pa.Array]] = [[] for _ in leaves]
    reader = parquet.reader
    for group in range(metadata.num_row_groups):
        for field, columns in enumerate(leaves):
            part = reader.read_row_group(group, column_indices=columns, use_threads=False)
            pieces[field].extend(part.column(0).chunks)
    arrays = [
        pa.chunked_array(chunks, type=schema.field(index).type)
        for index, chunks in enumerate(pieces)
    ]
    return pa.Table.from_arrays(arrays, schema=schema)


def _leaf_columns(schema: pa.Schema) -> list[list[int]]:
    """The Parquet leaf column indices of each top-level field, in schema order."""
    leaves: list[list[int]] = []
    start = 0
    for field in schema:
        count = _leaf_count(field.type)
        leaves.append(list(range(start, start + count)))
        start += count
    return leaves


def _leaf_count(data_type: pa.DataType) -> int:
    if data_type.num_fields == 0:
        return 1
    return sum(_leaf_count(data_type.field(i).type) for i in range(data_type.num_fields))


def _polars_from_arrow(table: pa.Table) -> pl.DataFrame:
    frame = pl.from_arrow(table)
    if not isinstance(frame, pl.DataFrame):
        raise TypeError("a stored frame chunk must decode to a polars DataFrame")
    return frame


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
