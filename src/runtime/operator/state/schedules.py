"""Adapter for ``schedules``: each workflow schedule's enabled state, input and last run.

Rows are keyed by canonical workflow ID, never by cron expression, so a schedule
whose cron changes in source keeps its state, and a row whose workflow is no
longer discovered stays until the workflow comes back.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError

from avalanche.file import File

from ..models import ScheduleInputAdapter
from .errors import StateRowError
from .rows import json_column, row_model
from .schedule_input_files import (
    ScheduleInputFile,
    ScheduleInputFileFolder,
    ScheduleInputFiles,
)
from .store import OperatorStateStore

_TABLE = "schedules"


@dataclass(frozen=True)
class PersistedSchedule:
    """One workflow's stored schedule state.

    ``enabled`` is None until someone turns the schedule on or off, so the
    operator's startup default applies. ``input`` is None while runs use the
    workflow's defaults. ``input_files`` are the uploaded files the input refers
    to, kept in the schedule input folder next to the database.
    """

    workflow_id: str
    project: str
    enabled: bool | None
    enabled_minute: float | None
    input: dict[str, JsonValue] | None
    input_files: tuple[ScheduleInputFile, ...]
    last_triggered: float | None


class _ScheduleRow(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    workflow_id: str
    project: str
    enabled: Literal[0, 1] | None
    enabled_minute: float | None
    input_json: str | None
    input_files_json: str
    last_triggered: float | None


class SchedulesTable:
    """Read and write ``schedules`` rows inside a store transaction."""

    @staticmethod
    def read_all(connection: sqlite3.Connection) -> tuple[PersistedSchedule, ...]:
        rows = connection.execute(
            "SELECT workflow_id, project, enabled, enabled_minute, input_json, "
            "input_files_json, last_triggered "
            f"FROM {_TABLE} ORDER BY workflow_id"
        ).fetchall()
        return tuple(_schedule(row_model(_ScheduleRow, row, table=_TABLE)) for row in rows)

    @staticmethod
    def read(connection: sqlite3.Connection, workflow_id: str) -> PersistedSchedule | None:
        row = connection.execute(
            "SELECT workflow_id, project, enabled, enabled_minute, input_json, "
            "input_files_json, last_triggered "
            f"FROM {_TABLE} WHERE workflow_id = ?",
            (workflow_id,),
        ).fetchone()
        return None if row is None else _schedule(row_model(_ScheduleRow, row, table=_TABLE))

    @staticmethod
    def delete_all(connection: sqlite3.Connection) -> int:
        """Forget every schedule's state and input; return how many there were."""
        return connection.execute(f"DELETE FROM {_TABLE}").rowcount

    @staticmethod
    def write_enabled(
        connection: sqlite3.Connection,
        workflow_id: str,
        enabled: bool,
        *,
        project: str,
        enabled_minute: float | None,
    ) -> None:
        """Store an on or off choice; ``enabled_minute`` None keeps the stored minute."""
        connection.execute(
            f"INSERT INTO {_TABLE} (workflow_id, project, enabled, enabled_minute, "
            "input_files_json) VALUES (?, ?, ?, ?, ?) ON CONFLICT (workflow_id) DO UPDATE "
            "SET project = excluded.project, enabled = excluded.enabled, "
            "enabled_minute = COALESCE(excluded.enabled_minute, enabled_minute)",
            (workflow_id, project, int(enabled), enabled_minute, _NO_FILES),
        )

    @staticmethod
    def write_input(
        connection: sqlite3.Connection,
        workflow_id: str,
        *,
        project: str,
        enabled: bool,
        enabled_minute: float | None,
        run_input: dict[str, JsonValue],
        input_files: tuple[ScheduleInputFile, ...],
    ) -> None:
        """Store a choice with new input; ``enabled_minute`` None keeps the stored minute."""
        connection.execute(
            f"INSERT INTO {_TABLE} (workflow_id, project, enabled, enabled_minute, "
            "input_json, input_files_json) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (workflow_id) DO UPDATE "
            "SET project = excluded.project, enabled = excluded.enabled, "
            "enabled_minute = COALESCE(excluded.enabled_minute, enabled_minute), "
            "input_json = excluded.input_json, input_files_json = excluded.input_files_json",
            (
                workflow_id,
                project,
                int(enabled),
                enabled_minute,
                ScheduleInputAdapter.dump_json(run_input).decode(),
                ScheduleInputFiles(files=input_files).model_dump_json(),
            ),
        )

    @staticmethod
    def move(
        connection: sqlite3.Connection, workflow_id: str, new_id: str, *, project: str
    ) -> None:
        """Give a stored schedule, whole, to the ID its flow has now."""
        connection.execute(
            f"UPDATE {_TABLE} SET workflow_id = ?, project = ? WHERE workflow_id = ?",
            (new_id, project, workflow_id),
        )

    @staticmethod
    def write_last_triggered(
        connection: sqlite3.Connection,
        workflow_id: str,
        last_triggered: float,
        *,
        project: str,
    ) -> None:
        connection.execute(
            f"INSERT INTO {_TABLE} (workflow_id, project, input_files_json, last_triggered) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (workflow_id) DO UPDATE SET "
            "project = excluded.project, last_triggered = excluded.last_triggered",
            (workflow_id, project, _NO_FILES, last_triggered),
        )


_NO_FILES = ScheduleInputFiles(files=()).model_dump_json()


def _schedule(row: _ScheduleRow) -> PersistedSchedule:
    run_input = None
    if row.input_json is not None:
        try:
            run_input = ScheduleInputAdapter.validate_json(row.input_json)
        except ValidationError as exc:
            raise StateRowError(
                f"Invalid JSON in operator state column {_TABLE}.input_json: {exc}"
            ) from exc
    files = json_column(
        ScheduleInputFiles, row.input_files_json, table=_TABLE, column="input_files_json"
    )
    return PersistedSchedule(
        workflow_id=row.workflow_id,
        project=row.project,
        enabled=None if row.enabled is None else row.enabled == 1,
        enabled_minute=row.enabled_minute,
        input=run_input,
        input_files=files.files,
        last_triggered=row.last_triggered,
    )


class ScheduleState:
    """Keep schedule state in the store and the files schedule inputs use in their folder.

    The scheduler calls these methods while holding its own locks; the store lock
    is always taken last. ``project_of`` names the project of a workflow in the
    current catalog, recorded with every change.
    """

    def __init__(
        self,
        store: OperatorStateStore,
        files: ScheduleInputFileFolder,
        project_of: Callable[[str], str],
    ) -> None:
        self._store = store
        self._files = files
        self._project_of = project_of

    @property
    def files(self) -> ScheduleInputFileFolder:
        return self._files

    def load(self) -> tuple[PersistedSchedule, ...]:
        """Read every stored schedule and register its input files for this host again."""
        with self._store.transaction() as connection:
            schedules = SchedulesTable.read_all(connection)
        for schedule in schedules:
            for input_file in schedule.input_files:
                self._files.restore(schedule.workflow_id, input_file)
        return schedules

    def save_enabled(
        self, workflow_id: str, enabled: bool, *, enabled_minute: float | None
    ) -> None:
        """Store an on or off choice, keeping the schedule's input.

        ``enabled_minute`` is the minute an off schedule is turned on in, else None.
        """
        project = self._project_of(workflow_id)
        with self._store.transaction() as connection:
            SchedulesTable.write_enabled(
                connection,
                workflow_id,
                enabled,
                project=project,
                enabled_minute=enabled_minute,
            )

    def turn_off_stored(self, workflow_id: str) -> PersistedSchedule | None:
        """Turn off a stored schedule whose flow is not in the catalog, if there is one."""
        with self._store.transaction() as connection:
            stored = SchedulesTable.read(connection, workflow_id)
            if stored is not None:
                SchedulesTable.write_enabled(
                    connection,
                    workflow_id,
                    False,
                    project=stored.project,
                    enabled_minute=None,
                )
        return stored

    def save_input(
        self,
        workflow_id: str,
        *,
        enabled: bool,
        enabled_minute: float | None,
        run_input: dict[str, JsonValue],
        input_files: tuple[ScheduleInputFile, ...],
    ) -> None:
        """Replace the schedule's input; files the new input no longer uses are retired.

        ``input_files`` are the files just copied for this input. Files the previous
        input owned stay when the new input still refers to them, as when a client
        sends the stored input back with one field changed. Any other file the input
        refers to would not outlive its owner, so it is refused with
        :class:`ScheduleInputFileError`.
        """
        referenced = _file_directories(run_input)
        project = self._project_of(workflow_id)
        with self._store.transaction() as connection:
            previous = SchedulesTable.read(connection, workflow_id)
            previous_files = () if previous is None else previous.input_files
            owned = {item.directory_reference for item in (*previous_files, *input_files)}
            foreign = referenced - owned
            if foreign:
                raise ScheduleInputFileError(
                    "Schedule input refers to files this schedule does not keep: "
                    f"{', '.join(sorted(foreign))}. Attach them as input_files instead."
                )
            kept = tuple(
                item for item in previous_files if item.directory_reference in referenced
            )
            SchedulesTable.write_input(
                connection,
                workflow_id,
                project=project,
                enabled=enabled,
                enabled_minute=enabled_minute,
                run_input=run_input,
                input_files=(*kept, *input_files),
            )
        # A run started with the old input may still read these files, so they are
        # removed only once the operator has stopped its runs.
        self._files.retire(item for item in previous_files if item not in kept)

    def save_last_triggered(self, workflow_id: str, last_triggered: float) -> None:
        """Store the minute a schedule last started a run."""
        project = self._project_of(workflow_id)
        with self._store.transaction() as connection:
            SchedulesTable.write_last_triggered(
                connection, workflow_id, last_triggered, project=project
            )


class ScheduleInputFileError(ValueError):
    """Schedule input refers to a file the schedule cannot keep."""


def _file_directories(value: JsonValue) -> set[str]:
    """Directory references of every ``ava.File`` wire value inside schedule input.

    An ``ava.File`` wire value carries ``kind: "file"`` and a ``version``, the same
    tag workflow results use, and must be a valid file reference. Other objects,
    such as workflow input with its own ``kind`` and ``path`` fields, are ordinary
    input.
    """
    if isinstance(value, list):
        return {reference for item in value for reference in _file_directories(item)}
    if not isinstance(value, dict):
        return set()
    if value.get("kind") == "file" and "version" in value:
        try:
            return {File.model_validate(value).ref.directory}
        except ValidationError as exc:
            raise ScheduleInputFileError(
                f"Schedule input holds an invalid ava.File value: {exc}"
            ) from exc
    return {reference for item in value.values() for reference in _file_directories(item)}
