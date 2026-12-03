"""The table catalog and holder in effect while a run's steps execute."""

from __future__ import annotations

import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ._errors import TableNotFoundError, TableScopeError
from ._host import TableCatalog
from ._models import RegisteredTable
from ._schema import columns_of, encode_schema

if TYPE_CHECKING:
    from ._table import Table, TableRef


@dataclass(frozen=True)
class TableScope:
    """Where a run's table reads and writes go, and who holds the versions it reads.

    ``holder`` is the root run of the run's rerun chain (the run itself when it is
    not a rerun), or the machine instance's run for a state entry's runs, so a run
    and its reruns read the same versions. ``entry`` is the machine state entry
    whose runs these are, if any; it keeps writers of different entries apart.
    ``catalog`` is the host's: ``LocalTableCatalog`` on the local operator.
    ``owners`` maps each data-flow table to its data flow: only that data flow's
    refresh writes it, so appends and writers on it raise ``TableOwnedError``.
    """

    catalog: TableCatalog
    holder: str
    run_id: str
    entry: int | None = None
    owners: Mapping[str, str] = field(default_factory=dict)
    _registered: dict[str, RegisteredTable] = field(
        default_factory=dict, compare=False, repr=False
    )
    _lock: threading.Lock = field(default_factory=threading.Lock, compare=False, repr=False)

    def registered(self, table: Table | TableRef) -> RegisteredTable:
        """``table`` in the catalog, registered at version 0 on first use.

        A ``TableRef`` (a data-flow table read by name) is never registered here:
        its data flow's first refresh creates it.
        """
        with self._lock:
            known = self._registered.get(table.name)
        if table.schema_sha256 is None:
            if known is not None:
                return known
            try:
                info = self.catalog.table(table.name)
            except TableNotFoundError:
                raise TableNotFoundError(
                    f"table {table.name!r} has no version yet: its data flow has not "
                    "refreshed it"
                ) from None
            found = RegisteredTable(info.table_id, info.name, info.schema_sha256)
            with self._lock:
                self._registered[table.name] = found
            return found
        if known is not None and known.schema_sha256 == table.schema_sha256:
            return known
        schema = table.arrow_schema
        registered = self.catalog.register(
            table.name,
            table.schema_sha256,
            columns_of(schema),
            encode_schema(schema),
            table.delta_schema,
        )
        with self._lock:
            self._registered[table.name] = registered
        return registered


_TABLE_SCOPE: ContextVar[TableScope | None] = ContextVar("avalanche_table_scope", default=None)


@contextmanager
def table_scope(scope: TableScope) -> Iterator[TableScope]:
    """Open ``scope`` for the code run inside it (the local run worker, around a run)."""
    token = _TABLE_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _TABLE_SCOPE.reset(token)


def current_table_scope() -> TableScope | None:
    return _TABLE_SCOPE.get()


def require_table_scope() -> TableScope:
    scope = _TABLE_SCOPE.get()
    if scope is None:
        raise TableScopeError(
            "named tables are read and written inside a run's steps, on the local "
            "operator (`ava operator` / `ava dev`) or a hosted runtime; no table "
            "catalog is open here"
        )
    return scope
