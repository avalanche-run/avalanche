"""Data-flow refreshes on the local operator: one at a time, with at most one follow-up.

Each data flow has one ``dataflows`` row holding its ``RefreshState``. The
transitions are Avalanche's shared rule (``avalanche._dataflow_state``), which Delta
uses too; this module only stores the row and writes a transition when the
generation is still the one it read (compare-and-swap).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from avalanche._dataflow import DataflowSpec, RefreshRunningError
from avalanche._dataflow_state import (
    RefreshAnswer,
    RefreshState,
    RefreshTrigger,
    ended,
    follow_up_backoff,
    triggered,
)

from .state.store import OperatorStateStore

logger = logging.getLogger(__name__)

__all__ = [
    "DataflowRefreshes",
    "DataflowState",
    "RefreshAnswer",
    "RefreshRecord",
    "RefreshTrigger",
    "table_owners",
]


def _new_run(_generation: int) -> str:
    return f"run_{uuid4().hex[:8]}"


def table_owners(spec_jsons: Iterable[str]) -> dict[str, str]:
    """Each data-flow table and the data flow that computes it (from discovery)."""
    return {
        entry.name: spec.name
        for spec in map(DataflowSpec.model_validate_json, spec_jsons)
        for entry in spec.tables
    }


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


class DataflowRefreshes:
    """The refresh state of every data flow, kept in the operator's ``state.db``.

    ``start(name, run_id, trigger, full, cause)`` starts the refresh run (``cause`` is
    the input table and version of a ``commit`` trigger); ``release(run_id)``
    releases the table versions a finished refresh held; ``left_pending(name,
    run_id)`` says a successful refresh left streaming input commits (past the
    per-refresh cap) and needs its automatic follow-up.
    """

    def __init__(
        self,
        store: OperatorStateStore,
        start: Callable[[str, str, RefreshTrigger, bool, tuple[str, int] | None], None],
        release: Callable[[str], None],
        left_pending: Callable[[str, str], bool] = lambda _name, _run: False,
        failed_attempts: Callable[[str], int | None] = lambda _run: None,
        first_backoff_seconds: float = 60.0,
    ) -> None:
        self._store = store
        self._failed_attempts = failed_attempts
        self._first_backoff = first_backoff_seconds
        self._left_pending = left_pending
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
            state = self._read(name)
            after, answer = triggered(state, _new_run, full=full)
            if self._swap(name, state.generation, after):
                if not answer.queued_follow_up:
                    self._launch(name, answer.run_id, trigger, full, cause)
                return answer

    def claim(self, name: str) -> str:
        """Mark ``name`` busy for an operation that needs it idle (a reset); its id.

        Raises ``RefreshRunningError`` while a refresh runs. Triggers during the claim
        queue one follow-up, which ``ended(claim)`` starts, as after a refresh.
        """
        claim = f"reset_{uuid4().hex[:8]}"
        while True:
            state = self._read(name)
            if state.running is not None:
                raise RefreshRunningError(
                    f"data flow {name!r} is refreshing ({state.running}); try again when "
                    "the refresh ends"
                )
            after, _ = triggered(state, lambda _generation: claim)
            if self._swap(name, state.generation, after):
                return claim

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
        attempts = self._failed_attempts(run_id)  # one indexed query per refresh
        while True:
            state = self._read(name)
            change = ended(state, run_id, _new_run)
            if change is None:
                return
            after, follow_up = change
            if follow_up is None and attempts is not None:
                wait = timedelta(seconds=follow_up_backoff(attempts, self._first_backoff))
                after = after.model_copy(
                    update={"follow_up_not_before": datetime.now(UTC) + wait}
                )
            if self._swap(name, state.generation, after):
                if follow_up is not None:
                    self._launch(name, follow_up, "follow_up", False, None)
                elif self._left_pending(name, run_id):
                    self.trigger(name, "follow_up")
                return

    def start_due_follow_ups(self) -> None:
        """Start each backed-off follow-up whose time has come (the scheduler's tick)."""
        with self._store.transaction() as connection:
            due = [
                row[0]
                for row in connection.execute(
                    "SELECT name FROM dataflows WHERE running IS NULL "
                    "AND follow_up_not_before <= ?",
                    (datetime.now(UTC).timestamp(),),
                )
            ]
        for name in due:
            logger.info("Starting the backed-off follow-up of data flow %s", name)
            self.trigger(name, "follow_up")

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

    def _read(self, name: str) -> RefreshState:
        with self._store.transaction() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO dataflows (name, running, follow_up, generation) "
                "VALUES (?, NULL, 0, 0)",
                (name,),
            )
            running, follow_up, generation, not_before = connection.execute(
                "SELECT running, follow_up, generation, follow_up_not_before FROM dataflows "
                "WHERE name = ?",
                (name,),
            ).fetchone()
        return RefreshState(
            running=running,
            follow_up=bool(follow_up),
            generation=generation,
            follow_up_not_before=None
            if not_before is None
            else datetime.fromtimestamp(not_before, UTC),
        )

    def _swap(self, name: str, generation: int, after: RefreshState) -> bool:
        """Write ``after`` if the row's generation is still ``generation``."""
        with self._store.transaction() as connection:
            return (
                connection.execute(
                    "UPDATE dataflows SET running = ?, follow_up = ?, generation = ?, "
                    "follow_up_not_before = ? WHERE name = ? AND generation = ?",
                    (
                        after.running,
                        int(after.follow_up),
                        after.generation,
                        None
                        if after.follow_up_not_before is None
                        else after.follow_up_not_before.timestamp(),
                        name,
                        generation,
                    ),
                ).rowcount
                == 1
            )
