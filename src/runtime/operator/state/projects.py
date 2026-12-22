"""The project of runs and schedules stored before rows recorded one.

A database does not know which folders are projects, so the schema migration leaves
these rows without a project and an operator start, which knows its scan, fills them in.
"""

from __future__ import annotations

import sqlite3


def flows_without_project(connection: sqlite3.Connection) -> tuple[str, ...]:
    """Workflow IDs of the stored runs and schedules that record no project."""
    return tuple(
        row[0]
        for row in connection.execute(
            "SELECT workflow_id FROM runs WHERE project = '' "
            "UNION SELECT workflow_id FROM schedules WHERE project = ''"
        )
    )


def assign_project(connection: sqlite3.Connection, workflow_id: str, project: str) -> None:
    """Record the project of a workflow's runs and schedule that have none."""
    for table in ("runs", "schedules"):
        connection.execute(
            f"UPDATE {table} SET project = ? WHERE workflow_id = ? AND project = ''",
            (project, workflow_id),
        )
