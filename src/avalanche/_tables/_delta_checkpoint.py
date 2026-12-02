"""Delta Lake checkpoints: reading a version costs one checkpoint plus at most 99 commits.

The process that commits a version that is a multiple of ``CHECKPOINT_INTERVAL``
writes ``_delta_log/{v:020d}.checkpoint.parquet`` (a classic single-file
checkpoint: one row per ``protocol``, ``metaData``, ``txn`` and live ``add``) and
then points ``_delta_log/_last_checkpoint`` at it. A missing or late checkpoint
costs replay, never correctness. Needs pyarrow (step processes and the local
operator have it); the log codec itself does not.
"""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from functools import cache

import pyarrow as pa
import pyarrow.parquet as pq
from pydantic import JsonValue

from ._delta_log import CHECKPOINT_INTERVAL, Action, LogSnapshot, checkpoint_key
from ._errors import TableVersionNotFoundError
from ._models import commit_key

type ReadKey = Callable[[str], bytes | None]
"""Bytes stored under a key relative to the table folder, or ``None`` if absent."""


def read_snapshot(read: ReadKey, version: int) -> LogSnapshot:
    """The table's state at ``version``: the newest checkpoint at or below it, then commits.

    Reads at most one checkpoint per missing multiple of ``CHECKPOINT_INTERVAL``
    probed, then the JSON commits after the checkpoint found (at most 99 when the
    newest one exists).
    """
    snapshot = LogSnapshot(version=-1)
    base = version - version % CHECKPOINT_INTERVAL
    while base > 0:
        data = read(checkpoint_key(base))
        if data is not None:
            snapshot = decode_checkpoint(base, data)
            break
        base -= CHECKPOINT_INTERVAL
    for at in range(snapshot.version + 1, version + 1):
        entry = read(commit_key(at))
        if entry is None:
            raise TableVersionNotFoundError(f"the table's log has no entry for version {at}")
        snapshot.apply(at, entry)
    return snapshot


def encode_checkpoint(snapshot: LogSnapshot) -> tuple[bytes, bytes]:
    """The checkpoint Parquet bytes of ``snapshot`` and its ``_last_checkpoint`` JSON."""
    rows: list[dict[str, object]] = [
        {"protocol": snapshot.protocol},
        {"metaData": _with_maps(snapshot.metadata, ("configuration",), ("format", "options"))},
        *({"txn": txn} for txn in snapshot.txns.values()),
        *(
            {"add": {**_with_maps(add, ("partitionValues",), ("tags",)), "dataChange": False}}
            for add in snapshot.files.values()
        ),
    ]
    table = pa.Table.from_pylist(rows, schema=checkpoint_schema())
    sink = pa.BufferOutputStream()
    pq.write_table(table, sink, compression="zstd")
    content = sink.getvalue().to_pybytes()
    pointer = {
        "numOfAddFiles": len(snapshot.files),
        "size": len(rows),
        "sizeInBytes": len(content),
        "version": snapshot.version,
    }
    return content, json.dumps(pointer, sort_keys=True, separators=(",", ":")).encode("utf-8")


def decode_checkpoint(version: int, data: bytes) -> LogSnapshot:
    """The state a single-file checkpoint of ``version`` holds."""
    snapshot = LogSnapshot(version=version)
    for row in pq.read_table(io.BytesIO(data)).to_pylist():
        if row.get("protocol") is not None:
            snapshot.protocol = _plain(row["protocol"])
        elif row.get("metaData") is not None:
            snapshot.metadata = _plain(
                row["metaData"], ("configuration",), ("format", "options")
            )
        elif row.get("txn") is not None:
            txn = _plain(row["txn"])
            snapshot.txns[str(txn["appId"])] = txn
        elif row.get("add") is not None:
            add = _plain(row["add"], ("partitionValues",), ("tags",))
            snapshot.files[str(add["path"])] = {**add, "dataChange": True}
    return snapshot


@cache
def checkpoint_schema() -> pa.Schema:
    """The checkpoint columns this table writes (Delta's classic checkpoint schema)."""
    strings = pa.map_(pa.string(), pa.string())
    names = pa.list_(pa.string())
    return pa.schema(
        [
            ("txn", pa.struct([("appId", pa.string()), ("version", pa.int64()),
                               ("lastUpdated", pa.int64())])),
            ("add", pa.struct([("path", pa.string()), ("partitionValues", strings),
                               ("size", pa.int64()), ("modificationTime", pa.int64()),
                               ("dataChange", pa.bool_()), ("stats", pa.string()),
                               ("tags", strings)])),
            ("remove", pa.struct([("path", pa.string()), ("deletionTimestamp", pa.int64()),
                                  ("dataChange", pa.bool_())])),
            ("metaData", pa.struct([("id", pa.string()), ("name", pa.string()),
                                    ("description", pa.string()),
                                    ("format", pa.struct([("provider", pa.string()),
                                                          ("options", strings)])),
                                    ("schemaString", pa.string()),
                                    ("partitionColumns", names),
                                    ("configuration", strings),
                                    ("createdTime", pa.int64())])),
            ("protocol", pa.struct([("minReaderVersion", pa.int32()),
                                    ("minWriterVersion", pa.int32()),
                                    ("readerFeatures", names), ("writerFeatures", names)])),
        ]
    )  # fmt: skip


def _with_maps(action: Action, *paths: tuple[str, ...]) -> dict[str, object]:
    """``action`` with the string maps at ``paths`` as key/value pairs (Arrow's map input)."""
    out: dict[str, object] = dict(action)
    for path in paths:
        parent: dict[str, object] = out
        for key in path[:-1]:
            inner = parent[key]
            if not isinstance(inner, dict):
                raise ValueError(f"log action field {key!r} is not an object")
            parent[key] = parent = dict(inner)
        value = parent.get(path[-1])
        if isinstance(value, dict):
            parent[path[-1]] = list(value.items())
    return out


def _plain(value: object, *maps: tuple[str, ...]) -> Action:
    """A checkpoint row's struct as a log action: nulls dropped, string maps as objects."""
    action = _json(value)
    if not isinstance(action, dict):
        raise ValueError("a checkpoint action is not a struct")
    for path in maps:
        parent: JsonValue = action
        for key in path[:-1]:
            parent = parent.get(key) if isinstance(parent, dict) else None
        pairs = parent.get(path[-1]) if isinstance(parent, dict) else None
        if isinstance(parent, dict) and isinstance(pairs, list):
            parent[path[-1]] = {
                str(pair[0]): pair[1] for pair in pairs if isinstance(pair, list)
            }
    return action


def _json(value: object) -> JsonValue:
    if isinstance(value, dict):
        return {str(key): _json(inner) for key, inner in value.items() if inner is not None}
    if isinstance(value, (list, tuple)):
        return [_json(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise ValueError(f"a checkpoint holds a value of type {type(value).__name__}")
