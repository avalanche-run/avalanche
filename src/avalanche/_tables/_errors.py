"""Typed errors of named tables."""

from __future__ import annotations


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


class TableScopeError(TableError, RuntimeError):
    """Tables used outside a run on the local operator."""
