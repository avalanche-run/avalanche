"""A table's commits as a native Delta Lake log, shared by every host.

Each version ``v`` is ``_delta_log/{v:020d}.json`` under the table's folder: one
compact JSON action per line. Version 0 holds ``commitInfo``, ``protocol`` and
``metaData``; an append holds ``commitInfo``, one ``txn`` (writer id, seq) and
one ``add`` per data file; a replace also holds one ``remove`` per retired file;
a control op (``reset``, ``quarantine``, ``retry``) holds ``commitInfo`` only.
Our own fields ride in ``commitInfo.avalanche``, so
outside Delta readers (deltalake, DuckDB, Spark) read the table as is.

Standard library only (plus the record models), so a host without pyarrow can
write and read the log; checkpoints, which are Parquet, live in
``_delta_checkpoint``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

from pydantic import BaseModel, ConfigDict, JsonValue, NonNegativeInt

from ._models import (
    CONTROL_OPS,
    CommitFile,
    CommitOp,
    CommitRecord,
    CommitWriter,
    TableDefinition,
    format_timestamp,
)

type Action = dict[str, JsonValue]

CHECKPOINT_INTERVAL = 100
"""The committer of every version that is a multiple of this writes a checkpoint."""
LAST_CHECKPOINT_KEY = "_delta_log/_last_checkpoint"
_TIMESTAMP_NTZ = "timestamp_ntz"
_NESTED_TYPE_KEYS = ("elementType", "keyType", "valueType")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def checkpoint_key(version: int) -> str:
    """Key of the Parquet checkpoint of ``version``, relative to the table folder."""
    return f"_delta_log/{version:020d}.checkpoint.parquet"


def encode_create(definition: TableDefinition, *, append_only: bool = True) -> bytes:
    """Version 0 of a table: its protocol and metadata, no rows.

    Data-flow tables, which replace commits rewrite, are created without
    ``delta.appendOnly`` (``append_only=False``).
    """
    millis = _millis(definition.created_at)
    return _lines(
        {
            "commitInfo": {
                "avalanche": {"op": "create", "schema_sha256": definition.schema_sha256},
                "operation": "CREATE TABLE",
                "timestamp": millis,
            }
        },
        {"protocol": protocol_of(definition.delta_schema)},
        _metadata(definition, append_only),
    )


def _metadata(definition: TableDefinition, append_only: bool) -> Action:
    return {
        "metaData": {
            "configuration": {"delta.appendOnly": "true"} if append_only else {},
            "createdTime": _millis(definition.created_at),
            "format": {"options": {}, "provider": "parquet"},
            "id": str(UUID(hex=definition.id.removeprefix("tbl_"))),
            "name": definition.name,
            "partitionColumns": [],
            "schemaString": definition.delta_schema,
        }
    }


def protocol_of(delta_schema: str) -> Action:
    """Reader/writer versions: (1, 2), or (3, 7) with features for timestamp_ntz."""
    if not _has_timestamp_ntz(json.loads(delta_schema)):
        return {"minReaderVersion": 1, "minWriterVersion": 2}
    return {
        "minReaderVersion": 3,
        "minWriterVersion": 7,
        "readerFeatures": ["timestampNtz"],
        "writerFeatures": ["appendOnly", "timestampNtz"],
    }


def encode_commit(
    record: CommitRecord,
    retired_bytes: Mapping[str, int] | None = None,
    schema_change: tuple[TableDefinition, TableDefinition] | None = None,
) -> bytes:
    """The log entry of an append or a replace: ``commitInfo``, ``txn``, then the files.

    An append adds files. A replace first removes every retired file
    (``retired_bytes`` gives each one's size, as Delta's ``remove`` carries it),
    then adds the new ones: an ``Overwrite`` write, not a blind append. A
    replace that changes the schema, ``schema_change`` = (parent's definition,
    new definition), also carries a ``metaData`` action (data-flow tables are
    never append-only), plus a ``protocol`` action when the new schema first
    needs timestamp_ntz.
    """
    replace = record.op == "replace"
    millis = _millis(record.committed_at)
    ours: Action = {
        "committed_at": format_timestamp(record.committed_at),
        "consumes": dict(record.consumes),
        "op": record.op,
        "parent": record.parent,
        "position": record.position,
        "schema_sha256": record.schema_sha256,
        "writer": record.writer.model_dump(mode="json"),
    }
    if record.op in CONTROL_OPS:
        # A position change without data: commitInfo only, so outside readers see
        # the same rows at this version as at its parent. A forced full refresh's
        # ``reset`` is the one control op that also retires (removes) every live file.
        if record.add or schema_change or (record.op != "reset" and record.retire):
            raise ValueError(f"a {record.op} commit carries no files")
        sizes = dict(retired_bytes or {})
        if set(sizes) != set(record.retire):
            raise ValueError("retired_bytes must give the size of exactly the retired files")
        return _lines(
            {
                "commitInfo": {
                    "avalanche": ours,
                    "isBlindAppend": not record.retire,
                    "operation": f"AVALANCHE {record.op.upper()}",
                    "operationParameters": {},
                    "timestamp": millis,
                }
            },
            *(_remove(key, sizes[key], millis) for key in record.retire),
        )
    if not replace and (record.op != "append" or record.retire):
        raise ValueError(f"only appends and replaces are log entries, not {record.op!r}")
    sizes = dict(retired_bytes or {})
    if set(sizes) != set(record.retire):
        raise ValueError("retired_bytes must give the size of exactly the retired files")
    actions: list[Action] = [
        {
            "commitInfo": {
                "avalanche": ours,
                "isBlindAppend": not replace,
                "operation": "WRITE",
                "operationParameters": {"mode": "Overwrite" if replace else "Append"},
                "timestamp": millis,
            }
        },
        {
            "txn": {
                "appId": record.writer.id,
                "lastUpdated": millis,
                "version": record.writer.seq,
            }
        },
    ]
    if schema_change is not None:
        if not replace:
            raise ValueError("only a replace commit changes a table's schema")
        old, new = schema_change
        protocol = protocol_of(new.delta_schema)
        if protocol != protocol_of(old.delta_schema) and protocol["minReaderVersion"] == 3:
            actions.append({"protocol": protocol})
        actions.append(_metadata(new, append_only=False))
    actions.extend(_remove(key, sizes[key], millis) for key in record.retire)
    actions.extend(
        {
            "add": {
                "dataChange": True,
                "modificationTime": millis,
                "partitionValues": {},
                "path": added.key,
                "size": added.bytes,
                "stats": json.dumps({"numRecords": added.rows}, separators=(",", ":")),
                "tags": {"sha256": added.sha256},
            }
        }
        for added in record.add
    )
    return _lines(*actions)


def _remove(key: str, size: int, millis: int) -> Action:
    return {
        "remove": {"dataChange": True, "deletionTimestamp": millis, "path": key, "size": size}
    }


def decode_commit(table_id: str, version: int, data: bytes) -> CommitRecord:
    """The record a log entry holds (the inverse of ``encode_commit``)."""
    actions = parse_actions(data)
    info = _CommitInfo.model_validate(actions[0].get("commitInfo")).avalanche
    files = [_Add.model_validate(action["add"]) for action in actions[1:] if "add" in action]
    return CommitRecord(
        table=table_id,
        version=version,
        parent=info.parent,
        op=info.op,
        add=tuple(
            CommitFile(
                key=added.path,
                bytes=added.size,
                rows=_Stats.model_validate_json(added.stats).numRecords,
                sha256=added.tags.sha256,
            )
            for added in files
        ),
        retire=tuple(
            _Remove.model_validate(action["remove"]).path
            for action in actions[1:]
            if "remove" in action
        ),
        schema_sha256=info.schema_sha256,
        consumes=info.consumes,
        position=info.position,
        writer=info.writer,
        committed_at=info.committed_at,
    )


class _Lenient(BaseModel):
    # Outside writers may add fields Delta defines; read only ours.
    model_config = ConfigDict(extra="ignore", frozen=True)


class _OurInfo(_Lenient):
    committed_at: datetime
    consumes: dict[str, NonNegativeInt]
    op: CommitOp
    parent: NonNegativeInt
    position: dict[str, JsonValue] | None
    schema_sha256: str
    writer: CommitWriter


class _CommitInfo(_Lenient):
    avalanche: _OurInfo


class _Tags(_Lenient):
    sha256: str


class _Add(_Lenient):
    path: str
    size: NonNegativeInt
    stats: str
    tags: _Tags


class _Remove(_Lenient):
    path: str


class _Stats(_Lenient):
    numRecords: NonNegativeInt  # noqa: N815 (Delta's field name)


def parse_actions(data: bytes) -> list[Action]:
    """The actions of one log entry, in order; each line holds exactly one."""
    actions: list[Action] = []
    for line in data.decode("utf-8").splitlines():
        action = json.loads(line)
        if not isinstance(action, dict) or len(action) != 1:
            raise ValueError("a Delta log line holds exactly one action")
        actions.append(action)
    return actions


@dataclass
class LogSnapshot:
    """A table's state at one version: what a checkpoint holds."""

    version: int
    protocol: Action = field(default_factory=dict)
    metadata: Action = field(default_factory=dict)
    txns: dict[str, Action] = field(default_factory=dict)
    files: dict[str, Action] = field(default_factory=dict)
    """Live ``add`` actions by path, in commit order."""

    def apply(self, version: int, data: bytes) -> None:
        """Replay log entry ``version`` (the one after this snapshot's version)."""
        if version != self.version + 1:
            raise ValueError(f"log entry {version} does not follow version {self.version}")
        for action in parse_actions(data):
            ((kind, body),) = action.items()
            if not isinstance(body, dict):
                raise ValueError(f"log action {kind!r} is not an object")
            if kind == "protocol":
                self.protocol = body
            elif kind == "metaData":
                self.metadata = body
            elif kind == "txn":
                self.txns[str(body["appId"])] = body
            elif kind == "add":
                self.files[str(body["path"])] = body
            elif kind == "remove":
                self.files.pop(str(body["path"]), None)
            elif kind != "commitInfo":
                raise ValueError(f"log action {kind!r} is not one this table writes")
        self.version = version


def _has_timestamp_ntz(kind: JsonValue) -> bool:
    """Whether a Delta type (a schema, a field's type) holds a timestamp_ntz anywhere."""
    if isinstance(kind, str):
        return kind == _TIMESTAMP_NTZ
    if not isinstance(kind, dict):
        return False
    nested: list[JsonValue] = [kind.get(key) for key in _NESTED_TYPE_KEYS]
    fields = kind.get("fields")
    if isinstance(fields, list):
        nested.extend(column.get("type") for column in fields if isinstance(column, dict))
    return any(_has_timestamp_ntz(inner) for inner in nested if inner is not None)


def _millis(moment: datetime) -> int:
    return (moment - _EPOCH) // timedelta(milliseconds=1)


def _lines(*actions: Action) -> bytes:
    return b"".join(
        json.dumps(action, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
            "utf-8"
        )
        + b"\n"
        for action in actions
    )
