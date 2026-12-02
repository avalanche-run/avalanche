"""Table schemas as Arrow, and rows conformed to them."""

from __future__ import annotations

import base64
import sys
from collections.abc import Sequence
from typing import TYPE_CHECKING

from pydantic import BaseModel

from ._errors import TableSchemaError
from ._models import TableColumn

if TYPE_CHECKING:
    import dataframely as dy
    import polars as pl
    import pyarrow as pa
else:
    from avalanche._lazy_imports import lazy_module

    pa = lazy_module("pyarrow")

type TableSchema = type[BaseModel] | type[dy.Schema] | pa.Schema
type TableRows = pl.DataFrame | pa.Table | pa.RecordBatch | Sequence[BaseModel]


def arrow_schema_of(schema: TableSchema) -> pa.Schema:
    """The Arrow schema a declaration names: a pydantic model, dataframely schema or Arrow."""
    if isinstance(schema, type) and issubclass(schema, BaseModel):
        from avalanche.model_frame import model_to_arrow_schema

        return model_to_arrow_schema(schema).remove_metadata()
    dataframely = sys.modules.get("dataframely")
    if (
        dataframely is not None
        and isinstance(schema, type)
        and issubclass(schema, dataframely.Schema)
    ):
        return schema.to_pyarrow_schema().remove_metadata()
    pyarrow = sys.modules.get("pyarrow")
    if pyarrow is not None and isinstance(schema, pyarrow.Schema):
        return schema.remove_metadata()
    raise TableSchemaError(
        f"a table schema must be a pydantic model class, a dataframely Schema class or a "
        f"pyarrow.Schema, not {schema!r}"
    )


def columns_of(schema: pa.Schema) -> tuple[TableColumn, ...]:
    return tuple(
        TableColumn(name=field.name, type=str(field.type), nullable=field.nullable)
        for field in schema
    )


def encode_schema(schema: pa.Schema) -> str:
    return base64.b64encode(schema.serialize().to_pybytes()).decode("ascii")


def decode_schema(encoded: str) -> pa.Schema:
    import pyarrow.ipc

    return pyarrow.ipc.read_schema(pa.py_buffer(base64.b64decode(encoded)))


def conform(rows: TableRows, schema: pa.Schema, table: str) -> pa.Table:
    """``rows`` as an Arrow table of exactly ``schema``.

    Columns are matched by name and put in the schema's order, then cast safely.
    A missing or extra column, a failed cast or a null in a non-nullable column
    raises ``TableSchemaError``.
    """
    data = _as_arrow(rows, schema, table)
    names = set(data.column_names)
    expected = set(schema.names)
    if len(names) != data.num_columns:
        raise TableSchemaError(f"rows for table {table!r} repeat a column name")
    if names != expected:
        missing = sorted(expected - names)
        extra = sorted(names - expected)
        raise TableSchemaError(
            f"rows do not match table {table!r}: missing columns {missing}, "
            f"extra columns {extra}"
        )
    columns = []
    for field in schema:
        column = data.column(field.name)
        if not column.type.equals(field.type):
            try:
                column = column.cast(field.type, safe=True)
            except (pa.ArrowInvalid, pa.ArrowNotImplementedError, pa.ArrowTypeError) as exc:
                raise TableSchemaError(
                    f"column {field.name!r} of table {table!r} is {field.type}; the rows' "
                    f"{column.type} values do not convert: {exc}"
                ) from exc
        if not field.nullable and column.null_count:
            raise TableSchemaError(
                f"column {field.name!r} of table {table!r} is not nullable; the rows have "
                f"{column.null_count} null value(s)"
            )
        columns.append(column)
    return pa.Table.from_arrays(columns, schema=schema)


def _as_arrow(rows: TableRows, schema: pa.Schema, table: str) -> pa.Table:
    polars = sys.modules.get("polars")
    if polars is not None:
        if isinstance(rows, polars.LazyFrame):
            raise TableSchemaError(
                f"append to table {table!r} needs rows, not a pl.LazyFrame: call .collect()"
            )
        if isinstance(rows, polars.DataFrame):
            return rows.to_arrow(compat_level=polars.CompatLevel.oldest())
    pyarrow = sys.modules.get("pyarrow")
    if pyarrow is not None:
        if isinstance(rows, pyarrow.Table):
            return rows
        if isinstance(rows, pyarrow.RecordBatch):
            return pyarrow.Table.from_batches([rows])
    if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
        if not rows:
            return schema.empty_table()
        if all(isinstance(row, BaseModel) for row in rows):
            model = type(rows[0])
            if any(type(row) is not model for row in rows):
                raise TableSchemaError(f"rows for table {table!r} mix model classes")
            from avalanche.model_frame import models_to_arrow

            return models_to_arrow(rows, model)
    raise TableSchemaError(
        f"rows for table {table!r} must be a pl.DataFrame, pa.Table, pa.RecordBatch or a "
        f"sequence of pydantic models, not {type(rows).__name__}"
    )
