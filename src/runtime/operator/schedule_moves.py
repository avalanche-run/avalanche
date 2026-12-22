"""Keep a stored schedule with its flow when the flow's ID changes between starts.

An ID names the flow's file relative to the scanned folder, so adding a project file or
moving the flow file gives the same flow another ID.
"""

from __future__ import annotations

import logging
import shlex
import sqlite3
from collections.abc import Mapping
from pathlib import Path

from avalanche.flow_names import FlowNameError, flow_name

from .discovery import ConfiguredRoot, stored_flow_files
from .models import WorkflowDescriptor, WorkflowInfo
from .state.schedules import PersistedSchedule, SchedulesTable

logger = logging.getLogger(__name__)


def move_stored_schedules(
    connection: sqlite3.Connection,
    flows: Mapping[str, WorkflowDescriptor],
    roots: tuple[ConfiguredRoot, ...],
    paths: list[str],
    launch_folder: Path | None,
) -> None:
    """Move each schedule whose ID is gone to its flow's present ID.

    The flow is the same function in the same file, else the one flow of the same
    project and flow name. A flow with a stored schedule of its own keeps that one. A
    schedule that is on and finds no flow stays stored and is reported.
    """
    stored = SchedulesTable.read_all(connection)
    taken = {schedule.workflow_id for schedule in stored}
    projects = {root.alias: root for root in roots}
    by_source = {
        (
            (projects[flow.locator.root_alias].path / flow.locator.relative_file).resolve(),
            flow.locator.builder_symbol,
        ): workflow_id
        for workflow_id, flow in flows.items()
    }
    for schedule in stored:
        old_id = schedule.workflow_id
        if old_id in flows:
            continue
        symbol = old_id.rsplit("::", 1)[-1]
        files = stored_flow_files(old_id, roots, paths, launch_folder)
        found = [
            by_source[key] for file in files if (key := (file.resolve(), symbol)) in by_source
        ]
        if not found and schedule.project:
            name = _stored_flow_name(connection, schedule)
            found = [
                workflow_id
                for workflow_id, flow in flows.items()
                if projects[flow.locator.root_alias].project == schedule.project
                and flow_name(flow.display_name) == name
            ]
            if len(found) > 1:
                found = []
        if not found:
            if schedule.enabled:
                logger.warning(
                    "The schedule of %s is on, but the flow is not among the flows started "
                    "here, so it does not run. If the flow was renamed or moved, turn on the "
                    "schedule it has now. To turn this one off: ava schedule disable %s",
                    old_id,
                    shlex.quote(old_id),
                )
            continue
        new_id = found[0]
        if new_id in taken:
            continue
        project = projects[flows[new_id].locator.root_alias].project
        SchedulesTable.move(connection, old_id, new_id, project=project)
        taken.add(new_id)
        logger.info("The schedule of %s moved with its flow to %s", old_id, new_id)


def stored_schedule_info(schedule: PersistedSchedule) -> WorkflowInfo:
    """What is known of a turned-off schedule's flow once the flow is gone: no graph or cron."""
    relative_file, _, symbol = schedule.workflow_id.rpartition("::")
    return WorkflowInfo(
        name=symbol,
        file_path=relative_file,
        node_ids=[],
        graph={},
        node_types={},
        last_run_at=schedule.last_triggered,
        schedule_input=schedule.input,
        workflow_id=schedule.workflow_id,
        display_name=symbol,
        builder_symbol=symbol,
        relative_file=relative_file,
        project=schedule.project,
    )


def _stored_flow_name(connection: sqlite3.Connection, schedule: PersistedSchedule) -> str:
    """The flow name at the schedule's last run, else the one its function gives."""
    row = connection.execute(
        "SELECT workflow_display_name FROM runs WHERE workflow_id = ? "
        "ORDER BY created_sequence DESC LIMIT 1",
        (schedule.workflow_id,),
    ).fetchone()
    try:
        return flow_name(row[0] if row else schedule.workflow_id.rsplit("::", 1)[-1])
    except FlowNameError:
        return ""
