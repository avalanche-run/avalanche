"""The catalog a run's tables talk to: the one seam each host fills.

``Table``, ``TableWriter`` and ``TableRead`` hold every table rule (names,
schemas, writer identity, resume, holds, read shapes) and reach storage only
through this protocol. The local operator plugs in ``LocalTableCatalog``
(SQLite beside ``state.db``); a hosted runtime plugs in its own client when it
opens the run's ``TableScope``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from ._models import (
    CommitFile,
    CommitWriter,
    RegisteredTable,
    TableColumn,
    TableVersion,
    WriterCommit,
)

TABLE_LIMIT_PER_ORG = 100
"""Default number of named tables an org may hold on a host that caps them."""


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
    ) -> RegisteredTable:
        """The table named ``name``, registered now at version 0 if it is new.

        ``arrow_schema`` is the base64 Arrow IPC schema reads return;
        ``delta_schema`` the Delta Lake ``schemaString`` version 0's log entry
        carries (``_schema.delta_layout``).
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

    def hold(self, holder: str, table_id: str, run_id: str, version: int | None) -> int:
        """The version ``holder`` reads: its pin (taken now at the latest) or ``version``."""
        ...

    def version_of(self, table_id: str, version: int) -> TableVersion:
        """Row counts of one existing version."""
        ...

    def read_id(self, table_id: str, version: int, annotation: object = None) -> object:
        """Version ``version`` of a table by id, in the shape ``annotation`` asks."""
        ...
