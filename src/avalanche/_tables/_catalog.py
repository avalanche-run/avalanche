"""The local table catalog: one SQLite file under ``lake/tables/``.

Run workers commit to it directly, and ``ava table`` reads it with or without a
running operator, so it is its own database: the operator holds ``state.db``
under an exclusive lock. Every write is a ``BEGIN IMMEDIATE`` transaction, which
is the table's pointer: concurrent appends from any process get consecutive
versions. Each table folder is also a native Delta Lake table: ``_delta_log/``
holds one entry per version (see ``_delta_log``), so outside Delta readers read
it as is; the SDK's own reads trust the catalog rows.

A version's log entry is created (never replaced) only after its transaction
commits, so outside readers never see an uncommitted version. Each commit
transaction first re-creates the previous version's entry from its catalog row
if a crash lost it, so the log is always every committed version but at most
the newest.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from functools import cache
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from pydantic import JsonValue

from avalanche._frames import LAKE_FOLDER_NAME
from avalanche._usage import TableUsage

from ._cleanup import REPLACED_VERSION_RETENTION, retired_files_due
from ._delta_log import (
    CHECKPOINT_INTERVAL,
    LAST_CHECKPOINT_KEY,
    checkpoint_key,
    decode_commit,
    encode_commit,
    encode_create,
)
from ._errors import (
    AlreadyConsumedError,
    NotQuarantinedError,
    ParentMovedError,
    SeqCommittedError,
    TableError,
    TableHeldError,
    TableNotFoundError,
    TableSchemaError,
    TableVersionNotFoundError,
)
from ._models import (
    CleanedFiles,
    CommitFile,
    CommitRecord,
    CommitWriter,
    ControlOp,
    DroppedTable,
    QuarantinedCommit,
    RegisteredTable,
    TableColumn,
    TableDefinition,
    TableHold,
    TableInfo,
    TableLayout,
    TableNameRecord,
    TableVersion,
    WriterCommit,
    canonical_json,
    commit_key,
    format_timestamp,
    next_commit,
    replace_commit,
    utc_now,
)
from ._position import SourceValue, StreamPosition, unit_position
from ._uploads import SeqState, reap_seq

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    import pyarrow as pa

TABLES_FOLDER_NAME = "tables"
CATALOG_FILE_NAME = "catalog.db"
CATALOG_SCHEMA_VERSION = 6
_BUSY_TIMEOUT_MS = 60_000

_SCHEMA = (
    """CREATE TABLE tables (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  schema_sha256 TEXT NOT NULL,
  definition TEXT NOT NULL,
  latest_version INTEGER NOT NULL DEFAULT 0,
  rows INTEGER NOT NULL DEFAULT 0,
  bytes INTEGER NOT NULL DEFAULT 0,
  files INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
)""",
    """CREATE TABLE table_versions (
  table_id TEXT NOT NULL REFERENCES tables(id) ON DELETE CASCADE,
  version INTEGER NOT NULL,
  op TEXT NOT NULL,
  added_rows INTEGER NOT NULL,
  added_bytes INTEGER NOT NULL,
  rows INTEGER NOT NULL,
  writer_id TEXT NOT NULL,
  writer_run TEXT NOT NULL,
  writer_step TEXT NOT NULL,
  writer_seq INTEGER NOT NULL,
  committed_at TEXT NOT NULL,
  commit_sha256 TEXT NOT NULL,
  record TEXT NOT NULL,
  PRIMARY KEY (table_id, version),
  UNIQUE (table_id, writer_id, writer_seq)
)""",
    """CREATE TABLE table_files (
  table_id TEXT NOT NULL REFERENCES tables(id) ON DELETE CASCADE,
  key TEXT NOT NULL,
  rows INTEGER NOT NULL,
  bytes INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  added_version INTEGER NOT NULL,
  retired_version INTEGER,
  PRIMARY KEY (table_id, key)
)""",
    "CREATE INDEX table_files_by_version ON table_files (table_id, added_version)",
    """CREATE TABLE table_holds (
  holder TEXT NOT NULL,
  table_id TEXT NOT NULL REFERENCES tables(id) ON DELETE CASCADE,
  version INTEGER NOT NULL,
  pinned INTEGER NOT NULL,
  first_run TEXT NOT NULL,
  held_at TEXT NOT NULL,
  PRIMARY KEY (holder, table_id, version)
)""",
    "CREATE UNIQUE INDEX table_holds_one_pin ON table_holds (holder, table_id) "
    "WHERE pinned = 1",
)


class LocalTableCatalog:
    """Named tables under ``lake/tables/`` beside the operator's ``state.db``."""

    def __init__(self, lake_root: Path, *, run_id: str | None = None) -> None:
        self.run_id = run_id
        self.lake_root = lake_root
        self.root = lake_root / TABLES_FOLDER_NAME
        self.path = self.root / CATALOG_FILE_NAME

    @classmethod
    def beside_state_db(cls, state_db: Path) -> LocalTableCatalog:
        return cls(state_db.parent / LAKE_FOLDER_NAME)

    def table_folder(self, table_id: str) -> Path:
        return self.root / table_id

    # Reads (never create the catalog) -------------------------------------------------

    def tables(self) -> list[TableInfo]:
        with self._read() as connection:
            if connection is None:
                return []
            rows = connection.execute(f"{_INFO_SELECT} ORDER BY t.name").fetchall()
        return [_table_info(row) for row in rows]

    def table(self, name: str) -> TableInfo:
        with self._read() as connection:
            row = (
                None
                if connection is None
                else connection.execute(f"{_INFO_SELECT} WHERE t.name = ?", (name,)).fetchone()
            )
        if row is None:
            raise TableNotFoundError(f"no table named {name!r}")
        return _table_info(row)

    def commits(
        self, name: str, *, after: int = 0, limit: int | None = None
    ) -> list[CommitRecord]:
        with self._read_registered() as connection:
            table_id = _table_id(connection, name)
            rows = connection.execute(
                "SELECT version, record FROM table_versions WHERE table_id = ? AND version > ? "
                "ORDER BY version LIMIT ?",
                (table_id, after, -1 if limit is None else limit),
            ).fetchall()
        return [decode_commit(table_id, version, record.encode()) for version, record in rows]

    def commit(self, name: str, version: int) -> CommitRecord:
        with self._read_registered() as connection:
            table_id = _table_id(connection, name)
            row = connection.execute(
                "SELECT record FROM table_versions WHERE table_id = ? AND version = ?",
                (table_id, version),
            ).fetchone()
        if row is None:
            raise TableVersionNotFoundError(
                f"table {name!r} has no commit for version {version}"
            )
        return decode_commit(table_id, version, row[0].encode())

    def holds(self, name: str) -> list[TableHold]:
        with self._read_registered() as connection:
            table_id = _table_id(connection, name)
            rows = connection.execute(
                "SELECT holder, version, pinned, first_run, held_at FROM table_holds "
                "WHERE table_id = ? ORDER BY holder, version",
                (table_id,),
            ).fetchall()
        return [
            TableHold(
                holder=holder,
                version=version,
                pinned=bool(pinned),
                first_run=first_run,
                held_at=datetime.fromisoformat(held_at),
            )
            for holder, version, pinned, first_run, held_at in rows
        ]

    def usage(self) -> tuple[TableUsage, ...]:
        """Bytes each table occupies, by name, from catalog rows (``avalanche._usage`` rules).

        Data and log sizes come from the commit rows. No row records a checkpoint's
        size, so each checkpoint the latest version implies (one per
        ``CHECKPOINT_INTERVAL`` versions) and ``_last_checkpoint`` are looked up by
        key: one ``stat`` per checkpoint, never a directory listing. A missing
        checkpoint (its writer died) counts 0.
        """
        with self._read() as connection:
            if connection is None:
                return ()
            rows = connection.execute(
                "SELECT t.id, t.name, t.latest_version, t.definition, t.append_only, "
                "(SELECT COUNT(*) FROM table_files f WHERE f.table_id = t.id "
                "AND f.deleted_at IS NULL), "
                "(SELECT COALESCE(SUM(f.bytes), 0) FROM table_files f "
                "WHERE f.table_id = t.id AND f.deleted_at IS NULL), "
                "(SELECT COALESCE(SUM(LENGTH(CAST(v.record AS BLOB))), 0) "
                "FROM table_versions v WHERE v.table_id = t.id) FROM tables t ORDER BY t.name"
            ).fetchall()
        usage = []
        for row in rows:
            table_id, name, latest, definition, append_only, files, data_bytes, log = row
            parsed = TableDefinition.model_validate_json(definition)
            folder = self.table_folder(table_id)
            checkpoint_keys = [
                checkpoint_key(version)
                for version in range(CHECKPOINT_INTERVAL, latest + 1, CHECKPOINT_INTERVAL)
            ]
            if checkpoint_keys:
                checkpoint_keys.append(LAST_CHECKPOINT_KEY)
            name_record = TableNameRecord(
                name=name, table=table_id, created_at=parsed.created_at
            )
            usage.append(
                TableUsage(
                    name=name,
                    table_id=table_id,
                    versions=latest,
                    files=files,
                    data_bytes=data_bytes,
                    log_bytes=len(encode_create(parsed, append_only=bool(append_only)))
                    + log
                    + sum(_size(folder / key) for key in checkpoint_keys),
                    definition_bytes=len(definition.encode("utf-8")),
                    name_record_bytes=len(canonical_json(name_record)),
                )
            )
        return tuple(usage)

    def read(self, name: str, version: int, annotation: object = None) -> object:
        """Version ``version`` of ``name`` as ``annotation`` asks (default ``pl.DataFrame``)."""
        with self._read() as connection:
            table_id = _table_id(connection, name)
        return self.read_id(table_id, version, annotation)

    # Writes and run-side reads ---------------------------------------------------------

    def register(
        self,
        name: str,
        schema_sha256: str,
        columns: tuple[TableColumn, ...],
        arrow_schema: str,
        delta_schema: str,
        *,
        append_only: bool = True,
    ) -> RegisteredTable:
        """The table named ``name``, registered now at version 0 if it is new."""
        with self._write() as connection:
            row = connection.execute(
                "SELECT id, schema_sha256 FROM tables WHERE name = ?", (name,)
            ).fetchone()
            if row is not None:
                table_id, stored = row
                if stored != schema_sha256:
                    raise TableSchemaError(
                        f"table {name!r} exists with another schema; tables keep the schema "
                        "they were registered with (drop the table to change it)"
                    )
                return RegisteredTable(table_id, name, stored)
            table_id = f"tbl_{uuid4().hex}"
            now = utc_now()
            definition = TableDefinition(
                id=table_id,
                name=name,
                schema_sha256=schema_sha256,
                columns=columns,
                arrow_schema=arrow_schema,
                delta_schema=delta_schema,
                created_at=now,
                append_only=append_only,
            )
            definition_bytes = canonical_json(definition)
            write_file(self.table_folder(table_id) / "table.json", definition_bytes)
            write_file(
                self.root / "_names" / f"{name}.json",
                canonical_json(TableNameRecord(name=name, table=table_id, created_at=now)),
                replace=True,
            )
            stamp = format_timestamp(now)
            connection.execute(
                "INSERT INTO tables (id, name, schema_sha256, definition, created_at, "
                "updated_at, append_only) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    table_id,
                    name,
                    schema_sha256,
                    definition_bytes.decode("utf-8"),
                    stamp,
                    stamp,
                    int(append_only),
                ),
            )
            if iceberg_enabled():
                from ._iceberg import write_registration

                write_registration(self.table_folder(table_id), definition)
        self._publish_log(table_id, 0, encode_create(definition, append_only=append_only))
        return RegisteredTable(table_id, name, schema_sha256)

    def writer_commits(self, table_id: str, writer_id: str) -> tuple[WriterCommit, ...]:
        """The seqs ``writer_id`` committed to the table, in seq order."""
        if self.run_id is not None:
            with self._write() as connection:
                connection.execute(
                    "INSERT OR IGNORE INTO table_writers (table_id, writer_id, run) "
                    "VALUES (?, ?, ?)",
                    (table_id, writer_id, self.run_id),
                )
        with self._read() as connection:
            if connection is None:
                return ()
            rows = connection.execute(
                "SELECT writer_seq, added_rows, version FROM table_versions "
                "WHERE table_id = ? AND writer_id = ? ORDER BY writer_seq",
                (table_id, writer_id),
            ).fetchall()
        return tuple(WriterCommit(seq, rows, version) for seq, rows, version in rows)

    def put_data(self, table_id: str, key: str, content: bytes) -> None:
        """Store one data file under the table's folder, durably."""
        _, writer_id, filename = key.split("/")
        seq = int(filename.split("-", 1)[0])
        with self._write() as connection:
            state = self._upload_state(connection, table_id, writer_id, seq).for_upload()
            self._save_upload(connection, table_id, writer_id, seq, state)
        # Outside the write lock, so parallel steps' uploads never queue behind each other.
        # No cleanup can mark this seq meanwhile: the writer's live run row (written by
        # writer_commits before any upload) makes it claimed until the run's processes end.
        write_file(self.table_folder(table_id) / key, content, replace=True)

    def commit_append(
        self, table_id: str, files: Sequence[CommitFile], writer: CommitWriter
    ) -> TableVersion:
        """Commit ``files`` (already written) as the table's next version."""
        return self._commit(table_id, tuple(files), writer)

    def commit_replace(
        self,
        table_id: str,
        parent: int,
        files: Sequence[CommitFile],
        consumes: Mapping[str, int],
        writer: CommitWriter,
        schema: TableLayout | None = None,
    ) -> TableVersion:
        """Commit ``files`` as the whole next version; every live file of ``parent`` retires."""
        return self._commit(
            table_id, tuple(files), writer, replace=(parent, dict(consumes), schema)
        )

    def commit_unit(
        self,
        table_id: str,
        parent: int,
        files: Sequence[CommitFile],
        consumes: Mapping[str, int],
        position: Mapping[str, JsonValue] | None,
        writer: CommitWriter,
    ) -> TableVersion:
        """Append one streaming-table unit's ``files`` with its new position.

        A reader unit (``consumes`` names one input commit) gets the latest
        commit's position plus that input, read in the commit's transaction, so
        it rebases onto a moved parent; if the input is already done it raises
        ``AlreadyConsumedError`` after deleting the files it uploaded under its
        own writer prefix. A source unit (``consumes`` empty) stores
        ``position`` and needs ``parent`` to be the latest version.
        """
        try:
            return self._commit(
                table_id, tuple(files), writer, unit=(parent, dict(consumes), position)
            )
        except AlreadyConsumedError:
            folder, own = self.table_folder(table_id), f"data/{writer.id}/"
            for file in files:
                if file.key.startswith(own):
                    (folder / file.key).unlink(missing_ok=True)
            raise

    def commit_control(
        self,
        table_id: str,
        parent: int,
        op: ControlOp,
        position: Mapping[str, JsonValue],
        writer: CommitWriter,
    ) -> TableVersion:
        """Commit a position change without data (``reset``, ``quarantine``, ``retry``).

        Raises ``ParentMovedError`` when ``parent`` is not the latest version.
        """
        return self._commit(table_id, (), writer, control=(parent, op, dict(position)))

    def commit_reset(
        self,
        table_id: str,
        parent: int,
        position: Mapping[str, JsonValue],
        writer: CommitWriter,
        *,
        retire_all: bool,
        above: tuple[str, int] | None,
    ) -> TableVersion:
        """Commit a streaming table's ``reset`` to ``position``.

        ``retire_all`` (a forced full refresh) retires every live file of ``parent``.
        In the same transaction it deletes the table's unit records: those of input
        ``above = (input table id, N)`` with a version above N, or all of them when
        ``above`` is ``None``, so a reprocessed commit starts again at attempt 1.
        Raises ``ParentMovedError`` when ``parent`` is not the latest version.
        """
        return self._commit(
            table_id,
            (),
            writer,
            control=(parent, "reset", dict(position)),
            reset=(retire_all, above),
        )

    def _position_at(
        self, connection: sqlite3.Connection, table_id: str, version: int
    ) -> StreamPosition:
        if version == 0:
            return StreamPosition.of(None)
        (record,) = connection.execute(
            "SELECT record FROM table_versions WHERE table_id = ? AND version = ?",
            (table_id, version),
        ).fetchone()
        return StreamPosition.of(decode_commit(table_id, version, record.encode()).position)

    def _commit(
        self,
        table_id: str,
        files: tuple[CommitFile, ...],
        writer: CommitWriter,
        replace: tuple[int, dict[str, int], TableLayout | None] | None = None,
        unit: tuple[int, dict[str, int], Mapping[str, JsonValue] | None] | None = None,
        control: tuple[int, ControlOp, dict[str, JsonValue]] | None = None,
        reset: tuple[bool, tuple[str, int] | None] | None = None,
    ) -> TableVersion:
        with self._write() as connection:
            row = connection.execute(
                "SELECT name, schema_sha256, latest_version, rows, bytes, files, definition, "
                "append_only FROM tables WHERE id = ?",
                (table_id,),
            ).fetchone()
            if row is None:
                raise TableNotFoundError(f"table {table_id} was dropped")
            name, schema_sha256, latest, rows, size, file_count, definition, append_only = row
            stored = connection.execute(
                "SELECT version, record, rows, added_rows FROM table_versions "
                "WHERE table_id = ? AND writer_id = ? AND writer_seq = ?",
                (table_id, writer.id, writer.seq),
            ).fetchone()
            if stored is not None:
                committed = decode_commit(table_id, stored[0], stored[1].encode())
                if committed.is_write_of(writer, files):
                    # This very write, committed by an attempt whose reply was lost.
                    return TableVersion(
                        table=name,
                        table_id=table_id,
                        version=committed.version,
                        rows=stored[2],
                        added_rows=stored[3],
                    )
                raise SeqCommittedError(
                    f"writer {writer.id} already committed seq {writer.seq} to table {name!r}"
                )
            if replace is not None and append_only:
                raise TableError(
                    f"table {name!r} is append-only; only data-flow tables are replaced"
                )
            single_writer = replace or control or (unit if unit and not unit[1] else None)
            if single_writer is not None and single_writer[0] != latest:
                raise ParentMovedError(
                    f"table {name!r} moved: its latest version is {latest}, "
                    f"not {single_writer[0]}"
                )
            position = None if control is None else control[2]
            if unit is not None:
                # At most once per input commit: checked against the latest position
                # under this transaction (one indexed read), never by scanning.
                _, consumes, given = unit
                if consumes:
                    parent_position = self._position_at(connection, table_id, latest)
                    position = unit_position(parent_position, consumes).as_record()
                elif given is not None:
                    position = dict(given)
            if self._upload_state(connection, table_id, writer.id, writer.seq).expired:
                raise TableError("upload_expired: files were deleted; the step may retry")
            parsed = TableDefinition.model_validate_json(definition)
            self._restore_log(connection, table_id, latest, parsed, bool(append_only))
            added_rows = sum(file.rows for file in files)
            added_bytes = sum(file.bytes for file in files)
            changed: TableDefinition | None = None
            if replace is None:
                record = next_commit(table_id, latest, schema_sha256, files, writer)
                if unit is not None or control is not None:
                    record = record.model_copy(
                        update={
                            "op": "append" if control is None else control[1],
                            "consumes": {} if unit is None else unit[1],
                            "position": position,
                        }
                    )
                if reset is not None and reset[0]:
                    live = connection.execute(
                        "SELECT key, bytes FROM table_files WHERE table_id = ? "
                        "AND retired_version IS NULL ORDER BY added_version, key",
                        (table_id,),
                    ).fetchall()
                    record = record.model_copy(update={"retire": tuple(k for k, _ in live)})
                    data = encode_commit(record, dict(live))
                    connection.execute(
                        "UPDATE table_files SET retired_version = ? WHERE table_id = ? "
                        "AND retired_version IS NULL",
                        (record.version, table_id),
                    )
                    rows, size, file_count = 0, 0, 0
                else:
                    data = encode_commit(record)
                    rows, size = rows + added_rows, size + added_bytes
                    file_count += len(files)
                if reset is not None:
                    _delete_units(connection, name, reset[1])
            else:
                _, consumes, layout = replace
                current = _definition_at(connection, table_id, latest, parsed)
                if layout is not None and layout.schema_sha256 != current.schema_sha256:
                    changed = current.model_copy(update=vars(layout))
                    schema_sha256 = changed.schema_sha256
                live = connection.execute(
                    "SELECT key, bytes FROM table_files WHERE table_id = ? "
                    "AND retired_version IS NULL ORDER BY added_version, key",
                    (table_id,),
                ).fetchall()
                record = replace_commit(
                    table_id,
                    latest,
                    schema_sha256,
                    files,
                    tuple(key for key, _ in live),
                    consumes,
                    writer,
                )
                data = encode_commit(
                    record, dict(live), None if changed is None else (current, changed)
                )
                connection.execute(
                    "UPDATE table_files SET retired_version = ? WHERE table_id = ? "
                    "AND retired_version IS NULL",
                    (record.version, table_id),
                )
                rows, size, file_count = added_rows, added_bytes, len(files)
            version, stamp = record.version, format_timestamp(record.committed_at)
            connection.execute(
                "INSERT INTO table_versions (table_id, version, op, added_rows, added_bytes, "
                "rows, writer_id, writer_run, writer_step, writer_seq, committed_at, "
                "commit_sha256, record, definition) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    table_id,
                    version,
                    record.op,
                    added_rows,
                    added_bytes,
                    rows,
                    writer.id,
                    writer.run,
                    writer.step,
                    writer.seq,
                    stamp,
                    hashlib.sha256(data).hexdigest(),
                    data.decode("utf-8"),
                    None if changed is None else canonical_json(changed).decode("utf-8"),
                ),
            )
            connection.executemany(
                "INSERT INTO table_files (table_id, key, rows, bytes, sha256, added_version) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [(table_id, f.key, f.rows, f.bytes, f.sha256, version) for f in files],
            )
            connection.execute(
                "UPDATE tables SET latest_version = ?, rows = ?, bytes = ?, files = ?, "
                "schema_sha256 = ?, updated_at = ? WHERE id = ?",
                (version, rows, size, file_count, schema_sha256, stamp, table_id),
            )
            # on_commit: one trigger row per enabled data flow reading this table, in
            # this transaction (one indexed lookup; usually no row).
            connection.execute(
                "INSERT INTO dataflow_triggers (dataflow, table_name, version) "
                "SELECT dataflow, table_name, ? FROM dataflow_inputs WHERE table_name = ?",
                (version, name),
            )
            iceberg = iceberg_enabled()
            if iceberg:
                from ._iceberg import write_version

                write_version(
                    self.table_folder(table_id),
                    parsed,
                    record,
                    lambda earlier: self.logged_commit(table_id, earlier),
                    lambda at: _definition_at(connection, table_id, at, parsed),
                )
        self._publish_log(table_id, version, data)
        if version % CHECKPOINT_INTERVAL == 0:
            self._write_checkpoint(table_id, version)
        if iceberg:
            self._publish_iceberg_hint(table_id)
        return TableVersion(
            table=name, table_id=table_id, version=version, rows=rows, added_rows=added_rows
        )

    def logged_commit(self, table_id: str, version: int) -> CommitRecord:
        """The commit of ``version`` as the table's Delta log holds it."""
        data = (self.table_folder(table_id) / commit_key(version)).read_bytes()
        return decode_commit(table_id, version, data)

    def read_log(self, table_id: str, key: str) -> bytes | None:
        """Bytes under ``key`` in the table's folder (its ``_delta_log/``), if present."""
        path = self.table_folder(table_id) / key
        return path.read_bytes() if path.exists() else None

    def _publish_log(self, table_id: str, version: int, data: bytes) -> None:
        """Create the log entry of a committed version; never replaces another entry."""
        target = self.table_folder(table_id) / commit_key(version)
        try:
            write_file(target, data)
        except FileExistsError:
            # The next commit's transaction re-created it first, from the same row.
            if target.read_bytes() != data:
                raise RuntimeError(
                    f"table {table_id}: log entry {version} holds other bytes than the "
                    "catalog's commit"
                ) from None

    def _restore_log(
        self,
        connection: sqlite3.Connection,
        table_id: str,
        latest: int,
        definition: TableDefinition,
        append_only: bool,
    ) -> None:
        """Re-create the entry of ``latest`` if its committer died before creating it."""
        if (self.table_folder(table_id) / commit_key(latest)).exists():
            return
        if latest == 0:
            data = encode_create(definition, append_only=append_only)
        else:
            (record,) = connection.execute(
                "SELECT record FROM table_versions WHERE table_id = ? AND version = ?",
                (table_id, latest),
            ).fetchone()
            data = record.encode("utf-8")
        self._publish_log(table_id, latest, data)

    def _write_checkpoint(self, table_id: str, version: int) -> None:
        """Checkpoint ``version`` (a multiple of 100) and point ``_last_checkpoint`` at it."""
        from ._delta_checkpoint import encode_checkpoint, read_snapshot

        snapshot = read_snapshot(lambda key: self.read_log(table_id, key), version)
        content, pointer = encode_checkpoint(snapshot)
        folder = self.table_folder(table_id)
        write_file(folder / checkpoint_key(version), content, replace=True)
        with self._write() as connection:
            row = connection.execute(
                "SELECT 1 FROM tables WHERE id = ?", (table_id,)
            ).fetchone()
            current = self.read_log(table_id, LAST_CHECKPOINT_KEY)
            newer = current is None or json.loads(current)["version"] < version
            if row is not None and newer:
                write_file(folder / LAST_CHECKPOINT_KEY, pointer, replace=True)

    def _publish_iceberg_hint(self, table_id: str) -> None:
        """Point Iceberg readers of the latest version at the latest committed one.

        Written after COMMIT, under the write lock so concurrent writers leave
        the newest version; a commit that rolled back is never named.
        """
        from ._iceberg import write_version_hint

        with self._write() as connection:
            row = connection.execute(
                "SELECT latest_version FROM tables WHERE id = ?", (table_id,)
            ).fetchone()
            if row is not None:
                write_version_hint(self.table_folder(table_id), row[0])

    def hold(self, holder: str, table_id: str, run_id: str, version: int | None) -> int:
        """The version ``holder`` reads: its pin (taken now at the latest) or ``version``."""
        with self._write() as connection:
            row = connection.execute(
                "SELECT name, latest_version FROM tables WHERE id = ?", (table_id,)
            ).fetchone()
            if row is None:
                raise TableNotFoundError(f"table {table_id} was dropped")
            name, latest = row
            if version is None:
                pinned = connection.execute(
                    "SELECT version FROM table_holds WHERE holder = ? AND table_id = ? "
                    "AND pinned = 1",
                    (holder, table_id),
                ).fetchone()
                if pinned is not None:
                    return pinned[0]
                version, pin = latest, 1
            else:
                if version > latest:
                    raise TableVersionNotFoundError(
                        f"table {name!r} has no version {version}; its latest is {latest}"
                    )
                pin = 0
            connection.execute(
                "INSERT OR IGNORE INTO table_holds (holder, table_id, version, pinned, "
                "first_run, held_at) VALUES (?, ?, ?, ?, ?, ?)",
                (holder, table_id, version, pin, run_id, format_timestamp(utc_now())),
            )
        return version

    def consumes_of(self, table_id: str, version: int) -> dict[str, int]:
        with self._read_registered() as connection:
            row = connection.execute(
                "SELECT record FROM table_versions WHERE table_id = ? AND version = ?",
                (table_id, version),
            ).fetchone()
        if row is None:
            raise TableVersionNotFoundError(
                f"table {table_id} has no commit for version {version}"
            )
        return dict(decode_commit(table_id, version, row[0].encode()).consumes)

    def position_of(self, table_id: str, version: int) -> StreamPosition:
        """The streaming position version ``version`` stores (empty at version 0)."""
        with self._read_registered() as connection:
            return self._position_at(connection, table_id, version)

    def read_added(self, table_id: str, version: int, annotation: object = None) -> object:
        """Only the rows commit ``version`` added, in the shape ``annotation`` asks."""
        from avalanche._frames import read_parquet_files

        from ._schema import decode_schema

        with self._read_registered() as connection:
            (definition,) = connection.execute(
                "SELECT definition FROM tables WHERE id = ?", (table_id,)
            ).fetchone()
            parsed = _definition_at(
                connection, table_id, version, TableDefinition.model_validate_json(definition)
            )
            files = connection.execute(
                "SELECT key, rows FROM table_files WHERE table_id = ? AND added_version = ? "
                "ORDER BY key",
                (table_id, version),
            ).fetchall()
        folder = self.table_folder(table_id)
        return read_parquet_files(
            [folder / key for key, _ in files],
            sum(rows for _, rows in files),
            decode_schema(parsed.arrow_schema),
            object if annotation is None else annotation,
        )

    def version_of(self, table_id: str, version: int) -> TableVersion:
        with self._read_registered() as connection:
            row = connection.execute(
                "SELECT t.name, v.rows, v.added_rows FROM tables t LEFT JOIN table_versions v "
                "ON v.table_id = t.id AND v.version = ? WHERE t.id = ?",
                (version, table_id),
            ).fetchone()
        if row is None:
            raise TableNotFoundError(f"table {table_id} was dropped")
        name, rows, added_rows = row
        if rows is None:
            if version != 0:
                raise TableVersionNotFoundError(f"table {name!r} has no version {version}")
            rows = added_rows = 0
        return TableVersion(
            table=name, table_id=table_id, version=version, rows=rows, added_rows=added_rows
        )

    def read_id(self, table_id: str, version: int, annotation: object = None) -> object:
        """Version ``version`` of a table by id, in the shape ``annotation`` asks."""
        from avalanche._frames import read_parquet_files

        from ._schema import decode_schema

        with self._read_registered() as connection:
            row = connection.execute(
                "SELECT name, definition, latest_version FROM tables WHERE id = ?", (table_id,)
            ).fetchone()
            if row is None:
                raise TableNotFoundError(f"table {table_id} was dropped")
            name, definition, latest = row
            parsed = _definition_at(
                connection, table_id, version, TableDefinition.model_validate_json(definition)
            )
            if version > latest:
                raise TableVersionNotFoundError(
                    f"table {name!r} has no version {version}; its latest is {latest}"
                )
            files = connection.execute(
                "SELECT key, rows FROM table_files WHERE table_id = ? AND added_version <= ? "
                "AND (retired_version IS NULL OR retired_version > ?) "
                "ORDER BY added_version, key",
                (table_id, version, version),
            ).fetchall()
        schema: pa.Schema = decode_schema(parsed.arrow_schema)
        folder = self.table_folder(table_id)
        return read_parquet_files(
            [folder / key for key, _ in files],
            sum(rows for _, rows in files),
            schema,
            object if annotation is None else annotation,
        )

    def drop(self, name: str, *, force: bool = False) -> DroppedTable:
        """Remove the table, its versions and files; refused while holds exist unless forced."""
        with self._write() as connection:
            row = connection.execute(
                "SELECT id, latest_version, bytes, files FROM tables WHERE name = ?", (name,)
            ).fetchone()
            if row is None:
                raise TableNotFoundError(f"no table named {name!r}")
            table_id, versions, size, files = row
            holders = tuple(
                holder
                for (holder,) in connection.execute(
                    "SELECT DISTINCT holder FROM table_holds WHERE table_id = ? "
                    "ORDER BY holder",
                    (table_id,),
                )
            )
            if holders and not force:
                raise TableHeldError(
                    f"table {name!r} is held by {len(holders)} run(s), whose reruns read the "
                    "versions they hold; delete those runs first, or force the drop",
                    holders,
                )
            (released,) = connection.execute(
                "SELECT COUNT(*) FROM table_holds WHERE table_id = ?", (table_id,)
            ).fetchone()
            connection.execute("DELETE FROM tables WHERE id = ?", (table_id,))
            name_file = self.root / "_names" / f"{name}.json"
            if name_file.exists():
                record = TableNameRecord.model_validate_json(name_file.read_bytes())
                if record.table == table_id:
                    name_file.unlink()
        shutil.rmtree(self.table_folder(table_id), ignore_errors=True)
        return DroppedTable(
            name=name,
            table_id=table_id,
            versions=versions,
            files=files,
            bytes=size,
            released_holds=released,
        )

    def cleanup(self, now: datetime) -> CleanedFiles:
        """Delete the replaced files ``retired_files_due`` allows at ``now``, by key.

        Reads only retired, undeleted file rows whose replacing commit is
        ``REPLACED_VERSION_RETENTION`` old (a partial index), so a sweep's work grows
        with past-due retirements (and those a hold keeps), never with live files;
        no folder is listed. Files are unlinked inside the write transaction, which
        ``hold`` also takes, so no hold appears between the decision and the delete;
        a crash before the commit leaves rows a later sweep unlinks again.
        """
        if not self.path.exists():
            return CleanedFiles(files=0, bytes=0, held=0)
        cutoff = format_timestamp(now - REPLACED_VERSION_RETENTION)
        deleted = size = held_count = 0
        with self._write() as connection:
            retirements = connection.execute(
                "SELECT DISTINCT f.table_id, f.retired_version, v.record FROM table_files f "
                "JOIN table_versions v ON v.table_id = f.table_id "
                "AND v.version = f.retired_version "
                "WHERE f.retired_version IS NOT NULL AND f.deleted_at IS NULL "
                "AND v.committed_at <= ? ORDER BY f.table_id, f.retired_version",
                (cutoff,),
            ).fetchall()
            stamp = format_timestamp(utc_now())
            for table_id, version, record in retirements:
                files = connection.execute(
                    "SELECT key, added_version, bytes, deleted_at FROM table_files "
                    "WHERE table_id = ? AND retired_version = ?",
                    (table_id, version),
                ).fetchall()
                holds = [
                    held
                    for (held,) in connection.execute(
                        "SELECT DISTINCT version FROM table_holds WHERE table_id = ?",
                        (table_id,),
                    )
                ]
                due = set(
                    retired_files_due(
                        decode_commit(table_id, version, record.encode()),
                        {key: added for key, added, _, _ in files},
                        holds,
                        now,
                    )
                )
                pending = [(key, nbytes) for key, _, nbytes, gone in files if gone is None]
                folder = self.table_folder(table_id)
                for key, nbytes in pending:
                    if key not in due:
                        held_count += 1
                        continue
                    (folder / key).unlink(missing_ok=True)
                    deleted, size = deleted + 1, size + nbytes
                connection.executemany(
                    "UPDATE table_files SET deleted_at = ? WHERE table_id = ? AND key = ?",
                    [(stamp, table_id, key) for key, _ in pending if key in due],
                )
        return CleanedFiles(files=deleted, bytes=size, held=held_count)

    def set_dataflow_inputs(self, inputs: Mapping[str, Sequence[str]]) -> None:
        """Replace the on_commit index: data flow -> the outside tables it reads.

        Only enabled on_commit data flows belong in it; from this transaction on, a
        commit to one of their tables inserts one trigger row per data flow.
        """
        if not inputs and not self.path.exists():
            return  # no catalog yet: nothing can commit, nothing to index
        with self._write() as connection:
            connection.execute("DELETE FROM dataflow_inputs")
            connection.executemany(
                "INSERT INTO dataflow_inputs (table_name, dataflow) VALUES (?, ?)",
                [(table, flow) for flow, tables in inputs.items() for table in tables],
            )

    def take_dataflow_triggers(self) -> list[tuple[str, str, int]]:
        """Remove and return the pending (data flow, table, version) trigger rows."""
        with self._write() as connection:
            return connection.execute(
                "DELETE FROM dataflow_triggers RETURNING dataflow, table_name, version"
            ).fetchall()

    def unit_started(self, table_name: str, commit_id: str, run: str) -> int:
        """Record an attempt of one streaming unit before its code runs; its number.

        A fresh unit costs one create-only insert and no read; only when the record
        exists (an earlier attempt ran) is it read and updated to attempts + 1.
        """
        stamp = format_timestamp(utc_now())
        with self._write() as connection:
            try:
                connection.execute(
                    "INSERT INTO dataflow_units (table_name, commit_id, state, attempts, "
                    "last_run, updated_at) VALUES (?, ?, 'started', 1, ?, ?)",
                    (table_name, commit_id, run, stamp),
                )
                return 1
            except sqlite3.IntegrityError:
                pass
            (attempts,) = connection.execute(
                "UPDATE dataflow_units SET state = 'started', attempts = attempts + 1, "
                "last_run = ?, updated_at = ? WHERE table_name = ? AND commit_id = ? "
                "RETURNING attempts",
                (run, stamp, table_name, commit_id),
            ).fetchone()
        logger.info("unit record read: %s %s attempt %d", table_name, commit_id, attempts)
        return attempts

    def unit_ended(
        self, table_name: str, commit_id: str, state: str, error: BaseException
    ) -> None:
        """Mark one unit ``failed`` (with its error) or ``quarantined``."""
        with self._write() as connection:
            connection.execute(
                "UPDATE dataflow_units SET state = ?, error_type = ?, error_message = ?, "
                "updated_at = ? WHERE table_name = ? AND commit_id = ?",
                (
                    state,
                    type(error).__name__,
                    str(error),
                    format_timestamp(utc_now()),
                    table_name,
                    commit_id,
                ),
            )

    def failed_attempts(self, run: str) -> int | None:
        """The fewest attempts among units that run ``run`` left failed, if any."""
        with self._read() as connection:
            if connection is None:
                return None
            (fewest,) = connection.execute(
                "SELECT MIN(attempts) FROM dataflow_units WHERE last_run = ? "
                "AND state = 'failed'",
                (run,),
            ).fetchone()
        return fewest

    def quarantined(self, table_name: str) -> list[QuarantinedCommit]:
        """The input commits streaming table ``table_name`` holds quarantined.

        The latest commit's position is the truth; the unit records add the last
        error. Costs one position read and one record read per quarantined commit.
        """
        info = self.table(table_name)
        position = self.position_of(info.table_id, info.latest_version)
        if isinstance(position.value, SourceValue):
            return []
        held = [f"{i}/{v}" for i, done in position.value.items() for v in done.quarantined]
        with self._read() as connection:
            records = {
                commit_id: tuple(rest)
                for commit_id, *rest in connection.execute(
                    "SELECT commit_id, attempts, error_type, error_message, updated_at "
                    "FROM dataflow_units WHERE table_name = ?",
                    (table_name,),
                )
                if commit_id in held
            }
        fields = ("attempts", "error_type", "error_message", "updated_at")
        return [
            QuarantinedCommit(
                commit_id=commit_id,
                version=int(commit_id.rsplit("/", 1)[1]),
                # No record: the record write was lost after the quarantine commit.
                **dict(zip(fields, records.get(commit_id, (0, None, None, None)), strict=True)),
            )
            for commit_id in held
        ]

    def retry_quarantined(self, table_name: str, version: int, writer: CommitWriter) -> str:
        """Release quarantined input ``version`` of a streaming table; its commit id.

        Resets the unit record to 0 attempts, then commits ``retry`` removing the
        version from ``quarantined``, so the next refresh runs it as attempt 1. The
        record goes first: a crash between leaves it quarantined with a fresh count.
        Raises ``NotQuarantinedError`` when the latest position does not hold it.
        """
        info = self.table(table_name)
        while True:
            parent = self.table(table_name).latest_version
            position = self.position_of(info.table_id, parent)
            inputs = {} if isinstance(position.value, SourceValue) else position.value
            held = [i for i, done in inputs.items() if version in done.quarantined]
            if not held:
                raise NotQuarantinedError(
                    f"input version {version} is not quarantined in {table_name!r}"
                )
            (input_id,) = held
            commit_id = f"{input_id}/{version}"
            with self._write() as connection:
                connection.execute(
                    "UPDATE dataflow_units SET attempts = 0, updated_at = ? "
                    "WHERE table_name = ? AND commit_id = ?",
                    (format_timestamp(utc_now()), table_name, commit_id),
                )
            done = inputs[input_id]
            released = done.model_copy(
                update={"quarantined": tuple(v for v in done.quarantined if v != version)}
            )
            after = position.model_copy(update={"value": {**inputs, input_id: released}})
            try:
                self.commit_control(info.table_id, parent, "retry", after.as_record(), writer)
                return commit_id
            except ParentMovedError:
                continue  # a refresh committed meanwhile: rebase onto it

    def release_holds(self, holder: str) -> int:
        """Release every hold of ``holder`` (its run was deleted)."""
        if not self.path.exists():
            return 0
        with self._write() as connection:
            return connection.execute(
                "DELETE FROM table_holds WHERE holder = ?", (holder,)
            ).rowcount

    def reap_uploads(self, run_id: str | None = None) -> None:
        """Reap dead workers only: after process teardown, or at exclusive operator start.

        List only the selected runs' writer folders: O(their files), not the lake.
        SQLite commits have no persistent claim: their transaction either landed or
        rolled back before this process acquired its write lock. A writer/run row's
        SQLite rowid owns its marks and survives until deletion finishes, so startup
        resumes them and concurrent reruns cannot finish each other's deletion.
        Keep writer mappings until all deletes finish, including a crash after the
        last unlink but before its completed mark.
        """
        if not self.path.exists():
            return
        with self._write() as connection:
            connection.execute(
                "UPDATE table_writers SET ended = 1"
                + ("" if run_id is None else " WHERE run = ?"),
                () if run_id is None else (run_id,),
            )
            writers = connection.execute(
                "SELECT table_id, writer_id, run, rowid FROM table_writers"
                + ("" if run_id is None else " WHERE run = ?"),
                () if run_id is None else (run_id,),
            ).fetchall()
        for table_id, writer_id, run, owner in writers:
            folder = self.table_folder(table_id) / "data" / writer_id
            parts: dict[int, list[Path]] = {}
            if folder.exists():
                for path in folder.iterdir():
                    # Also collect write_file's temporary files left by a killed upload.
                    seq = int(path.name.lstrip(".").split("-", 1)[0])
                    parts.setdefault(seq, []).append(path)
            with self._write() as connection:
                marked = connection.execute(
                    "SELECT seq FROM table_upload_seqs WHERE table_id = ? AND writer_id = ?",
                    (table_id, writer_id),
                ).fetchall()
            for (seq,) in marked:
                parts.setdefault(seq, [])
            for seq, paths in parts.items():
                self._reap_upload(table_id, writer_id, seq, paths, owner)
            with self._write() as connection:
                connection.execute(
                    "DELETE FROM table_writers WHERE table_id = ? AND writer_id = ? "
                    "AND run = ?",
                    (table_id, writer_id, run),
                )

    def _reap_upload(
        self, table_id: str, writer_id: str, seq: int, paths: Sequence[Path], owner: int
    ) -> None:
        with self._write() as connection:
            state = self._upload_state(connection, table_id, writer_id, seq)
            committed = (
                connection.execute(
                    "SELECT 1 FROM table_versions WHERE table_id = ? AND writer_id = ? "
                    "AND writer_seq = ?",
                    (table_id, writer_id, seq),
                ).fetchone()
                is not None
            )
            claimed = (
                connection.execute(
                    "SELECT 1 FROM table_writers WHERE table_id = ? AND writer_id = ? "
                    "AND ended = 0 LIMIT 1",
                    (table_id, writer_id),
                ).fetchone()
                is not None
            )
            outcome, state = reap_seq(
                state.model_copy(update={"committed": committed, "claimed": claimed}), owner
            )
            if outcome != "reaping":
                return
            self._save_upload(connection, table_id, writer_id, seq, state)
        for path in paths:
            path.unlink(missing_ok=True)
        with self._write() as connection:
            state = self._upload_state(connection, table_id, writer_id, seq).after_delete(owner)
            self._save_upload(connection, table_id, writer_id, seq, state)

    @staticmethod
    def _upload_state(
        connection: sqlite3.Connection, table_id: str, writer_id: str, seq: int
    ) -> SeqState:
        row = connection.execute(
            "SELECT state FROM table_upload_seqs WHERE table_id = ? AND writer_id = ? "
            "AND seq = ?",
            (table_id, writer_id, seq),
        ).fetchone()
        return SeqState() if row is None else SeqState.model_validate_json(row[0])

    @staticmethod
    def _save_upload(
        connection: sqlite3.Connection, table_id: str, writer_id: str, seq: int, state: SeqState
    ) -> None:
        if state.expired:
            connection.execute(
                "INSERT OR REPLACE INTO table_upload_seqs VALUES (?, ?, ?, ?)",
                (table_id, writer_id, seq, state.model_dump_json()),
            )
        else:
            connection.execute(
                "DELETE FROM table_upload_seqs WHERE table_id = ? AND writer_id = ? "
                "AND seq = ?",
                (table_id, writer_id, seq),
            )

    # Connections ---------------------------------------------------------------------

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection | None]:
        """A consistent read transaction; ``None`` when no catalog exists yet."""
        if not self.path.exists():
            yield None
            return
        with self._connection() as connection:
            connection.execute("BEGIN")
            try:
                yield connection
            finally:
                connection.execute("ROLLBACK")

    @contextmanager
    def _read_registered(self) -> Iterator[sqlite3.Connection]:
        """A read transaction on a catalog a run already registered a table in."""
        if not self.path.exists():
            raise TableNotFoundError(f"no table catalog at {self.path}")
        with self._connection() as connection:
            connection.execute("BEGIN")
            try:
                yield connection
            finally:
                connection.execute("ROLLBACK")

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            connection.execute("COMMIT")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        connection = sqlite3.connect(
            self.path, timeout=_BUSY_TIMEOUT_MS / 1000, isolation_level=None
        )
        try:
            connection.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = FULL")
            connection.execute("PRAGMA foreign_keys = ON")
            _migrate(connection)
            yield connection
        finally:
            connection.close()


_INFO_SELECT = (
    "SELECT t.name, t.id, t.schema_sha256, COALESCE((SELECT v.definition FROM table_versions v "
    "WHERE v.table_id = t.id AND v.definition IS NOT NULL ORDER BY v.version DESC LIMIT 1), "
    "t.definition), t.latest_version, t.rows, t.bytes, "
    "t.files, (SELECT COUNT(*) FROM table_holds h WHERE h.table_id = t.id), t.created_at, "
    "t.updated_at, t.append_only FROM tables t"
)


def _table_info(row: tuple[object, ...]) -> TableInfo:
    (
        name,
        table_id,
        digest,
        definition,
        latest,
        rows,
        size,
        files,
        holds,
        created,
        updated,
        append_only,
    ) = row
    if not isinstance(definition, str) or not isinstance(created, str):
        raise TypeError("catalog row has the wrong shape")
    if not isinstance(updated, str):
        raise TypeError("catalog row has the wrong shape")
    return TableInfo.model_validate(
        {
            "name": name,
            "table_id": table_id,
            "schema_sha256": digest,
            "columns": TableDefinition.model_validate_json(definition).columns,
            "latest_version": latest,
            "rows": rows,
            "bytes": size,
            "files": files,
            "holds": holds,
            "created_at": datetime.fromisoformat(created),
            "updated_at": datetime.fromisoformat(updated),
            "append_only": append_only,
        }
    )


def _delete_units(
    connection: sqlite3.Connection, table_name: str, above: tuple[str, int] | None
) -> None:
    """Delete a reset table's unit records: all, or those of one input above version N."""
    if above is None:
        connection.execute("DELETE FROM dataflow_units WHERE table_name = ?", (table_name,))
        return
    input_id, version = above
    prefix = f"{input_id}/"
    connection.execute(
        "DELETE FROM dataflow_units WHERE table_name = ? AND substr(commit_id, 1, ?) = ? "
        "AND CAST(substr(commit_id, ?) AS INTEGER) > ?",
        (table_name, len(prefix), prefix, len(prefix) + 1, version),
    )


def _definition_at(
    connection: sqlite3.Connection, table_id: str, version: int, registered: TableDefinition
) -> TableDefinition:
    """The definition at ``version``: the last replace that changed it, else ``registered``."""
    row = connection.execute(
        "SELECT definition FROM table_versions WHERE table_id = ? AND version <= ? "
        "AND definition IS NOT NULL ORDER BY version DESC LIMIT 1",
        (table_id, version),
    ).fetchone()
    return registered if row is None else TableDefinition.model_validate_json(row[0])


def _table_id(connection: sqlite3.Connection | None, name: str) -> str:
    row = (
        None
        if connection is None
        else connection.execute("SELECT id FROM tables WHERE name = ?", (name,)).fetchone()
    )
    if row is None:
        raise TableNotFoundError(f"no table named {name!r}")
    return row[0]


@cache
def iceberg_enabled() -> bool:
    """Whether the ``iceberg`` extra is installed: then every version gets Iceberg metadata.

    Looks the package up without importing it, so PyIceberg is imported only
    when it is installed.
    """
    return find_spec("pyiceberg") is not None


def _migrate(connection: sqlite3.Connection) -> None:
    (version,) = connection.execute("PRAGMA user_version").fetchone()
    if version == CATALOG_SCHEMA_VERSION:
        return
    connection.execute("BEGIN IMMEDIATE")
    try:
        (version,) = connection.execute("PRAGMA user_version").fetchone()
        if version == 0:
            for statement in _SCHEMA:
                connection.execute(statement)
            version = 1
        if version == 1:
            connection.execute(
                "CREATE TABLE table_writers (table_id TEXT NOT NULL REFERENCES tables(id) "
                "ON DELETE CASCADE, writer_id TEXT NOT NULL, run TEXT NOT NULL, "
                "ended INTEGER NOT NULL DEFAULT 0, "
                "PRIMARY KEY (table_id, writer_id, run))"
            )
            connection.execute("CREATE INDEX table_writers_by_run ON table_writers (run)")
            connection.execute(
                "CREATE TABLE table_upload_seqs (table_id TEXT NOT NULL REFERENCES tables(id) "
                "ON DELETE CASCADE, writer_id TEXT NOT NULL, seq INTEGER NOT NULL, "
                "state TEXT NOT NULL, PRIMARY KEY (table_id, writer_id, seq))"
            )
            version = 2
        if version == 2:
            # Data-flow tables (replaced, never append-only) and a replace's new schema.
            connection.execute(
                "ALTER TABLE tables ADD COLUMN append_only INTEGER NOT NULL DEFAULT 1"
            )
            connection.execute("ALTER TABLE table_versions ADD COLUMN definition TEXT")
            version = 3
        if version == 3:
            # Cleanup marks a replaced file it deleted; the partial index holds only
            # retired, undeleted files, so a sweep never scans a table's live files.
            connection.execute("ALTER TABLE table_files ADD COLUMN deleted_at TEXT")
            connection.execute(
                "CREATE INDEX table_files_retired ON table_files (table_id, retired_version) "
                "WHERE retired_version IS NOT NULL AND deleted_at IS NULL"
            )
            version = 4
        if version == 4:
            # on_commit data flows: which enabled data flows read each table (the
            # operator writes it), and the trigger rows a commit inserts in its own
            # transaction for the operator to drain.
            connection.execute(
                "CREATE TABLE dataflow_inputs (table_name TEXT NOT NULL, "
                "dataflow TEXT NOT NULL, PRIMARY KEY (table_name, dataflow)) WITHOUT ROWID"
            )
            connection.execute(
                "CREATE TABLE dataflow_triggers (id INTEGER PRIMARY KEY, "
                "dataflow TEXT NOT NULL, table_name TEXT NOT NULL, version INTEGER NOT NULL)"
            )
            version = 5
        if version == 5:
            # Streaming-table unit records: one per (table, input commit) attempted.
            # Absent and not in the position = pending; done = in the position.
            connection.execute(
                "CREATE TABLE dataflow_units (table_name TEXT NOT NULL, "
                "commit_id TEXT NOT NULL, state TEXT NOT NULL CHECK (state IN "
                "('started', 'failed', 'quarantined')), attempts INTEGER NOT NULL, "
                "error_type TEXT, error_message TEXT, last_run TEXT NOT NULL, "
                "updated_at TEXT NOT NULL, PRIMARY KEY (table_name, commit_id)) WITHOUT ROWID"
            )
            connection.execute(
                "CREATE INDEX dataflow_units_by_run ON dataflow_units (last_run)"
            )
            connection.execute(f"PRAGMA user_version = {CATALOG_SCHEMA_VERSION}")
        elif version != CATALOG_SCHEMA_VERSION:
            raise RuntimeError(
                f"table catalog schema version {version} is not supported "
                f"(this release reads version {CATALOG_SCHEMA_VERSION})"
            )
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    connection.execute("COMMIT")


def _size(path: Path) -> int:
    """Size of a file named by a record; 0 when it was never written."""
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def write_file(target: Path, data: bytes, *, replace: bool = False) -> None:
    """Write ``data`` to ``target`` durably: temporary file, fsync, then link or replace.

    Linking is create-only (an existing ``target`` raises ``FileExistsError``);
    ``replace`` overwrites it atomically.
    """
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = target.parent / f".{target.name}.{uuid4().hex}.tmp"
    try:
        with temporary.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if replace:
            os.replace(temporary, target)
        else:
            os.link(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
