"""Table versions, commit records and catalog views: the JSON every host reads and writes."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    NonNegativeInt,
    SerializerFunctionWrapHandler,
    field_serializer,
    model_serializer,
    model_validator,
)

from ._errors import TableNameError

TABLE_FORMAT_VERSION = 1
TABLE_NAME_PATTERN = r"[a-z][a-z0-9_]{0,62}(\.[a-z][a-z0-9_]{0,62}){0,3}"
TABLE_ID_PATTERN = r"tbl_[0-9a-f]{32}"
WRITER_ID_PATTERN = r"w_[0-9a-f]{32}"
DATA_KEY_PATTERN = r"data/w_[0-9a-f]{32}/[0-9]{6}-[0-9]{4}\.parquet"
_SHA256 = r"[0-9a-f]{64}"
_NAME = re.compile(TABLE_NAME_PATTERN)

type CommitOp = Literal["append", "replace", "reset", "quarantine", "retry"]
type ControlOp = Literal["reset", "quarantine", "retry"]
CONTROL_OPS: frozenset[str] = frozenset({"reset", "quarantine", "retry"})
"""Ops that change a streaming table's position without data: no files."""


def check_table_name(name: str) -> str:
    """``name`` if it is a valid table name; raises ``TableNameError`` otherwise."""
    if not isinstance(name, str) or _NAME.fullmatch(name) is None:
        raise TableNameError(
            f"{name!r} is not a table name: use up to four dot-separated lowercase words "
            "of letters, digits and '_' (each starting with a letter), e.g. 'exports.events'"
        )
    return name


def data_key(writer_id: str, seq: int, part: int) -> str:
    """Key of a data file, relative to ``tables/{table id}/``."""
    return f"data/{writer_id}/{seq:06d}-{part:04d}.parquet"


def commit_key(version: int) -> str:
    """Key of a version's Delta Lake log entry, relative to ``tables/{table id}/``."""
    return f"_delta_log/{version:020d}.json"


def utc_now() -> datetime:
    return datetime.now(UTC)


def format_timestamp(value: datetime) -> str:
    """UTC RFC 3339 with microseconds and ``Z``, as every table record stores time."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def canonical_json(value: BaseModel) -> bytes:
    return json.dumps(
        value.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TableVersion(_Record):
    """One exact version of a named table, as a step returns it."""

    kind: Literal["table_version"] = "table_version"
    table: str = Field(pattern=TABLE_NAME_PATTERN)
    table_id: str = Field(pattern=TABLE_ID_PATTERN)
    version: NonNegativeInt
    rows: NonNegativeInt
    """Rows in the table at this version."""
    added_rows: NonNegativeInt
    """Rows this version's commit added (0 for version 0)."""


class CommitFile(_Record):
    """One data file a commit adds."""

    key: str = Field(pattern=DATA_KEY_PATTERN)
    bytes: NonNegativeInt
    rows: NonNegativeInt
    sha256: str = Field(pattern=_SHA256)


class CommitWriter(_Record):
    """Who wrote a commit: the writer, its run and step, and its seq."""

    id: str = Field(pattern=WRITER_ID_PATTERN)
    run: str = Field(min_length=1)
    step: str = Field(min_length=1)
    unit: str | None = None
    seq: NonNegativeInt


class CommitRecord(_Record):
    """One table version and the files it adds or retires: the logical view of a commit.

    Stored as a Delta Lake log entry (``_delta_log/{version:020d}.json``); the
    shared codec in ``_delta_log`` turns one into the other.
    """

    table: str = Field(pattern=TABLE_ID_PATTERN)
    version: int = Field(ge=1)
    parent: NonNegativeInt
    op: CommitOp
    add: tuple[CommitFile, ...]
    retire: tuple[str, ...] = ()
    schema_sha256: str = Field(pattern=_SHA256)
    consumes: dict[str, NonNegativeInt] = Field(default_factory=dict)
    position: dict[str, JsonValue] | None = None
    writer: CommitWriter
    committed_at: datetime

    @field_serializer("committed_at")
    def _serialize_time(self, value: datetime) -> str:
        return format_timestamp(value)

    @model_validator(mode="after")
    def parent_precedes(self) -> Self:
        if self.parent != self.version - 1:
            raise ValueError("a commit's parent must be the version before it")
        return self

    def is_write_of(self, writer: CommitWriter, files: tuple[CommitFile, ...]) -> bool:
        """Whether this stored commit is the write ``writer`` asks for with ``files``.

        A retry whose reply was lost finds its own commit this way and gets it
        back instead of committing the same seq again.
        """
        return self.writer == writer and self.add == files


def next_commit(
    table_id: str,
    latest: int,
    schema_sha256: str,
    files: tuple[CommitFile, ...],
    writer: CommitWriter,
) -> CommitRecord:
    """The append commit that follows version ``latest``: the record every host stores."""
    return CommitRecord(
        table=table_id,
        version=latest + 1,
        parent=latest,
        op="append",
        add=files,
        schema_sha256=schema_sha256,
        writer=writer,
        committed_at=utc_now(),
    )


def replace_commit(
    table_id: str,
    parent: int,
    schema_sha256: str,
    files: tuple[CommitFile, ...],
    retire: tuple[str, ...],
    consumes: dict[str, int],
    writer: CommitWriter,
) -> CommitRecord:
    """The replace commit on ``parent``: retires ``retire`` (all live files), adds ``files``."""
    return CommitRecord(
        table=table_id,
        version=parent + 1,
        parent=parent,
        op="replace",
        add=files,
        retire=retire,
        schema_sha256=schema_sha256,
        consumes=consumes,
        writer=writer,
        committed_at=utc_now(),
    )


@dataclass(frozen=True)
class RegisteredTable:
    """A table as a run uses it: its id, name and schema digest."""

    id: str
    name: str
    schema_sha256: str


@dataclass(frozen=True)
class TableLayout:
    """A schema as a table version stores it: digest, columns, Arrow and Delta schemas."""

    schema_sha256: str
    columns: tuple[TableColumn, ...]
    arrow_schema: str
    delta_schema: str


@dataclass(frozen=True)
class WriterCommit:
    """A seq one writer committed, the rows it added and the version it made."""

    seq: int
    rows: int
    version: int


class TableColumn(_Record):
    name: str
    type: str
    """The Arrow type, as Arrow prints it."""
    nullable: bool


class TableDefinition(_Record):
    """``tables/{table id}/table.json``: what a table is."""

    version: Literal[1] = TABLE_FORMAT_VERSION
    id: str = Field(pattern=TABLE_ID_PATTERN)
    name: str = Field(pattern=TABLE_NAME_PATTERN)
    schema_sha256: str = Field(pattern=_SHA256)
    columns: tuple[TableColumn, ...]
    arrow_schema: str
    """The Arrow IPC schema, base64: the exact types reads through the SDK return."""
    delta_schema: str
    """The Delta Lake ``schemaString`` of the table (types files store, see ``_schema``)."""
    created_at: datetime
    append_only: bool = True
    """``False`` for a data-flow table, which replace commits rewrite. Written only
    when false, so an append-only table's ``table.json`` keeps its bytes (and
    definitions written before the field read as append-only)."""

    @field_serializer("created_at")
    def _serialize_time(self, value: datetime) -> str:
        return format_timestamp(value)

    @model_serializer(mode="wrap")
    def _append_only_when_false(self, handler: SerializerFunctionWrapHandler):
        data = handler(self)
        if data.get("append_only") is True:
            del data["append_only"]
        return data


class TableNameRecord(_Record):
    """``tables/_names/{name}.json``: name to table id."""

    name: str = Field(pattern=TABLE_NAME_PATTERN)
    table: str = Field(pattern=TABLE_ID_PATTERN)
    created_at: datetime

    @field_serializer("created_at")
    def _serialize_time(self, value: datetime) -> str:
        return format_timestamp(value)


class TableInfo(_Record):
    """A table as the catalog lists it, at its latest version."""

    name: str
    table_id: str
    schema_sha256: str
    columns: tuple[TableColumn, ...]
    latest_version: NonNegativeInt
    rows: NonNegativeInt
    bytes: NonNegativeInt
    files: NonNegativeInt
    holds: NonNegativeInt
    created_at: datetime
    updated_at: datetime
    """The last commit's time, or the creation time before any commit."""
    append_only: bool = True
    """Whether commits only append (``delta.appendOnly``); data-flow tables are replaced."""


class TableHold(_Record):
    """A version a run (and its reruns) holds."""

    holder: str
    version: NonNegativeInt
    pinned: bool
    """Whether this is the version the holder's reads without a version get."""
    first_run: str
    held_at: datetime


class QuarantinedCommit(_Record):
    """An input commit a streaming table quarantined, with its unit's last error."""

    commit_id: str
    """``<input table id>/<version>``."""
    version: int = Field(ge=1)
    attempts: NonNegativeInt
    error_type: str | None
    error_message: str | None
    updated_at: datetime | None


class DroppedTable(_Record):
    name: str
    table_id: str
    versions: NonNegativeInt
    files: NonNegativeInt
    bytes: NonNegativeInt
    released_holds: NonNegativeInt


class CleanedFiles(_Record):
    """One cleanup sweep: replaced files deleted, and past-due files a hold keeps."""

    files: NonNegativeInt
    bytes: NonNegativeInt
    held: NonNegativeInt
