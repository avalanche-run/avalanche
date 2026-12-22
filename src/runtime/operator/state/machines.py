"""Typed machine journal records; mutations belong to the machine owner thread."""

from __future__ import annotations

import json
import sqlite3
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, model_validator

from avalanche.machine_spec import MachineSpec
from avalanche.run_keys import FRESH_START_STATUSES
from avalanche.run_keys import canonical_json as canonical_key_json

from ..models import RunSnapshot, RunStatus


class JournalModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HookStart(JournalModel):
    """The reaction run or exit hook run a coordinator executes instead of the entry hook."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    hook: Literal["reaction", "exit"] = "reaction"
    # "entry N, reaction M": M counts the reaction runs of the state entry from 1. The
    # exit hook run ("entry N, exit") is number 1.
    number: int = Field(ge=1)
    work: str
    # In a reaction to an event: the event's data, handed to the work after the
    # state's data. The state's data is not replaced by it.
    event_payload: JsonValue = None


class ChosenMove(JournalModel):
    """The way out of a state, chosen and kept while the state's exit hook runs."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    target: str
    event: str | None
    source: Literal["internal", "external", "timer"]
    # The data the next state receives.
    payload: JsonValue = None
    exit_work: str


class EntryData(JournalModel):
    """The state data an entry was entered with; what a retry from the entry starts with.

    Bounded by its source: an outside event's data is at most 1 MiB (the inbox
    bound), data returned by a state's work at most the 8 MiB result bound.
    """

    payload: JsonValue = None
    # The answer of the decision state the entry was entered from: the entry hook's
    # first steps receive it after the state's data. Left out when unset.
    received: JsonValue = Field(default=None, exclude_if=lambda value: value is None)


class RetryLink(JournalModel):
    """A retry from a state entry: the other run, and the entry the retry started from."""

    run_id: str
    entry: int = Field(ge=1)


class InstanceRecord(JournalModel):
    run_id: str = Field(exclude=True)
    machine: str = Field(exclude=True)
    key: list[JsonValue] = Field(exclude=True)
    run_status: RunStatus = Field(default=RunStatus.PENDING, exclude=True)
    # Set only on the copy handed to a coordinator that runs a reaction or the exit
    # hook; never stored.
    hook: HookStart | None = Field(default=None, exclude=True)
    state: str
    entry: int = Field(ge=1)
    spec: MachineSpec
    payload: JsonValue = None
    outcome: JsonValue = None
    internal_event: str | None = None
    internal_consumed: bool = False
    reason: str | None = None
    # Why the current entry's work could not start, for reason outcome_unknown. Left out
    # when unset, as after an operator restart.
    error: str | None = Field(default=None, exclude_if=lambda value: value is None)
    # The answer of the decision state this entry was entered from, handed to the
    # entry hook after the state's data. Left out when unset.
    received: JsonValue = Field(default=None, exclude_if=lambda value: value is None)
    # Set while the exit hook runs: the move applied when it ends. Left out of the
    # stored record when unset, so records without an exit hook keep their bytes.
    leaving: ChosenMove | None = Field(default=None, exclude_if=lambda value: value is None)
    # A run started by a retry from a state entry names its source run and entry;
    # the source names the retry. Left out when unset, so other records keep their bytes.
    retry_of: RetryLink | None = Field(default=None, exclude_if=lambda value: value is None)
    retried_by: RetryLink | None = Field(default=None, exclude_if=lambda value: value is None)

    @property
    def phase(self) -> str:
        """Derived execution detail, never a second persisted lifecycle status."""
        if self.run_status == RunStatus.SUCCESS:
            return "final"
        if self.run_status in {RunStatus.CANCELLED, RunStatus.FAILED}:
            return "closed"
        if self.run_status != RunStatus.WAITING:
            return "active"
        if self.reason == "outcome_unknown":
            return "interrupted"
        if self.reason == "state_missing":
            return "needs_attention"
        return "waiting"


class TransitionRecord(JournalModel):
    from_state: str = Field(alias="from")
    to: str | None
    event: str | None
    source: Literal["internal", "external", "timer", "cancel"]
    entry: int


class StateEntryRecord(JournalModel):
    entry: int
    state: str
    catalog_revision: str
    entered_at: float
    left_at: float | None = None
    disposition: Literal["current", "retained", "archived", "indeterminate"] = "current"
    transition: TransitionRecord | None = None
    snapshot: RunSnapshot | None = None
    # Recorded from the release that added retries from a state; an earlier entry's
    # row has none, so only its run's last entry can be retried.
    data: EntryData | None = Field(default=None, exclude_if=lambda value: value is None)


class TimerRecord(JournalModel):
    run_id: str
    entry: int
    timer_index: int
    due: float
    target: str
    fired_at: float | None = None
    reason: Literal["due", "catchup", "manual", "cancelled"] | None = None


class DecisionRecord(JournalModel):
    """One entry of a decision state: what its card adds to an ordinary decision card.

    The card is stored with the run's other wait cards as ``e{entry}.{state}``, so
    it waits across a restart with no coordinator.
    """

    run_id: str
    entry: int = Field(ge=1)
    state: str
    # When the timeout answers; None waits until answered.
    due: float | None = None
    # Once answered: the answer, the route value it left by, and whether the
    # timeout gave it.
    answer: JsonValue = None
    route: str | None = None
    timed_out: bool = False


class TickRecord(JournalModel):
    """The next tick of one timed reaction of the current state entry."""

    run_id: str
    entry: int = Field(ge=1)
    # The reaction's position in the state's reactions, as written.
    reaction: int = Field(ge=0)
    due: float
    # Ticks skipped since this reaction last ran; its next run's record takes the count.
    skipped: int = Field(default=0, ge=0)


class HookRunRecord(JournalModel):
    """One reaction run ("entry N, reaction M") or one exit hook run ("entry N, exit").

    This is the run's timeline line. Its steps are a snapshot stored beside it.
    """

    entry: int = Field(ge=1)
    hook: Literal["reaction", "exit"]
    number: int = Field(ge=1)
    # Which reaction ran: its position in the state's reactions. None for the exit hook.
    reaction: int | None = Field(default=None, ge=0)
    # What triggered a reaction: the time of its tick, or the receipt of its event.
    tick_at: float | None = None
    receipt_id: str | None = None
    started_at: float
    ended_at: float | None = None
    outcome: Literal["succeeded", "failed", "interrupted"] | None = None
    skipped_ticks: int = Field(default=0, ge=0)
    returned_event: str | None = None

    @model_validator(mode="after")
    def validate_hook_run(self) -> HookRunRecord:
        triggers = (self.tick_at is not None) + (self.receipt_id is not None)
        if self.hook == "exit":
            if self.number != 1 or self.reaction is not None or triggers:
                raise ValueError("an exit hook run is number 1 and has no reaction or trigger")
        elif self.reaction is None or triggers != 1:
            raise ValueError("a reaction run names its reaction and exactly one trigger")
        if (self.ended_at is None) != (self.outcome is None):
            raise ValueError("a hook run has an outcome exactly when it has ended")
        return self


class InboxRecord(JournalModel):
    receipt_id: str
    event: str
    payload: JsonValue
    size_bytes: int


class FactRecord(JournalModel):
    tseq: int
    at: float
    status: str
    event: str | None = None
    receipt_id: str | None = None
    source: Literal["external", "internal", "timer"] = "external"
    reason: str | None = None
    # Who answered a decision state. Left out of every other fact.
    principal: str | None = Field(default=None, exclude_if=lambda value: value is None)


_SNAPSHOT = TypeAdapter(RunSnapshot)


def journal_json(value: JsonValue) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class MachinesTable:
    @staticmethod
    def current_entry(connection: sqlite3.Connection, run_id: str) -> int | None:
        """The machine run's current state entry; None for a run that is not a machine."""
        row = connection.execute(
            "SELECT json_extract(machine_json, '$.entry') FROM runs "
            "WHERE run_id=? AND machine_json IS NOT NULL",
            (run_id,),
        ).fetchone()
        return None if row is None else row[0]

    @staticmethod
    def load(connection: sqlite3.Connection, run_id: str) -> InstanceRecord | None:
        row = connection.execute(
            "SELECT run_id, workflow_id, key, status, machine_json FROM runs "
            "WHERE run_id=? AND machine_json IS NOT NULL",
            (run_id,),
        ).fetchone()
        if row is None:
            return None
        return InstanceRecord.model_validate(
            {
                **json.loads(row["machine_json"]),
                "run_id": row["run_id"],
                "machine": row["workflow_id"],
                "key": json.loads(row["key"]),
                "run_status": RunStatus(row["status"]),
            }
        )

    @staticmethod
    def all(connection: sqlite3.Connection) -> tuple[InstanceRecord, ...]:
        records = []
        for row in connection.execute(
            "SELECT run_id FROM runs WHERE machine_json IS NOT NULL AND read_state='retained'"
        ):
            record = MachinesTable.load(connection, row[0])
            assert record is not None
            records.append(record)
        return tuple(records)

    @staticmethod
    def find(connection: sqlite3.Connection, machine: str, key: list[JsonValue]) -> str | None:
        """The key's current run: the newest, which key-addressed reads and sends use."""
        current = MachinesTable.current(connection, machine, key)
        return None if current is None else current[0]

    @staticmethod
    def current(
        connection: sqlite3.Connection, machine: str, key: list[JsonValue]
    ) -> tuple[str, str] | None:
        """The key's current run ID and status, in the one indexed read of ``find``."""
        row = connection.execute(
            "SELECT run_id, status FROM runs WHERE workflow_id=? AND key=? AND key_released=0",
            (machine, canonical_key_json(key)),
        ).fetchone()
        return None if row is None else (row["run_id"], row["status"])

    @staticmethod
    def release_key(connection: sqlite3.Connection, run_id: str) -> None:
        """Free a failed or cancelled run's key for a fresh start, in the claim's write.

        The run keeps its key for reads. The status guard makes this a compare-and-set:
        if the run is no longer releasable the new claim hits the unique key index.
        """
        statuses = tuple(sorted(FRESH_START_STATUSES))
        connection.execute(
            "UPDATE runs SET key_released=1 WHERE run_id=? AND key_released=0 "
            f"AND status IN ({', '.join('?' for _ in statuses)})",
            (run_id, *statuses),
        )

    @staticmethod
    def write(connection: sqlite3.Connection, record: InstanceRecord) -> None:
        connection.execute(
            "UPDATE runs SET key=?, machine_json=? WHERE run_id=?",
            (canonical_key_json(record.key), record.model_dump_json(), record.run_id),
        )

    @staticmethod
    def entry(connection: sqlite3.Connection, run_id: str, entry: int) -> StateEntryRecord:
        row = connection.execute(
            "SELECT record_json FROM machine_state_entries WHERE run_id = ? AND entry = ?",
            (run_id, entry),
        ).fetchone()
        if row is None:
            raise KeyError(f"Unknown machine state entry {entry}")
        return StateEntryRecord.model_validate_json(row["record_json"])

    @staticmethod
    def write_state_entry(
        connection: sqlite3.Connection, run_id: str, record: StateEntryRecord
    ) -> None:
        connection.execute(
            "INSERT INTO machine_state_entries VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id, entry) DO UPDATE SET left_at=excluded.left_at, "
            "record_json=excluded.record_json",
            (
                run_id,
                record.entry,
                record.state,
                record.catalog_revision,
                record.entered_at,
                record.left_at,
                record.model_dump_json(by_alias=True),
            ),
        )

    @staticmethod
    def all_timers(connection: sqlite3.Connection, run_id: str) -> tuple[TimerRecord, ...]:
        rows = connection.execute(
            "SELECT card_json FROM wait_decisions WHERE run_id=? "
            "AND json_type(card_json, '$.machine_timer')='object' ORDER BY position",
            (run_id,),
        )
        return tuple(
            TimerRecord.model_validate(json.loads(row[0])["machine_timer"]) for row in rows
        )

    @staticmethod
    def timers(
        connection: sqlite3.Connection, run_id: str, entry: int
    ) -> tuple[TimerRecord, ...]:
        return tuple(
            sorted(
                (
                    timer
                    for timer in MachinesTable.all_timers(connection, run_id)
                    if timer.entry == entry and timer.reason is None
                ),
                key=lambda timer: (timer.due, timer.timer_index),
            )
        )

    @staticmethod
    def write_timer(connection: sqlite3.Connection, record: TimerRecord) -> None:
        node_id = f"e{record.entry}.after_{record.timer_index}"
        row = connection.execute(
            "SELECT position FROM wait_decisions WHERE run_id=? "
            "AND json_extract(card_json, '$.node_id')=?",
            (record.run_id, node_id),
        ).fetchone()
        position = (
            row[0]
            if row is not None
            else connection.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 FROM wait_decisions WHERE run_id=?",
                (record.run_id,),
            ).fetchone()[0]
        )
        card = {
            "node_id": node_id,
            "kind": "sleep",
            "state": "waiting"
            if record.reason is None
            else "withdrawn"
            if record.reason == "cancelled"
            else "resolved",
            "schema": {},
            "audit": None,
            "prompt": None,
            "show": None,
            "key": None,
            "until": record.due,
            "remaining_seconds": None,
            "machine_timer": record.model_dump(mode="json"),
        }
        connection.execute(
            "INSERT INTO wait_decisions VALUES (?, ?, ?) "
            "ON CONFLICT(run_id, position) DO UPDATE SET card_json=excluded.card_json",
            (record.run_id, position, journal_json(card)),
        )

    @staticmethod
    def cancel_timers(
        connection: sqlite3.Connection, run_id: str, entry: int | None = None
    ) -> None:
        for timer in MachinesTable.all_timers(connection, run_id):
            if timer.reason is None and (entry is None or timer.entry == entry):
                MachinesTable.write_timer(
                    connection, timer.model_copy(update={"reason": "cancelled"})
                )

    @staticmethod
    def open_decision(
        connection: sqlite3.Connection,
        record: DecisionRecord,
        *,
        schema: dict[str, JsonValue],
        prompt: str | None,
        show: JsonValue,
    ) -> None:
        """Store the waiting card of a decision state's entry."""
        position = connection.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 FROM wait_decisions WHERE run_id=?",
            (record.run_id,),
        ).fetchone()[0]
        card = {
            "node_id": f"e{record.entry}.{record.state}",
            "kind": "decision",
            "state": "waiting",
            "schema": schema,
            "audit": None,
            "prompt": prompt,
            "show": show,
            "key": None,
            "until": record.due,
            "remaining_seconds": None,
            "machine_decision": record.model_dump(mode="json"),
        }
        connection.execute(
            "INSERT INTO wait_decisions VALUES (?, ?, ?)",
            (record.run_id, position, journal_json(card)),
        )

    @staticmethod
    def decision_card(
        connection: sqlite3.Connection, run_id: str, entry: int
    ) -> dict[str, JsonValue] | None:
        """The card of the decision state entered as ``entry``; None when it has none."""
        row = connection.execute(
            "SELECT card_json FROM wait_decisions WHERE run_id=? "
            "AND json_extract(card_json, '$.machine_decision.entry')=?",
            (run_id, entry),
        ).fetchone()
        return None if row is None else json.loads(row[0])

    @staticmethod
    def decision_due(connection: sqlite3.Connection, run_id: str, entry: int) -> float | None:
        """When the waiting decision state entered as ``entry`` times out, if it does."""
        card = MachinesTable.decision_card(connection, run_id, entry)
        return None if card is None or card["state"] != "waiting" else card["until"]

    @staticmethod
    def close_decisions(
        connection: sqlite3.Connection,
        run_id: str,
        entry: int | None = None,
        *,
        audit: dict[str, JsonValue] | None = None,
        answer: JsonValue = None,
        route: str | None = None,
        timed_out: bool = False,
    ) -> None:
        """Close the waiting decision cards of a run, or of one of its entries.

        With ``route`` the card is resolved by that answer, with its receipt as
        ``audit``; without, it is withdrawn: the state was left another way, or the
        run was cancelled. A card already closed keeps its record.
        """
        rows = connection.execute(
            "SELECT position, card_json FROM wait_decisions WHERE run_id=? "
            "AND json_type(card_json, '$.machine_decision')='object' "
            "AND json_extract(card_json, '$.state')='waiting'",
            (run_id,),
        ).fetchall()
        for position, card_json in rows:
            card = json.loads(card_json)
            record = DecisionRecord.model_validate(card["machine_decision"])
            if entry is not None and record.entry != entry:
                continue
            card["state"] = "withdrawn" if route is None else "resolved"
            card["audit"] = audit
            card["machine_decision"] = record.model_copy(
                update={"answer": answer, "route": route, "timed_out": timed_out}
            ).model_dump(mode="json")
            connection.execute(
                "UPDATE wait_decisions SET card_json=? WHERE run_id=? AND position=?",
                (journal_json(card), run_id, position),
            )

    @staticmethod
    def ticks(
        connection: sqlite3.Connection, run_id: str, entry: int
    ) -> tuple[TickRecord, ...]:
        """The entry's next ticks, soonest first; same-moment ticks in the order written."""
        return tuple(
            TickRecord(run_id=run_id, entry=entry, reaction=row[0], due=row[1], skipped=row[2])
            for row in connection.execute(
                "SELECT reaction, due, skipped FROM machine_ticks WHERE run_id=? AND entry=? "
                "ORDER BY due, reaction",
                (run_id, entry),
            )
        )

    @staticmethod
    def write_tick(connection: sqlite3.Connection, record: TickRecord) -> None:
        connection.execute(
            "INSERT INTO machine_ticks VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id, entry, reaction) DO UPDATE SET due=excluded.due, "
            "skipped=excluded.skipped",
            (record.run_id, record.entry, record.reaction, record.due, record.skipped),
        )

    @staticmethod
    def stop_ticks(connection: sqlite3.Connection, run_id: str) -> None:
        """Ticks stop when the state is left; unlike a deadline, a tick leaves no card."""
        connection.execute("DELETE FROM machine_ticks WHERE run_id=?", (run_id,))

    @staticmethod
    def write_hook_run(
        connection: sqlite3.Connection,
        run_id: str,
        record: HookRunRecord,
        snapshot: RunSnapshot | None = None,
    ) -> None:
        connection.execute(
            "INSERT INTO machine_hook_runs VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id, entry, hook, number) DO UPDATE SET "
            "record_json=excluded.record_json, snapshot_json=excluded.snapshot_json",
            (
                run_id,
                record.entry,
                record.hook,
                record.number,
                record.model_dump_json(),
                None if snapshot is None else _SNAPSHOT.dump_json(snapshot).decode(),
            ),
        )

    @staticmethod
    def hook_run(
        connection: sqlite3.Connection,
        run_id: str,
        entry: int,
        hook: Literal["reaction", "exit"],
        number: int = 1,
    ) -> tuple[HookRunRecord, RunSnapshot | None]:
        """One reaction run or the exit hook run of an entry, with its steps."""
        row = connection.execute(
            "SELECT record_json, snapshot_json FROM machine_hook_runs "
            "WHERE run_id=? AND entry=? AND hook=? AND number=?",
            (run_id, entry, hook, number),
        ).fetchone()
        if row is None:
            raise KeyError(f"Unknown machine {hook} run {number} of state entry {entry}")
        return (
            HookRunRecord.model_validate_json(row[0]),
            None if row[1] is None else _SNAPSHOT.validate_json(row[1]),
        )

    @staticmethod
    def exit_run(
        connection: sqlite3.Connection, run_id: str, entry: int
    ) -> HookRunRecord | None:
        """The exit hook run of an entry, without its steps; None when the entry has none."""
        row = connection.execute(
            "SELECT record_json FROM machine_hook_runs "
            "WHERE run_id=? AND entry=? AND hook='exit' AND number=1",
            (run_id, entry),
        ).fetchone()
        return None if row is None else HookRunRecord.model_validate_json(row[0])

    @staticmethod
    def reaction_runs(
        connection: sqlite3.Connection,
        run_id: str,
        entry: int,
        *,
        before: int | None,
        limit: int,
    ) -> tuple[HookRunRecord, ...]:
        """A page of an entry's reaction runs, newest first, without their steps.

        ``before`` is the number the previous page ended on; None starts at the newest.
        A run that starts between two pages has a higher number, so paging back
        neither skips nor repeats a run.
        """
        return tuple(
            HookRunRecord.model_validate_json(row[0])
            for row in connection.execute(
                "SELECT record_json FROM machine_hook_runs WHERE run_id=? AND entry=? "
                "AND hook='reaction' AND (? IS NULL OR number<?) ORDER BY number DESC LIMIT ?",
                (run_id, entry, before, before, limit),
            )
        )

    @staticmethod
    def inbox(connection: sqlite3.Connection, run_id: str) -> tuple[InboxRecord, ...]:
        return tuple(
            InboxRecord(
                receipt_id=row["receipt_id"],
                event=row["event"],
                payload=json.loads(row["payload_json"]),
                size_bytes=row["size_bytes"],
            )
            for row in connection.execute(
                "SELECT * FROM wait_inbox WHERE run_id = ? ORDER BY rowid", (run_id,)
            )
        )

    @staticmethod
    def fact(
        connection: sqlite3.Connection,
        run_id: str,
        entry: int,
        *,
        status: str,
        event: str | None = None,
        receipt_id: str | None = None,
        source: Literal["external", "internal", "timer"] = "external",
        reason: str | None = None,
        principal: str | None = None,
        at: float,
    ) -> None:
        sequence = connection.execute(
            "SELECT COALESCE(MAX(tseq), 0) + 1 FROM machine_facts WHERE run_id = ?", (run_id,)
        ).fetchone()[0]
        record = FactRecord(
            tseq=sequence,
            at=at,
            status=status,
            event=event,
            receipt_id=receipt_id,
            source=source,
            reason=reason,
            principal=principal,
        )
        connection.execute(
            "INSERT INTO machine_facts VALUES (?, ?, ?, ?, ?)",
            (run_id, sequence, entry, at, record.model_dump_json()),
        )
