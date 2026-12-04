"""The catalog a run's tables talk to: the one seam each host fills.

``Table``, ``TableWriter`` and ``TableRead`` hold every table rule (names,
schemas, writer identity, resume, holds, read shapes) and reach storage only
through this protocol. The local operator plugs in ``LocalTableCatalog``
(SQLite beside ``state.db``); a hosted runtime plugs in its own client when it
opens the run's ``TableScope``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol

from pydantic import JsonValue

from ._models import (
    CommitFile,
    CommitWriter,
    ControlOp,
    RegisteredTable,
    TableColumn,
    TableLayout,
    TableVersion,
    WriterCommit,
)
from ._position import StreamPosition

TABLE_LIMIT_PER_ORG = 100
"""Default number of named tables an org may hold on a host that caps them."""


class TableHead(Protocol):
    """What a step needs of a table found by name: its id, schema and latest version."""

    @property
    def name(self) -> str: ...
    @property
    def table_id(self) -> str: ...
    @property
    def schema_sha256(self) -> str: ...
    @property
    def latest_version(self) -> int: ...


class TableCatalog(Protocol):
    """What a run needs from a host's table catalog.

    Every call is synchronous: step code calls ``append``/``write``/``read``
    without awaiting. Errors are the typed ``TableError`` subclasses (and
    ``StorageLimitError`` where a host caps tables).
    """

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
        """The table named ``name``, registered now at version 0 if it is new.

        ``append_only=False`` registers a data-flow table, which replace commits
        rewrite (its log has no ``delta.appendOnly``).

        ``arrow_schema`` is the base64 Arrow IPC schema reads return;
        ``delta_schema`` the Delta Lake ``schemaString`` version 0's log entry
        carries (``_schema.delta_layout``).
        """
        ...

    def table(self, name: str) -> TableHead:
        """The table named ``name`` at its latest version (``TableNotFoundError``).

        Data-flow tables are looked up by name: their schema is each version's own.
        """
        ...

    def writer_commits(self, table_id: str, writer_id: str) -> tuple[WriterCommit, ...]:
        """The seqs ``writer_id`` committed to the table, in seq order."""
        ...

    def put_data(self, table_id: str, key: str, content: bytes) -> None:
        """Store one data file durably before the commit that lists it.

        ``key`` is relative to the table (``data/{writer}/{seq}-{part}.parquet``).
        Only a killed attempt of the same writer can have left that key
        uncommitted, so a host may replace it.
        """
        ...

    def commit_append(
        self, table_id: str, files: Sequence[CommitFile], writer: CommitWriter
    ) -> TableVersion:
        """Commit ``files`` (already stored) as the table's next version.

        A (writer, seq) already committed raises ``SeqCommittedError``, unless
        it is this very write (same files), which returns its version.
        """
        ...

    def commit_replace(
        self,
        table_id: str,
        parent: int,
        files: Sequence[CommitFile],
        consumes: Mapping[str, int],
        writer: CommitWriter,
        schema: TableLayout | None = None,
    ) -> TableVersion:
        """Commit ``files`` (already stored) as the table's whole next version.

        The commit retires every live file of ``parent``. It never retries on a
        newer parent: if ``parent`` is not the latest version it raises
        ``ParentMovedError``, unless this very write (same writer, seq and
        files) is already committed, which returns its version. ``consumes``
        records the input versions the files were computed from. ``schema``
        (``None`` keeps the parent's) gives the files' schema; when it differs
        from the parent's, the commit changes the table's schema from this
        version on, and earlier versions keep theirs.
        """
        ...

    def commit_unit(
        self,
        table_id: str,
        parent: int,
        files: Sequence[CommitFile],
        consumes: Mapping[str, int],
        position: Mapping[str, JsonValue] | None,
        writer: CommitWriter,
    ) -> TableVersion:
        """Append a streaming-table unit's ``files`` (already stored) with its position.

        A reader unit consumes one input commit: the host re-reads the latest
        position under the commit and raises ``AlreadyConsumedError`` (after
        deleting the unit's own uploaded files) when the input is done, else
        rebases onto a moved parent. A source unit stores ``position`` on
        ``parent``. A lost reply's retry gets its own version back.
        """
        ...

    def commit_control(
        self,
        table_id: str,
        parent: int,
        op: ControlOp,
        position: Mapping[str, JsonValue],
        writer: CommitWriter,
    ) -> TableVersion:
        """Commit a position change without files on ``parent`` (the latest version)."""
        ...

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
        """Commit ``reset`` to ``position`` on ``parent``; ``retire_all`` removes live files.

        The table's unit records above the reset point go with it (``above`` =
        input id and N, or ``None`` for all).
        """
        ...

    def hold(self, holder: str, table_id: str, run_id: str, version: int | None) -> int:
        """The version ``holder`` reads: its pin (taken now at the latest) or ``version``."""
        ...

    def version_of(self, table_id: str, version: int) -> TableVersion:
        """Row counts of one existing version."""
        ...

    def read_id(self, table_id: str, version: int, annotation: object = None) -> object:
        """Version ``version`` of a table by id, in the shape ``annotation`` asks."""
        ...

    def position_of(self, table_id: str, version: int) -> StreamPosition:
        """The streaming position commit ``version`` stores; one commit-record read."""
        ...

    def read_added(self, table_id: str, version: int, annotation: object = None) -> object:
        """Only the rows commit ``version`` added (a streaming reader's input commit)."""
        ...

    def unit_started(self, table_name: str, commit_id: str, run: str) -> int:
        """Record a streaming unit's attempt before its code runs (create-only first)."""
        ...

    def unit_ended(
        self, table_name: str, commit_id: str, state: str, error: BaseException
    ) -> None:
        """Mark a streaming unit ``failed`` or ``quarantined`` with its error."""
        ...

    def consumes_of(self, table_id: str, version: int) -> dict[str, int]:
        """The input versions recorded by the commit of ``version`` (one record read)."""
        ...
