"""Table schemas as Arrow, and rows conformed to them."""

from __future__ import annotations

import base64
import json
import sys
from collections.abc import Iterable, Sequence
from functools import cache
from typing import TYPE_CHECKING

from pydantic import BaseModel, JsonValue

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


_FORBIDDEN_NAME_CHARACTERS = frozenset(" ,;{}()\n\t=")
_REFUSED_TYPES: tuple[tuple[str, str], ...] = (
    ("is_uint64", "use int64, or decimal(20, 0) for values above 2**63 - 1"),
    ("is_float16", "use float32"),
    ("is_time", "store the time of day as int64 microseconds or a string"),
    ("is_duration", "store it as int64 microseconds"),
    ("is_interval", "store it as a struct of int64 fields"),
    ("is_date64", "use date32"),
    ("is_null", "give the column a concrete type"),
    ("is_fixed_size_list", "use a list"),
)


def delta_layout(schema: pa.Schema, table: str) -> tuple[str, pa.Schema]:
    """The Delta Lake ``schemaString`` of ``schema``, and the Arrow schema files store.

    Types Delta lacks are widened where that loses nothing (uint8/16/32 to the next
    signed integer, a dictionary to its values, timestamp ms/s to microseconds);
    readers through the SDK get the declared type back. Anything else Delta cannot
    hold, and column names it cannot hold without column mapping, raise
    ``TableSchemaError``.
    """
    fields, storage = _delta_fields(schema, table, "")
    text = json.dumps(
        {"fields": fields, "type": "struct"}, sort_keys=True, separators=(",", ":")
    )
    return text, pa.schema(storage)


def _delta_fields(
    fields: Iterable[pa.Field], table: str, prefix: str
) -> tuple[list[JsonValue], list[pa.Field]]:
    delta: list[JsonValue] = []
    storage: list[pa.Field] = []
    seen: dict[str, str] = {}
    for field in fields:
        where = f"{prefix}{field.name}"
        if not field.name or _FORBIDDEN_NAME_CHARACTERS & set(field.name):
            raise TableSchemaError(
                f"table {table!r}: column {where!r} has a name Delta Lake tables cannot hold; "
                "use letters, digits and '_' (no space or any of ,;{}()=)"
            )
        other = seen.setdefault(field.name.lower(), field.name)
        if other != field.name:
            raise TableSchemaError(
                f"table {table!r}: columns {prefix}{other!r} and {where!r} differ only by "
                "case; Delta Lake column names must be unique ignoring case"
            )
        kind, stored = _delta_type(field.type, table, where)
        delta.append(
            {"metadata": {}, "name": field.name, "nullable": field.nullable, "type": kind}
        )
        storage.append(pa.field(field.name, stored, nullable=field.nullable))
    return delta, storage


def _delta_type(kind: pa.DataType, table: str, where: str) -> tuple[JsonValue, pa.DataType]:
    """The Delta type of one Arrow type, and the Arrow type data files store it as."""
    types = pa.types
    for test, hint in _REFUSED_TYPES:
        if getattr(types, test)(kind):
            raise TableSchemaError(
                f"table {table!r}: column {where!r} is {kind}, which Delta Lake tables cannot "
                f"hold: {hint}"
            )
    if types.is_dictionary(kind):
        return _delta_type(kind.value_type, table, where)
    simple = _simple_types().get(kind)
    if simple is not None:
        return simple
    if types.is_string_view(kind):
        return "string", pa.large_string()
    if types.is_fixed_size_binary(kind):
        return "binary", pa.binary()
    if types.is_timestamp(kind):
        if kind.unit == "ns":
            raise TableSchemaError(
                f"table {table!r}: column {where!r} is {kind}; Delta Lake stores microseconds, "
                "so cast it to timestamp[us] (pl.Datetime('us')) first"
            )
        return ("timestamp" if kind.tz else "timestamp_ntz"), pa.timestamp("us", kind.tz)
    if types.is_decimal(kind):
        if kind.precision > 38:
            raise TableSchemaError(
                f"table {table!r}: column {where!r} is {kind}; Delta Lake decimals hold at "
                "most 38 digits"
            )
        return f"decimal({kind.precision},{kind.scale})", pa.decimal128(
            kind.precision, kind.scale
        )
    if types.is_list(kind) or types.is_large_list(kind):
        item = kind.value_field
        element, stored = _delta_type(item.type, table, f"{where}[]")
        factory = pa.list_ if types.is_list(kind) else pa.large_list
        return (
            {"containsNull": item.nullable, "elementType": element, "type": "array"},
            factory(pa.field(item.name, stored, nullable=item.nullable)),
        )
    if types.is_map(kind):
        key, key_stored = _delta_type(kind.key_type, table, f"{where}.key")
        item = kind.item_field
        value, value_stored = _delta_type(item.type, table, f"{where}.value")
        return (
            {
                "keyType": key,
                "type": "map",
                "valueContainsNull": item.nullable,
                "valueType": value,
            },
            pa.map_(key_stored, pa.field(item.name, value_stored, nullable=item.nullable)),
        )
    if types.is_struct(kind):
        fields, storage = _delta_fields(list(kind), table, f"{where}.")
        return {"fields": fields, "type": "struct"}, pa.struct(storage)
    raise TableSchemaError(
        f"table {table!r}: column {where!r} is {kind}, which Delta Lake tables cannot hold"
    )


@cache
def _simple_types() -> dict[pa.DataType, tuple[str, pa.DataType]]:
    """Arrow types with one Delta type (built on first use: pyarrow loads lazily)."""
    same = {
        pa.bool_(): "boolean",
        pa.int8(): "byte",
        pa.int16(): "short",
        pa.int32(): "integer",
        pa.int64(): "long",
        pa.float32(): "float",
        pa.float64(): "double",
        pa.string(): "string",
        pa.large_string(): "string",
        pa.binary(): "binary",
        pa.large_binary(): "binary",
        pa.date32(): "date",
    }
    widened = {
        pa.uint8(): ("short", pa.int16()),
        pa.uint16(): ("integer", pa.int32()),
        pa.uint32(): ("long", pa.int64()),
    }
    return {**{kind: (name, kind) for kind, name in same.items()}, **widened}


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
