"""Typed errors of named tables."""

from __future__ import annotations

from typing import Literal


class TableError(Exception):
    """Base of every named-table error."""


class TableNameError(TableError, ValueError):
    """A table name that is not dotted lowercase words."""


class TableNotFoundError(TableError, LookupError):
    """The catalog has no table of that name (never registered, or dropped)."""


class TableVersionNotFoundError(TableError, LookupError):
    """A version above the table's latest."""


class TableSchemaError(TableError, TypeError):
    """Rows, or a declaration, that do not match the table's schema."""


class TableHeldError(TableError):
    """A table cannot be dropped while runs hold versions of it."""

    def __init__(self, message: str, holders: tuple[str, ...]) -> None:
        super().__init__(message)
        self.holders = holders


class TableWriterResumeError(TableError):
    """The seqs an earlier attempt committed do not fit this writer's blocks."""


class SeqCommittedError(TableError):
    """A commit for a (writer, seq) that is already committed."""


class ParentMovedError(TableError):
    """A replace commit whose parent is no longer the table's latest version.

    Replaced tables have one writer, so a replace never retries on a newer parent.
    """


class AlreadyConsumedError(TableError):
    """A streaming-table unit for an input commit the table's position already has done.

    Racing units for one input commit leave exactly one commit; the others get this.
    """


class NotQuarantinedError(TableError, LookupError):
    """A force-retry of an input version the streaming table has not quarantined."""


class TableOwnedError(TableError):
    """An append or writer on a data-flow table: only its data flow's refresh writes it."""

    def __init__(self, table: str, dataflow: str) -> None:
        super().__init__(
            f"table {table!r} is computed by data flow {dataflow!r}; only its refresh "
            "writes it (read it with .read(), or write another table)"
        )
        self.table = table
        self.dataflow = dataflow


class TableScopeError(TableError, RuntimeError):
    """Tables used outside a run on the local operator."""


class StorageLimitError(Exception):
    """An org storage limit refused the write: ``limit`` is ``"storage"`` or ``"tables"``.

    Hosted runtimes raise it at the org's cap (1 TB stored, 100 tables, both
    raised on request); the local operator has no caps.
    """

    def __init__(self, message: str, limit: Literal["storage", "tables"]) -> None:
        super().__init__(message)
        self.limit = limit
