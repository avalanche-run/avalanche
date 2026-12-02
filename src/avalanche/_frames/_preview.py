"""A bounded preview of a stored frame: its schema and first rows, for display.

Every host shows the same preview: the local operator reads it in process, and
Delta's table-reader serves it. The preview reads the manifest and the first
row group of the first chunk only, so its memory is bounded by one row group of
one chunk (about 16 MiB of Arrow data) whatever the frame's size. Rows, columns,
cell text and the encoded rows are capped; anything cut sets ``truncated``.
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt

from ._io import read_manifest
from ._models import FrameRef, FrameType
from ._store import FrameStore

if TYPE_CHECKING:
    import polars as pl
    import pyarrow as pa
    import pyarrow.parquet as pq
else:
    from avalanche._lazy_imports import lazy_module

    pl = lazy_module("polars")
    pa = lazy_module("pyarrow")
    pq = lazy_module("pyarrow.parquet")

MAX_PREVIEW_ROWS = 50
MAX_PREVIEW_COLUMNS = 100
MAX_PREVIEW_CELL_CHARS = 256
MAX_PREVIEW_NAME_CHARS = 256
# The encoded rows (``FramePreview.rows_json``) never exceed this many bytes.
MAX_PREVIEW_ROWS_BYTES = 256 * 1024

_ELLIPSIS = "…"
_MAX_EXACT_INT = 2**53 - 1

type PreviewCell = str | int | float | bool | None


class FrameColumn(BaseModel):
    """One previewed column: its name and its type, as the frame's library names it."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str = Field(max_length=MAX_PREVIEW_NAME_CHARS + 1)
    type: str = Field(max_length=MAX_PREVIEW_NAME_CHARS + 1)


class FramePreview(BaseModel):
    """The schema and first rows of a stored frame, never the frame itself.

    ``rows`` holds at most ``MAX_PREVIEW_ROWS`` rows of display cells in
    ``columns`` order: text, numbers, booleans and nulls. Integers beyond
    JavaScript's exact range, dates, decimals, binary and nested values are shown
    as text. ``truncated`` is set when columns, rows (by the byte cap) or a
    cell's text were cut; fewer rows than asked with ``truncated`` unset means
    the frame (or its first chunk, for very wide rows) has no more.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    type: FrameType
    columns: tuple[FrameColumn, ...]
    rows: tuple[tuple[PreviewCell, ...], ...] = Field(max_length=MAX_PREVIEW_ROWS)
    total_rows: NonNegativeInt
    total_columns: NonNegativeInt
    chunks: int = Field(ge=1)
    truncated: bool

    def rows_json(self) -> str:
        """The rows as compact JSON: at most ``MAX_PREVIEW_ROWS_BYTES`` bytes."""
        return _rows_json(self.rows)


def preview_frame(
    ref: FrameRef, store: FrameStore, *, max_rows: int = MAX_PREVIEW_ROWS
) -> FramePreview:
    """Read the schema and first ``max_rows`` rows of ``ref`` from its first chunk.

    Reads the manifest (checked against the reference digest) and, from the first
    chunk, the Parquet footer plus the first row group of the first
    ``MAX_PREVIEW_COLUMNS`` columns. Never opens another chunk.
    """
    if not 1 <= max_rows <= MAX_PREVIEW_ROWS:
        raise ValueError(f"max_rows must be between 1 and {MAX_PREVIEW_ROWS}")
    manifest = read_manifest(ref, store)
    with store.open_chunk(ref, manifest.chunks[0].key) as handle:
        parquet = pq.ParquetFile(handle)
        schema = parquet.schema_arrow
        indices = list(range(min(len(schema), MAX_PREVIEW_COLUMNS)))
        batch = next(
            parquet.iter_batches(
                batch_size=max_rows, columns=[schema.names[i] for i in indices]
            ),
            None,
        )
    truncated = len(schema) > len(indices)
    types = _type_names(ref.type, schema)
    columns = tuple(
        FrameColumn(name=_cut_name(schema.names[i]), type=_cut_name(types[i])) for i in indices
    )
    rows: list[tuple[PreviewCell, ...]] = []
    if batch is not None:
        cells_by_column = [column.to_pylist() for column in batch.columns]
        budget = MAX_PREVIEW_ROWS_BYTES - 2  # the enclosing brackets
        for index in range(min(batch.num_rows, max_rows)):
            row, cut = _row(cells_by_column, index)
            cost = len(_rows_json((row,)).encode("utf-8")) - 2 + (1 if rows else 0)
            if cost > budget:
                truncated = True
                break
            budget -= cost
            truncated |= cut
            rows.append(row)
    return FramePreview(
        type=ref.type,
        columns=columns,
        rows=tuple(rows),
        total_rows=manifest.rows,
        total_columns=len(schema),
        chunks=len(manifest.chunks),
        truncated=truncated,
    )


def _type_names(frame_type: FrameType, schema: pa.Schema) -> list[str]:
    if frame_type in ("polars.DataFrame", "dataframely.DataFrame"):
        # Polars users read Polars dtypes (String, Int64), not Arrow's (large_string).
        empty = pl.from_arrow(schema.empty_table())
        if not isinstance(empty, pl.DataFrame):
            raise TypeError("a stored frame schema must decode to a polars DataFrame")
        return [str(dtype) for dtype in empty.dtypes]
    return [str(field.type) for field in schema]


def _cut_name(text: str) -> str:
    if len(text) <= MAX_PREVIEW_NAME_CHARS:
        return text
    return text[:MAX_PREVIEW_NAME_CHARS] + _ELLIPSIS


def _row(
    cells_by_column: list[list[object]], index: int
) -> tuple[tuple[PreviewCell, ...], bool]:
    row: list[PreviewCell] = []
    cut = False
    for cells in cells_by_column:
        cell, cell_cut = _cell(cells[index])
        row.append(cell)
        cut |= cell_cut
    return tuple(row), cut


def _cell(value: object) -> tuple[PreviewCell, bool]:
    if value is None or isinstance(value, bool):
        return value, False
    if isinstance(value, int):
        if -_MAX_EXACT_INT <= value <= _MAX_EXACT_INT:
            return value, False
        return _text(str(value))
    if isinstance(value, float):
        return (value, False) if math.isfinite(value) else (repr(value), False)
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat(), False
    if isinstance(value, (timedelta, Decimal)):
        return _text(str(value))
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>", False
    # Lists, structs and maps: their JSON, cut like text.
    return _text(json.dumps(value, ensure_ascii=False, default=str))


def _text(text: str) -> tuple[str, bool]:
    if len(text) <= MAX_PREVIEW_CELL_CHARS:
        return text, False
    omitted = len(text) - MAX_PREVIEW_CELL_CHARS
    return f"{text[:MAX_PREVIEW_CELL_CHARS]}{_ELLIPSIS} [+{omitted} chars]", True


def _rows_json(rows: tuple[tuple[PreviewCell, ...], ...]) -> str:
    return json.dumps(rows, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
