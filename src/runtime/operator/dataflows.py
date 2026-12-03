"""Data-flow refreshes on the local operator: one at a time, with at most one follow-up.

Each data flow has one ``dataflows`` row: the refresh running now, whether another
refresh follows it, and a generation. Every change reads the row, then writes it
only if the generation is still the one it read (compare-and-swap), so any number
of triggers during one refresh queue exactly one follow-up, and a trigger racing
the end of a refresh is never lost. The refresh run is started only after the
write that names it as running succeeded.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

from avalanche._dataflow import DataflowSpec

from .state.store import OperatorStateStore

logger = logging.getLogger(__name__)

type RefreshTrigger = Literal["schedule", "commit", "manual", "follow_up"]


def table_owners(spec_jsons: Iterable[str]) -> dict[str, str]:
    """Each data-flow table and the data flow that computes it (from discovery)."""
    return {
        entry.name: spec.name
        for spec in map(DataflowSpec.model_validate_json, spec_jsons)
        for entry in spec.tables
    }


@dataclass(frozen=True)
class RefreshAnswer:
    """What a trigger did: started ``run_id``, or queued a follow-up of ``run_id``."""

    run_id: str
    queued_follow_up: bool


@dataclass(frozen=True)
class RefreshRecord:
    """One past or running refresh of a data flow."""

    run_id: str
    trigger: RefreshTrigger
    status: str
    full: bool
    trigger_table: str | None
    trigger_version: int | None


@dataclass(frozen=True)
class DataflowState:
    """A data flow's refresh state and its last refreshes, newest first."""

    running: str | None
    follow_up: bool
    refreshes: tuple[RefreshRecord, ...]


@dataclass(frozen=True)
class _Row:
    running: str | None
    follow_up: bool
    generation: int


class DataflowRefreshes:
    """The refresh state of every data flow, kept in the operator's ``state.db``.

    ``start(name, run_id, trigger, full, cause)`` starts the refresh run (``cause`` is
    the input table and version of a ``commit`` trigger); ``release(run_id)``
    releases the table versions a finished refresh held.
    """

    def __init__(
        self,
        store: OperatorStateStore,
        start: Callable[[str, str, RefreshTrigger, bool, tuple[str, int] | None], None],
        release: Callable[[str], None],
    ) -> None:
        self._store = store
        self._start = start
        self._release = release

    def trigger(
        self,
        name: str,
        trigger: RefreshTrigger,
        *,
        full: bool = False,
        cause: tuple[str, int] | None = None,
    ) -> RefreshAnswer:
        """Start a refresh of ``name``, or queue one follow-up if one is running."""
        while True:
            row = self._read(name)
            if row.running is not None:
                if self._swap(name, row.generation, row.running, follow_up=True):
                    return RefreshAnswer(row.running, queued_follow_up=True)
                continue
            run_id = f"run_{uuid4().hex[:8]}"
            if self._swap(name, row.generation, run_id, follow_up=False):
                self._launch(name, run_id, trigger, full, cause)
                return RefreshAnswer(run_id, queued_follow_up=False)

    def ended(self, run_id: str) -> None:
        """``run_id`` ended: release its holds, clear it and start the follow-up, if any."""
        with self._store.transaction() as connection:
            row = connection.execute(
                "SELECT name FROM dataflows WHERE running = ?", (run_id,)
            ).fetchone()
        if row is None:
            return
        name = row[0]
        self._release(run_id)
        while True:
            state = self._read(name)
            if state.running != run_id:
                return
            follow_up = f"run_{uuid4().hex[:8]}" if state.follow_up else None
            if self._swap(name, state.generation, follow_up, follow_up=False):
                if follow_up is not None:
                    self._launch(name, follow_up, "follow_up", False, None)
                return

    def repair(self, has_ended: Callable[[str], bool]) -> None:
        """At startup: clear a ``running`` refresh that has ended; start its follow-up."""
        with self._store.transaction() as connection:
            running = [
                row[0]
                for row in connection.execute(
                    "SELECT running FROM dataflows WHERE running IS NOT NULL"
                )
            ]
        for run_id in running:
            if has_ended(run_id):
                logger.info("Repairing data-flow state left by refresh %s", run_id)
                self.ended(run_id)

    def state(self, name: str, *, last: int = 10) -> DataflowState:
        """The refresh running now, the queued follow-up and the last refreshes."""
        with self._store.transaction() as connection:
            row = connection.execute(
                "SELECT running, follow_up FROM dataflows WHERE name = ?", (name,)
            ).fetchone()
            records = connection.execute(
                "SELECT d.run_id, d.trigger, r.status, d.full_refresh, d.trigger_table, "
                "d.trigger_version FROM dataflow_refreshes d JOIN runs r USING (run_id) "
                "WHERE d.dataflow = ? ORDER BY d.rowid DESC LIMIT ?",
                (name, last),
            ).fetchall()
        return DataflowState(
            running=None if row is None else row[0],
            follow_up=False if row is None else bool(row[1]),
            refreshes=tuple(
                RefreshRecord(run_id, trigger, status, bool(full), table, version)
                for run_id, trigger, status, full, table, version in records
            ),
        )

    def _launch(
        self,
        name: str,
        run_id: str,
        trigger: RefreshTrigger,
        full: bool,
        cause: tuple[str, int] | None,
    ) -> None:
        try:
            self._start(name, run_id, trigger, full, cause)
        except BaseException:
            # The run never existed: free the data flow for the next trigger.
            self.ended(run_id)
            raise

    def _read(self, name: str) -> _Row:
        with self._store.transaction() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO dataflows (name, running, follow_up, generation) "
                "VALUES (?, NULL, 0, 0)",
                (name,),
            )
            running, follow_up, generation = connection.execute(
                "SELECT running, follow_up, generation FROM dataflows WHERE name = ?", (name,)
            ).fetchone()
        return _Row(running, bool(follow_up), generation)

    def _swap(
        self, name: str, generation: int, running: str | None, *, follow_up: bool
    ) -> bool:
        """Write the row if its generation is still ``generation``; bump it."""
        with self._store.transaction() as connection:
            return (
                connection.execute(
                    "UPDATE dataflows SET running = ?, follow_up = ?, "
                    "generation = generation + 1 WHERE name = ? AND generation = ?",
                    (running, int(follow_up), name, generation),
                ).rowcount
                == 1
            )
