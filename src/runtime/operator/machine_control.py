"""Run-owned machine controls shared by gRPC, REST and the local CLI."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter

from avalanche.machine_core import handled_events
from avalanche.machine_host import MachineEventReceipt

from .models import RunSnapshot
from .state.machines import FactRecord, MachinesTable, RetryLink, StateEntryRecord

if TYPE_CHECKING:
    from .operator import Operator


class MachineControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    op: Literal[
        "get",
        "resolve",
        "send",
        "history",
        "entry",
        "events",
        "reactions",
        "reaction",
        "exit",
        "retry",
        "retry_from",
        "fire_next",
        "links",
    ]
    run_id: str = ""
    machine: str = ""
    key_fields: dict[str, JsonValue] | None = None
    event: str = ""
    payload: JsonValue = None
    idempotency_key: str = ""
    entry: int = Field(default=1, ge=1)
    # Reaction run M of the entry, for "reaction".
    reaction: int = Field(default=1, ge=1)
    # The state entry a "retry_from" starts the new run at; the run's last when unset.
    from_entry: int | None = Field(default=None, ge=1)
    cursor: str | None = None
    limit: int = Field(default=20, ge=1, le=100)


class MachinePageCursor(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    op: Literal["history", "events", "reactions"]
    run_id: str
    entry: int
    after: int = Field(ge=0)


class MachineHead(BaseModel):
    machine: str
    key: list[JsonValue]
    run_id: str
    deployment_id: str = ""
    status: str
    state: str
    entry: int
    version: Literal[1] = 1
    accepts: list[str]
    due: float | None
    # The current state's next tick; left out for a state with no timed reaction.
    next_tick: float | None = Field(default=None, exclude_if=lambda value: value is None)
    finished: bool
    machine_spec: JsonValue
    pending_events: list[dict[str, JsonValue]]
    receipts: list[MachineEventReceipt]
    reason: str | None = None
    # Why the current entry's work could not start. Left out when unset.
    error: str | None = Field(default=None, exclude_if=lambda value: value is None)
    read_state: Literal["retained", "expired"] = "retained"
    # A retry from a state entry: the run and entry this run was started from, and
    # the run that retried this one. Left out when unset.
    retry_of: RetryLink | None = Field(default=None, exclude_if=lambda value: value is None)
    retried_by: RetryLink | None = Field(default=None, exclude_if=lambda value: value is None)


def existing_keyed_run(
    op: Operator, selector: str, values: dict[str, JsonValue] | None
) -> str | None:
    descriptor = op._registry.resolve(selector)
    if not descriptor.key_fields:
        return None
    key = op._machine_host.key_fields(descriptor.workflow_id, values or {})
    # The key's current run, unless the shared rule lets this start begin afresh.
    return op._machine_host.key_start(descriptor.workflow_id, key)[0]


def machine_head(op: Operator, run_id: str) -> MachineHead:
    with op._state_store.transaction() as connection:
        record = MachinesTable.load(connection, run_id)
        if record is None:
            raise KeyError(f"Run {run_id} is not a machine")
        read_state = connection.execute(
            "SELECT read_state FROM runs WHERE run_id=?", (run_id,)
        ).fetchone()[0]
        timers = MachinesTable.timers(connection, run_id, record.entry)
        ticks = MachinesTable.ticks(connection, run_id, record.entry)
        inbox = MachinesTable.inbox(connection, run_id)
        # A decision state's timeout is the state's deadline.
        deadline = (
            timers[0].due
            if timers
            else MachinesTable.decision_due(connection, run_id, record.entry)
        )
        receipts = [
            MachineEventReceipt.model_validate_json(row[0])
            for row in connection.execute(
                "SELECT response_json FROM wait_receipts WHERE run_id=? AND scope='machine' "
                "ORDER BY rowid DESC LIMIT 100",
                (run_id,),
            )
        ]
    state = record.spec.states.get(record.state)
    return MachineHead(
        machine=record.machine,
        key=record.key,
        run_id=run_id,
        status=record.run_status.value,
        state=record.state,
        entry=record.entry,
        accepts=[]
        if state is None
        else list(
            handled_events(
                (edge.event for edge in state.transitions),
                state.reactions,
                # The answers of a decision state are given by deciding, never sent.
                () if state.decision is None else state.decision.routes,
            )
        ),
        due=deadline,
        next_tick=ticks[0].due if ticks else None,
        finished=record.phase in {"final", "closed"},
        machine_spec=record.spec.model_dump(mode="json"),
        pending_events=[row.model_dump(mode="json", exclude={"size_bytes"}) for row in inbox],
        receipts=receipts,
        reason=record.reason,
        error=record.error,
        read_state=read_state,
        retry_of=record.retry_of,
        retried_by=record.retried_by,
    )


def stored_snapshot(
    connection: sqlite3.Connection, request: MachineControlRequest
) -> RunSnapshot | None:
    """The kept steps of a state entry or of one of its hook runs; None while it runs."""
    if request.op == "reaction":
        return MachinesTable.hook_run(
            connection, request.run_id, request.entry, "reaction", request.reaction
        )[1]
    if request.op == "exit":
        return MachinesTable.hook_run(connection, request.run_id, request.entry, "exit")[1]
    return MachinesTable.entry(connection, request.run_id, request.entry).snapshot


def control_machine(op: Operator, request: MachineControlRequest) -> JsonValue:
    if request.op == "resolve":
        return op._machine_host.resolve(request.machine, request.key_fields or {})
    # Resolve every operation to the ordinary run before reading its child records.
    if op.get_run(request.run_id) is None:
        raise KeyError(f"Unknown run {request.run_id}")
    with op._state_store.transaction() as connection:
        read_state = connection.execute(
            "SELECT read_state FROM runs WHERE run_id=?", (request.run_id,)
        ).fetchone()[0]
    if read_state == "expired" and request.op in {
        "history",
        "events",
        "entry",
        "reactions",
        "reaction",
        "exit",
    }:
        return {"read_state": "expired", "items": [], "next_cursor": None}
    if request.op == "links":
        return {direction: [link.model_dump(mode="json") for link in links]
                for direction, links in op.run_links(request.run_id).items()}
    host = op._machine_host
    if request.op == "send":
        if request.machine:
            descriptor = op._registry.resolve(request.machine)
            if descriptor.workflow_id != op.get_run(request.run_id).workflow_id:
                raise ValueError("Run does not belong to the selected machine")
        return host.send(
            request.run_id, request.event, request.payload, request.idempotency_key
        ).model_dump(mode="json")
    if request.op == "retry":
        host.retry(request.run_id)
        return None
    if request.op == "retry_from":
        return {"run_id": host.retry_from(request.run_id, request.from_entry)}
    if request.op == "fire_next":
        if not op._machine_dev:
            raise ValueError("Timer fast-forward is available only in ava dev")
        host.fire_next(request.run_id)
        return None
    if request.op == "get":
        return machine_head(op, request.run_id).model_dump(mode="json")
    # Never acquire the operator lock while holding the store transaction lock.
    current_snapshot = (
        op.get_latest_run_snapshot(request.run_id, operator_instance_id=op.operator_instance_id)
        if request.op in {"entry", "reaction", "exit"}
        else None
    )
    if request.op in {"entry", "reaction", "exit"}:
        with op._state_store.transaction() as connection:
            if MachinesTable.load(connection, request.run_id) is None:
                raise ValueError("not_machine")
            if request.op == "entry":
                entry = MachinesTable.entry(connection, request.run_id, request.entry)
                result, stored = entry.model_dump(mode="json", by_alias=True), entry.snapshot
                # The entry names its exit hook run, without its steps, when it has one.
                exit_run = MachinesTable.exit_run(connection, request.run_id, request.entry)
                if exit_run is not None:
                    result["exit"] = exit_run.model_dump(mode="json")
            else:
                run, stored = MachinesTable.hook_run(
                    connection,
                    request.run_id,
                    request.entry,
                    request.op,
                    request.reaction if request.op == "reaction" else 1,
                )
                result = run.model_dump(mode="json")
        # A stored snapshot keeps the tokens of the operator that ran it; reissue them
        # (outside the store transaction) so its details read after a restart.
        snapshot = (
            op.reissue_detail_tokens(request.run_id, stored)
            if stored is not None
            else current_snapshot
        )
        assert snapshot is not None
        # The full domain snapshot retains qualified topology, I/O and detail tokens.
        result["snapshot"] = TypeAdapter(RunSnapshot).dump_python(snapshot, mode="json")
        result["nodes"] = {
            node.node_id: {
                "state": node.status.value,
                "kind": node.node_type,
                "deps": [
                    parent
                    for parent, children in snapshot.topology.graph
                    if node.node_id in children
                ],
                "g": 0,
                "attempts": 1,
            }
            for node in snapshot.nodes
        }
        return result
    with op._state_store.transaction() as connection:
        if MachinesTable.load(connection, request.run_id) is None:
            raise ValueError("not_machine")
        offset = 0
        if request.cursor is not None:
            cursor = MachinePageCursor.model_validate_json(request.cursor)
            if (cursor.op, cursor.run_id, cursor.entry) != (
                request.op,
                request.run_id,
                request.entry,
            ):
                raise ValueError("invalid_machine_cursor")
            offset = cursor.after
        if request.op == "history":
            rows = connection.execute(
                "SELECT record_json FROM machine_state_entries WHERE run_id=? AND entry>? "
                "ORDER BY entry LIMIT ?",
                (request.run_id, offset, request.limit + 1),
            ).fetchall()
            entries = [
                StateEntryRecord.model_validate_json(row[0]) for row in rows[: request.limit]
            ]
            items = [
                entry.transition.model_dump(mode="json", by_alias=True)
                for entry in entries
                if entry.transition is not None
            ]
            last = entries[-1].entry if entries else offset
        elif request.op == "reactions":
            # Newest first: the cursor holds the oldest number served and pages back
            # from it. One more than the page tells whether an older page follows.
            rows = MachinesTable.reaction_runs(
                connection,
                request.run_id,
                request.entry,
                before=None if request.cursor is None else offset,
                limit=request.limit + 1,
            )
            items = [run.model_dump(mode="json") for run in rows[: request.limit]]
            last = rows[: request.limit][-1].number if rows else offset
        else:
            rows = connection.execute(
                "SELECT record_json FROM machine_facts WHERE run_id=? AND entry=? AND tseq>? "
                "ORDER BY tseq LIMIT ?",
                (request.run_id, request.entry, offset, request.limit + 1),
            ).fetchall()
            facts = [FactRecord.model_validate_json(row[0]) for row in rows[: request.limit]]
            items = [
                fact.model_dump(mode="json")
                for fact in facts
                if fact.status in {"accepted", "ignored", "consumed", "dropped"}
            ]
            last = facts[-1].tseq if facts else offset
    return {
        "items": items,
        "next_cursor": MachinePageCursor(
            op=request.op, run_id=request.run_id, entry=request.entry, after=last
        ).model_dump_json()
        if len(rows) > request.limit
        else None,
    }
