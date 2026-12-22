"""Single-owner machine coordinator: typed ingress, SQLite journal and timer heap.

Only this thread mutates machine records. Coordinators execute one state entry, never a
second top-level run. Admission and transitions commit before replies/publication.
"""

from __future__ import annotations

import hashlib
import heapq
import logging
import queue
import re
import sqlite3
import threading
import time
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from subprocess import TimeoutExpired
from typing import TYPE_CHECKING, Callable, Literal
from uuid import uuid4

from pydantic import JsonValue, TypeAdapter

from avalanche.integrations.connections import ConnectionResolutionError
from avalanche.integrations.providers import ProviderSelectionError
from avalanche.local_waits import WaitReceipt, WaitRefusalError, reviewed_preview
from avalanche.machine_core import (
    BufferedEvent,
    MachineReactionRun,
    MachineRecord,
    MachineTick,
    decision_event,
    decision_timeout_answer,
    first_ticks,
    handled_events,
    reduce_machine,
    retain_inbox,
)
from avalanche.machine_host import JsonObject, MachineEventReceipt
from avalanche.machine_spec import MachineDecisionSpec, MachineSpec, MachineStateSpec
from avalanche.policies import WaitSpec, event
from avalanche.results import RunResult
from avalanche.run_keys import allows_fresh_start, retry_from_refusal
from avalanche.run_keys import canonical_json as canonical_key_json
from avalanche.run_steps import RunOpSpec, RunStart

from .discovery import WorkflowDiscoveryError
from .machine_steps import HostStepOutput, MachineStepRequest, MachineStepResponse
from .machine_validation import (
    MachineDefinitionUnavailableError,
    MachineValidationProcessError,
    validate_native,
)
from .models import (
    TERMINAL_RUN_STATUSES,
    NodeStatus,
    RunState,
    RunStatus,
    TriggerKind,
    WorkflowDescriptor,
    WorkflowTopology,
)
from .registry import UnknownWorkflow
from .results import encode_workflow_result
from .source import resolve_live_source
from .state.machines import (
    ChosenMove,
    DecisionRecord,
    EntryData,
    HookRunRecord,
    HookStart,
    InboxRecord,
    InstanceRecord,
    MachinesTable,
    RetryLink,
    StateEntryRecord,
    TickRecord,
    TimerRecord,
    TransitionRecord,
    journal_json,
)
from .state.results import RunResultTable
from .state.run_calls import RunCallsTable
from .state.runs import RunRequest, RunsTable
from .state.waits import request_wire, same_request
from .wait_control import WaitControlRequest, WaitControlResponse

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .operator import Operator


@dataclass(frozen=True)
class Start:
    selector: str
    request: RunRequest
    run_id: str | None
    trigger: TriggerKind
    reply: Future[str]


@dataclass(frozen=True)
class Send:
    run_id: str
    event: str
    payload: JsonValue
    idempotency_key: str
    reply: Future[MachineEventReceipt]
    queued_at: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class Decide:
    """An answer to a decision state: taken by the machine owner, like a sent event."""

    run_id: str
    request: WaitControlRequest
    reply: Future[WaitControlResponse]
    queued_at: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class MachineStep:
    request: MachineStepRequest
    reply: Future[HostStepOutput]
    queued_at: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class StateEntryFinished:
    run_id: str
    entry: int
    status: str
    output: JsonValue
    internal_event: str | None
    # The reaction run that ended ("entry N, reaction M"); None for the entry hook.
    reaction: int | None = None
    # The exit hook run ended ("entry N, exit").
    exit: bool = False
    # Why the work ended without running a step.
    error: str | None = None


@dataclass(frozen=True)
class RetryFrom:
    run_id: str
    entry: int | None
    trigger: TriggerKind
    reply: Future[str]


@dataclass(frozen=True)
class Retry:
    run_id: str
    reply: Future[None]
    queued_at: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class Close:
    run_id: str
    reply: Future[None]


@dataclass(frozen=True)
class FireNextTimer:
    run_id: str
    reply: Future[None]


@dataclass(frozen=True)
class Restart:
    reply: Future[None]
    queued_at: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class RunChanged:
    run_id: str


@dataclass(frozen=True)
class CatalogReloaded:
    """The watcher has already done discovery; the owner only needs to drive runs."""


@dataclass
class DefinitionRetry:
    next_at: float = 0.0
    delay: float = 1.0


@dataclass(frozen=True)
class Stop:
    reply: Future[None]


Command = (
    Start
    | Send
    | Decide
    | MachineStep
    | StateEntryFinished
    | Retry
    | Close
    | FireNextTimer
    | Restart
    | CatalogReloaded
    | RunChanged
    | Stop
)


class DefinitionReloadDeferredError(Exception):
    """Resume this command once the shared reload interval has elapsed."""


class UnknownRunKeyError(KeyError):
    """No run of the workflow has the key; reads as its message, not a repr."""

    def __str__(self) -> str:
        return str(self.args[0])


# Characters kept of the error that stopped an entry from starting; the log has it all.
_ENTRY_ERROR_LIMIT = 2_000
_ENTRY_ADDRESS = re.compile(r"e([1-9][0-9]*)\.(.+)")


def decision_state_address(spec: MachineSpec, address: str) -> tuple[str, int | None] | None:
    """The decision state a decide address names, and its entry when it gives one.

    ``approve_plan`` names the state's current entry; ``e3.approve_plan`` names one
    entry exactly. None when the address names no decision state of the machine.
    """
    exact = _ENTRY_ADDRESS.fullmatch(address)
    name, entry = (exact.group(2), int(exact.group(1))) if exact else (address, None)
    state = spec.states.get(name)
    return None if state is None or state.decision is None else (name, entry)


def names_decision_state(
    connection: sqlite3.Connection, record: InstanceRecord, address: str, *, live: bool
) -> bool:
    """Whether a decide address is for a decision state of the run, not for a step.

    A step of an entry's work can be named like a decision state. While that work
    runs (``live``) the bare name is the step's unless the machine is at the
    state, and ``e3.review`` is the state's only when entry 3 was that state.
    """
    named = decision_state_address(record.spec, address)
    if named is None:
        return False
    name, entry = named
    if entry is None:
        return record.state == name or not live
    return (
        entry > record.entry
        or MachinesTable.entry(connection, record.run_id, entry).state == name
    )


def _digest(value: JsonValue) -> str:
    return hashlib.sha256(journal_json(value).encode()).hexdigest()


def _open_waits(state: MachineStateSpec | None) -> tuple[int, int, int, int, int]:
    """What a waiting machine waits on, by slot: operator, decision, event, run, sleep."""
    if state is None:
        return (0, 0, 1, 0, 0)
    if state.decision is None:
        return (0, 0, 1, 0, int(bool(state.timers)))
    # Its timeout belongs to the decision, as on a step's decision card.
    outside = len(state.transitions) > len(state.decision.routes)
    return (0, 1, int(outside), 0, 0)


class MachineHost:
    def __init__(self, operator: Operator) -> None:
        self.op = operator
        self.queue: queue.Queue[Command] = queue.Queue()
        self.heap: list[tuple[float, str, int, int]] = []
        # Shared by machine definition, not run: N keyed runs pay for one retry.
        self._definition_retries: dict[str, DefinitionRetry] = {}
        self._inbox_retries: dict[str, DefinitionRetry] = {}
        self._last_reload = float("-inf")
        self._pass_reloaded = False
        self._immediate_reload = False
        self._command_queued_at = 0.0
        self._deferred: deque[tuple[float, Command]] = deque()
        self.run_waiters: dict[tuple[str, str], Future[HostStepOutput]] = {}
        self.op.on_run_update(
            lambda run: (
                self.queue.put(RunChanged(run.run_id))
                if run.status in TERMINAL_RUN_STATUSES
                else None
            )
        )
        self.thread = threading.Thread(target=self._loop, name="avalanche-machine", daemon=True)
        self.thread.start()
        reply: Future[None] = Future()
        self.queue.put(Restart(reply))
        reply.result()

    def start(
        self, selector: str, request: RunRequest, run_id: str | None, trigger: TriggerKind
    ) -> str:
        reply: Future[str] = Future()
        self.queue.put(Start(selector, request, run_id, trigger, reply))
        return reply.result()

    def send(
        self, run_id: str, name: str, payload: JsonValue, idempotency_key: str
    ) -> MachineEventReceipt:
        reply: Future[MachineEventReceipt] = Future()
        self.queue.put(Send(run_id, name, payload, idempotency_key, reply))
        return reply.result()

    def decide(self, run_id: str, request: WaitControlRequest) -> WaitControlResponse:
        """Answer a decision state; the reply carries the receipt, the same on a replay."""
        reply: Future[WaitControlResponse] = Future()
        self.queue.put(Decide(run_id, request, reply))
        return reply.result()

    @staticmethod
    def validate_send(name: str, payload: JsonValue, idempotency_key: str) -> None:
        if not name or name in {".", ".."} or "/" in name:
            raise ValueError("event must be a nonempty path segment")
        if (
            not idempotency_key
            or len(idempotency_key) > 256
            or not all(char.isprintable() for char in idempotency_key)
        ):
            raise ValueError("idempotency_key must contain 1-256 printable characters")
        journal_json(payload)

    def retry(self, run_id: str) -> None:
        reply: Future[None] = Future()
        self.queue.put(Retry(run_id, reply))
        reply.result()

    def retry_from(
        self, run_id: str, entry: int | None, trigger: TriggerKind = TriggerKind.MANUAL
    ) -> str:
        """Start a new run of a failed or cancelled run's key at one of its state entries.

        ``entry`` defaults to the run's last entry. Returns the new run's ID.
        """
        reply: Future[str] = Future()
        self.queue.put(RetryFrom(run_id, entry, trigger, reply))
        return reply.result()

    def cancel(self, run_id: str) -> None:
        reply: Future[None] = Future()
        self.queue.put(Close(run_id, reply))
        reply.result()

    def fire_next(self, run_id: str) -> None:
        reply: Future[None] = Future()
        self.queue.put(FireNextTimer(run_id, reply))
        reply.result()

    def close(self) -> None:
        reply: Future[None] = Future()
        self.queue.put(Stop(reply))
        reply.result()
        self.thread.join()

    def _load(self, run_id: str) -> InstanceRecord:
        with self.op._state_store.transaction() as connection:
            record = MachinesTable.load(connection, run_id)
        if record is None:
            raise KeyError(f"Run {run_id} is not a machine instance")
        return record

    def _descriptor(self, selector: str) -> tuple[WorkflowDescriptor, MachineSpec]:
        descriptor = self.op._registry.resolve(selector)
        if not descriptor.machine_spec_json:
            raise ValueError(f"{selector} is not a machine")
        return descriptor, MachineSpec.model_validate_json(descriptor.machine_spec_json)

    def _read_spec(self, record: InstanceRecord) -> MachineSpec:
        descriptor, root = self.op._registry.resolve_source(record.machine)
        source = (root.path / descriptor.locator.relative_file).resolve()
        errors = [
            item.message
            for item in self.op._registry.view.diagnostics
            if item.kind in {"import_error", "build_error"}
            and Path(item.path).resolve() == source
        ]
        if errors:
            raise ValueError("; ".join(errors))
        resolve_live_source(root, descriptor.locator)
        return self._descriptor(record.machine)[1]

    def _reload_definition(self, machine: str) -> bool:
        """One catalog load per pass, spaced >=1s, shared across all runs.

        Explicit commands bypass exponential backoff, not the shared minimum.
        With watching enabled, timer retries use watcher publication instead of
        launching another discovery process on the owner thread.
        """
        if self._pass_reloaded:
            return True
        retry = self._definition_retries.setdefault(machine, DefinitionRetry())
        now = time.monotonic()
        if not self._immediate_reload:
            if self.op._watcher_thread is not None or now < retry.next_at:
                return False
            if now < self._last_reload + 1.0:
                retry.next_at = max(retry.next_at, self._last_reload + 1.0)
                return False
        elif now < self._last_reload + 1.0:
            if self._command_queued_at <= self._last_reload:
                return True  # This command shares the refresh completed after it arrived.
            # A newer command may carry a repair not present in the last view.
            # Defer its reply, not the owner thread, and coalesce the queued burst.
            raise DefinitionReloadDeferredError
        self._pass_reloaded = True
        try:
            self.op._refresh_workflows()
        except WorkflowDiscoveryError:
            # Only _read_spec's source-scoped diagnostic governs this run.
            pass
        finally:
            self._last_reload = time.monotonic()
            retry.next_at = self._last_reload + retry.delay
            retry.delay = min(60.0, retry.delay * 2)
        return True

    def _current_spec(
        self, record: InstanceRecord, *, reload: bool = False, required: bool = False
    ) -> MachineSpec | None:
        """Reload only this run's unavailable definition, never unrelated errors."""
        spec: MachineSpec | None = None
        summary = None
        try:
            spec = self._read_spec(record)
        except (UnknownWorkflow, FileNotFoundError, ValueError) as exc:
            summary = f"{type(exc).__name__}: {exc}"
        if (
            reload
            or summary is not None
            or record.reason in {"definition_unavailable", "state_missing"}
        ):
            if self._reload_definition(record.machine):
                try:
                    spec = self._read_spec(record)
                    summary = None
                except (UnknownWorkflow, FileNotFoundError, ValueError) as exc:
                    summary = f"{type(exc).__name__}: {exc}"
        if summary is not None:
            self._definition_unavailable(record, summary)
            if required:
                raise WaitRefusalError("definition_unavailable", 409)
            return None
        assert spec is not None
        self._definition_retries.pop(record.machine, None)
        record.spec = spec
        if record.state not in spec.states:
            if record.reason != "outcome_unknown":
                record.reason = "state_missing"
            self._commit(record, lambda connection: None, record.run_status)
            if required:
                raise WaitRefusalError("state_missing", 409)
            return None
        if record.reason in {"definition_unavailable", "state_missing"}:
            record.reason = None
        return spec

    def _definition_unavailable(
        self, record: InstanceRecord, summary: str, *, reason: str = "definition_unavailable"
    ) -> None:
        # Never implicitly replay interrupted work when its definition returns.
        if record.reason != "outcome_unknown":
            record.reason = reason
        self._commit(
            record,
            lambda connection: MachinesTable.fact(
                connection,
                record.run_id,
                record.entry,
                status="definition_unavailable",
                source="internal",
                reason=summary[:2000],
                at=time.time(),
            ),
            record.run_status,
        )

    def _arm_timers(self, record: InstanceRecord, *, unavailable: bool = False) -> None:
        state = record.spec.states.get(record.state)
        with self.op._state_store.transaction() as connection:
            timers = MachinesTable.timers(connection, record.run_id, record.entry)
            ticks = MachinesTable.ticks(connection, record.run_id, record.entry)
            decision_due = (
                MachinesTable.decision_due(connection, record.run_id, record.entry)
                if state is not None and state.decision is not None
                else None
            )
        self.heap = [entry for entry in self.heap if entry[1] != record.run_id]
        heapq.heapify(self.heap)
        inbox_retry = self._inbox_retries.get(record.run_id)
        if inbox_retry is not None:
            definition_retry = self._definition_retries.get(record.machine)
            if definition_retry is not None and self.op._watcher_thread is not None:
                return  # The watcher will wake validation after the source returns.
            next_at = max(
                inbox_retry.next_at,
                definition_retry.next_at if definition_retry is not None else 0.0,
            )
            if next_at != float("inf"):
                wake = time.time() + max(0.0, next_at - time.monotonic())
                heapq.heappush(self.heap, (wake, record.run_id, record.entry, -1))
            return
        retry = (
            self._definition_retries.setdefault(
                record.machine, DefinitionRetry(next_at=time.monotonic() + 1.0)
            )
            if unavailable
            else None
        )
        # A tick wakes the owner like a deadline; its heap index is the wake-only -1.
        wakes = [(timer.due, timer.timer_index) for timer in timers]
        wakes += [(tick.due, -1) for tick in ticks[:1]]
        if decision_due is not None:
            # A decision state's timeout wakes the owner the same way.
            wakes.append((decision_due, -1))
        for due, index in wakes:
            # Watching owns recovery when enabled; no periodic discovery polling.
            if unavailable and self.op._watcher_thread is not None:
                continue
            # Only the heap wake changes; never move the persisted UTC deadline.
            wake = (
                due
                if retry is None
                else max(due, time.time() + max(0.0, retry.next_at - time.monotonic()))
            )
            heapq.heappush(self.heap, (wake, record.run_id, record.entry, index))

    def _commit(
        self,
        record: InstanceRecord,
        mutate: Callable[[sqlite3.Connection], None],
        status: RunStatus,
        *,
        request: RunRequest | None = None,
        release_key: str | None = None,
    ) -> None:
        from .operator import _RunStart

        def write(connection: sqlite3.Connection) -> None:
            if release_key is not None:
                # A fresh start: free the earlier run's key in the claim's own write.
                MachinesTable.release_key(connection, release_key)
            MachinesTable.write(connection, record)
            mutate(connection)

        with self.op._lock:
            run = self.op._runs[record.run_id]
            run.status = status
            run.kind = "machine"
            if status == RunStatus.WAITING:
                run.open_waits = _open_waits(record.spec.states.get(record.state))
                run.running_outside_wait = 0
            elif status == RunStatus.PENDING:
                run.open_waits = (0, 0, 0, 0, 0)
                self.op._summary_reducers.pop(record.run_id, None)
                run.running_outside_wait = 0
                run.error_code = run.error_step = run.error_message = None
            record.run_status = status
            if status in TERMINAL_RUN_STATUSES:
                self._definition_retries.pop(record.machine, None)
                self._inbox_retries.pop(record.run_id, None)
                run.ended_at = time.monotonic()
            notifications = self.op._publish_run_locked(
                run,
                machine_write=write,
                start=None if request is None else _RunStart(request=request, process=None),
            )
        self.op._wait_for_notifications(notifications)

    def _enter(
        self,
        record: InstanceRecord,
        *,
        request: RunRequest | None = None,
        previous: StateEntryRecord | None = None,
        transition: TransitionRecord | None = None,
        consumed_receipt: str | None = None,
        fired: TimerRecord | None = None,
        release_key: str | None = None,
        linked: InstanceRecord | None = None,
    ) -> None:
        # Callers resolve the definition before changing state/state entry. Once entry
        # starts, always persist its state entry row; a source race becomes an interrupted
        # spawned state entry, never a state entry number with no journal row.
        spec = record.spec
        record.reason = record.error = None
        record.outcome = None
        record.internal_event = None
        record.internal_consumed = False
        now = time.time()
        state_entry = StateEntryRecord(
            entry=record.entry,
            state=record.state,
            entered_at=now,
            catalog_revision=str(self.op.get_catalog().revision),
            data=EntryData(payload=record.payload, received=record.received),
        )
        decision = spec.states[record.state].decision

        def write(connection: sqlite3.Connection) -> None:
            connection.execute("DELETE FROM run_nodes WHERE run_id=?", (record.run_id,))
            if linked is not None:
                # A retry's source names the retry in the new run's own write.
                MachinesTable.write(connection, linked)
            if previous is not None:
                previous.left_at = now
                previous.disposition = "retained"
                previous.transition = transition
                MachinesTable.write_state_entry(connection, record.run_id, previous)
                MachinesTable.cancel_timers(connection, record.run_id, previous.entry)
                left = spec.states.get(previous.state)
                if left is None or left.decision is not None:
                    # A decision state left another way than by its answer: its
                    # card is withdrawn. An answered card is closed already.
                    MachinesTable.close_decisions(connection, record.run_id, previous.entry)
            self._take_way_out(
                connection,
                record.run_id,
                record.entry - 1,
                fired,
                consumed_receipt,
                None if transition is None else transition.event,
                now,
            )
            inbox = MachinesTable.inbox(connection, record.run_id)
            accepts = self._handled(spec, record.state)
            # Use the same shared policy; equal payloads must not collapse queue entries.
            buffered = [BufferedEvent(row.event, row.payload, row.size_bytes) for row in inbox]
            retained, _ = retain_inbox(buffered, accepts, spec.states[record.state].defer)
            retained_ids = {id(item) for item in retained}
            for row, item in zip(inbox, buffered, strict=True):
                if id(item) not in retained_ids:
                    connection.execute(
                        "DELETE FROM wait_inbox WHERE run_id=? AND receipt_id=?",
                        (record.run_id, row.receipt_id),
                    )
                    MachinesTable.fact(
                        connection,
                        record.run_id,
                        record.entry,
                        status="dropped",
                        event=row.event,
                        receipt_id=row.receipt_id,
                        at=now,
                    )
            MachinesTable.write_state_entry(connection, record.run_id, state_entry)
            MachinesTable.stop_ticks(connection, record.run_id)
            for tick in first_ticks(spec.states[record.state].reactions, now):
                MachinesTable.write_tick(
                    connection,
                    TickRecord(
                        run_id=record.run_id,
                        entry=record.entry,
                        reaction=tick.reaction,
                        due=tick.due,
                    ),
                )
            for index, timer in enumerate(spec.states[record.state].timers):
                MachinesTable.write_timer(
                    connection,
                    TimerRecord(
                        run_id=record.run_id,
                        entry=record.entry,
                        timer_index=index,
                        due=now + timer.delay_seconds,
                        target=timer.target,
                    ),
                )
            if decision is not None:
                self._open_decision(connection, record, decision, now)

        self.heap = [entry for entry in self.heap if entry[1] != record.run_id]
        heapq.heapify(self.heap)
        with self.op._lock:
            run = self.op._runs[record.run_id]
            run.nodes = {}
            run.topology = WorkflowTopology()
            run.expansions = {}
        self._commit(record, write, RunStatus.PENDING, request=request, release_key=release_key)
        if decision is not None:
            # A decision state runs nothing and waits at once, so no command finds
            # its card before the machine can take the answer.
            self._finished(
                StateEntryFinished(record.run_id, record.entry, "success", None, None)
            )
            return
        if spec.states[record.state].work is None:
            # No entry hook: nothing starts. The entry ends at once with no outcome
            # and no steps; the machine then waits and the shared rules pick its move.
            self.queue.put(
                StateEntryFinished(record.run_id, record.entry, "success", None, None)
            )
            return
        try:
            self.op.start_run(record.machine, run_id=record.run_id, _machine_state_entry=record)
        except Exception as exc:
            # Admission/entry already committed. A launch failure cannot erase
            # that journal or turn an accepted timer/send into a fatal host error.
            logger.exception(
                "Machine state entry could not start: %s state entry %s",
                record.run_id,
                record.entry,
            )
            self.queue.put(
                StateEntryFinished(
                    record.run_id,
                    record.entry,
                    "failed",
                    None,
                    None,
                    # An account that is missing says what to do; here that is a retry.
                    error=str(exc)
                    .replace("start the run again", "retry the entry")
                    .removesuffix(".")
                    if isinstance(exc, (ConnectionResolutionError, ProviderSelectionError))
                    else f"{type(exc).__name__}: {exc}",
                )
            )

    @staticmethod
    def _open_decision(
        connection: sqlite3.Connection,
        record: InstanceRecord,
        decision: MachineDecisionSpec,
        now: float,
    ) -> None:
        """Store a decision state's waiting card and, with a timeout, its deadline.

        The card waits in the journal like a deadline's, so it survives a restart.
        With no ``show`` it shows the state's data: what the way in carried, the
        machine input until a transition carries data.
        """
        wait = decision.wait
        shown = wait.show
        if shown is None:
            shown = record.payload
        if shown is None:
            shown = RunsTable.read_request(connection, record.run_id).input
        due = None if wait.timeout_seconds is None else now + wait.timeout_seconds
        MachinesTable.open_decision(
            connection,
            DecisionRecord(
                run_id=record.run_id, entry=record.entry, state=record.state, due=due
            ),
            schema=wait.schema_,
            prompt=wait.prompt,
            show=reviewed_preview(shown),
        )
        MachinesTable.fact(
            connection,
            record.run_id,
            record.entry,
            status="decision_requested",
            source="internal",
            at=now,
        )

    def _answer_decision(
        self,
        record: InstanceRecord,
        decision: MachineDecisionSpec,
        answer: JsonObject,
        *,
        principal: str,
        submitted: JsonValue,
        request: WaitControlRequest | None = None,
    ) -> WaitControlResponse:
        """Record the answer of the current decision state: its receipt and its card.

        One write closes the card with the receipt as its audit, stores the receipt
        for a replay and sets the answer as the entry's outcome; the shared rules
        then route it. ``request`` is absent when the timeout answers.
        """
        route = decision_event(decision, answer)
        now = time.time()
        with self.op._state_store.transaction() as connection:
            card = MachinesTable.decision_card(connection, record.run_id, record.entry)
        assert card is not None
        receipt = WaitReceipt(
            receipt_id=uuid4().hex,
            run_id=record.run_id,
            address=f"decision:e{record.entry}.{record.state}",
            principal=principal,
            accepted_at=datetime.fromtimestamp(now, UTC),
            reviewed=card["show"],
            schema_digest=_digest(decision.wait.schema_),
            payload_digest=_digest(submitted),
        )
        response = WaitControlResponse(receipt=receipt)
        record.outcome, record.internal_event = answer, route

        def write(connection: sqlite3.Connection) -> None:
            MachinesTable.close_decisions(
                connection,
                record.run_id,
                record.entry,
                audit=receipt.model_dump(mode="json"),
                answer=reviewed_preview(answer),
                route=route,
                timed_out=request is None,
            )
            if request is not None:
                connection.execute(
                    "INSERT INTO wait_receipts VALUES (?, 'decision', ?, ?, ?, ?)",
                    (
                        record.run_id,
                        request.address,
                        request.idempotency_key,
                        request_wire(request),
                        response.model_dump_json(),
                    ),
                )
            MachinesTable.fact(
                connection,
                record.run_id,
                record.entry,
                status="decided" if request is not None else "decision_timed_out",
                event=route,
                receipt_id=receipt.receipt_id,
                source="external" if request is not None else "timer",
                principal=principal,
                at=now,
            )

        # The answer is durable before the machine moves or the caller hears of it.
        self._commit(record, write, RunStatus.WAITING)
        return response

    def _decide(self, command: Decide) -> WaitControlResponse:
        request = command.request
        if not request.idempotency_key:
            raise WaitRefusalError("idempotency_key_required", 422)
        record = self._load(command.run_id)
        with self.op._state_store.transaction() as connection:
            replay = connection.execute(
                "SELECT request_json, response_json FROM wait_receipts WHERE run_id=? "
                "AND scope='decision' AND address=? AND idempotency_key=?",
                (record.run_id, request.address, request.idempotency_key),
            ).fetchone()
        if replay is not None:
            if not same_request(replay["request_json"], request):
                raise WaitRefusalError("idempotency_conflict", 409)
            self._drive(record)
            return WaitControlResponse.model_validate_json(replay["response_json"])
        if record.phase in {"final", "closed"}:
            raise WaitRefusalError("run_closed", 409)
        spec = self._current_spec(record, required=True)
        assert spec is not None
        named = decision_state_address(spec, request.address)
        if named is None:
            raise WaitRefusalError("not_a_decision", 422)
        name, exact = named
        entry = record.entry if exact is None else exact
        if record.phase == "waiting":
            with self.op._state_store.transaction() as connection:
                due = MachinesTable.decision_due(connection, record.run_id, record.entry)
            if due is not None and due <= time.time():
                # The timeout passed before this answer: the system's answer stands.
                self._drive(record)
                record = self._load(command.run_id)
        with self.op._state_store.transaction() as connection:
            card = MachinesTable.decision_card(connection, record.run_id, entry)
        if entry != record.entry or record.state != name or card is None:
            # Not where the machine waits now: an entry it left is closed for good,
            # and a state it is not in takes no answer yet.
            raise WaitRefusalError(
                "not_armed"
                if exact is None or card is None
                else "already_resolved_or_withdrawn",
                409,
            )
        if card["state"] != "waiting" or record.phase != "waiting":
            raise WaitRefusalError("already_resolved_or_withdrawn", 409)
        descriptor, root = self.op._registry.resolve_source(record.machine)
        try:
            # The answer is checked once, here, against the model the state declares.
            answer = validate_native(descriptor, root, "decision", request.payload, state=name)
        except (MachineDefinitionUnavailableError, FileNotFoundError) as exc:
            self._definition_unavailable(record, str(exc))
            raise WaitRefusalError("definition_unavailable", 409) from exc
        except (MachineValidationProcessError, TimeoutExpired) as exc:
            # The validator failed, not the answer: nothing is recorded, ask again.
            raise WaitRefusalError("coordinator_unavailable", 503) from exc
        assert isinstance(answer, dict)
        response = self._answer_decision(
            record,
            spec.states[name].decision,
            answer,
            principal=self.op._principal_name,
            submitted=request.payload,
            request=request,
        )
        self._drive(record)
        return response

    @staticmethod
    def _take_way_out(
        connection: sqlite3.Connection,
        run_id: str,
        entry: int,
        fired: TimerRecord | None,
        consumed_receipt: str | None,
        event: str | None,
        now: float,
    ) -> None:
        """Record the deadline fired or the event consumed by the way out of an entry."""
        if fired is not None:
            MachinesTable.write_timer(connection, fired)
            MachinesTable.fact(
                connection,
                run_id,
                fired.entry,
                status="timer_fired",
                source="timer",
                reason=fired.reason,
                at=now,
            )
        if consumed_receipt is not None:
            connection.execute(
                "DELETE FROM wait_inbox WHERE run_id=? AND receipt_id=?",
                (run_id, consumed_receipt),
            )
            MachinesTable.fact(
                connection,
                run_id,
                entry,
                status="consumed",
                receipt_id=consumed_receipt,
                event=event,
                at=now,
            )

    def resolve(self, selector: str, fields: dict[str, JsonValue]) -> str:
        descriptor = self.op._registry.resolve(selector)
        if not descriptor.key_fields:
            raise ValueError("Workflow does not declare a run key")
        key = self.key_fields(descriptor.workflow_id, fields)
        with self.op._state_store.transaction() as connection:
            existing = MachinesTable.find(connection, descriptor.workflow_id, key)
        if existing is None:
            raise UnknownRunKeyError(f"No run of {descriptor.display_name} has this key")
        return existing

    def key_fields(self, selector: str, values: dict[str, JsonValue]) -> list[JsonValue]:
        descriptor, root = self.op._registry.resolve_source(selector)
        return TypeAdapter(list[JsonValue]).validate_python(
            validate_native(descriptor, root, "key", values)
        )

    def _start_keyed_flow(self, command: Start) -> str:
        descriptor, root = self.op._registry.resolve_source(command.selector)
        values = command.request.input or {}
        key = self.key_fields(descriptor.workflow_id, values)
        existing, released = self.key_start(descriptor.workflow_id, key)
        if existing is not None:
            return existing
        # Key fields were accepted by the canonical SDK identity boundary. Reuse
        # those exact values before strict full-input validation on a NEW key.
        values = {**values, **dict(zip(descriptor.key_fields, key))}
        values = TypeAdapter(dict[str, JsonValue]).validate_python(
            validate_native(descriptor, root, "input", values)
        )
        from .run_input_capture import capture_keyed_input

        captured = capture_keyed_input(command.request.model_copy(update={"input": values}))
        return self.op.start_run(
            command.selector,
            command.trigger,
            run_id=command.run_id,
            input=captured.input,
            context=captured.context,
            input_files=captured.input_files,
            _key_claim=key,
            _key_release=released,
        )

    def key_start(
        self, workflow_id: str, key: list[JsonValue]
    ) -> tuple[str | None, str | None]:
        """What a start of this key does: (run to return, run whose key it releases).

        The key's current run is returned unless the shared rule lets its status be
        started afresh; then the new run's claim releases that run's key.
        """
        with self.op._state_store.transaction() as connection:
            current = MachinesTable.current(connection, workflow_id, key)
        if current is None:
            return None, None
        run_id, status = current
        return (None, run_id) if allows_fresh_start(status) else (run_id, None)

    def _start(self, command: Start) -> str:
        if not self.op._registry.resolve(command.selector).machine_spec_json:
            return self._start_keyed_flow(command)
        descriptor, spec = self._descriptor(command.selector)
        values = command.request.input or {}
        key = self.key_fields(descriptor.workflow_id, values)
        existing, released = self.key_start(descriptor.workflow_id, key)
        if existing is not None:
            return existing
        _, root = self.op._registry.resolve_source(command.selector)
        # Key fields were accepted by the canonical SDK identity boundary. Reuse
        # those exact values before strict full-input validation on a NEW key.
        values = {**values, **dict(zip(descriptor.key_fields, key))}
        values = TypeAdapter(dict[str, JsonValue]).validate_python(
            validate_native(descriptor, root, "input", values)
        )
        from .run_input_capture import capture_keyed_input

        captured = capture_keyed_input(command.request.model_copy(update={"input": values}))
        command = Start(
            command.selector, captured, command.run_id, command.trigger, command.reply
        )
        run_id = command.run_id or f"run_{uuid4().hex[:8]}"
        with self.op._lock:
            if run_id in self.op._runs:
                raise ValueError(f"Run {run_id} already exists")
            self.op._runs[run_id] = RunState(
                run_id=run_id,
                flow_name=descriptor.display_name,
                workflow_id=descriptor.workflow_id,
                workflow_display_name=descriptor.display_name,
                triggered_at=time.time(),
                triggered_by=command.trigger,
                project=root.project,
            )
        record = InstanceRecord(
            run_id=run_id,
            machine=descriptor.workflow_id,
            key=key,
            state=spec.initial,
            entry=1,
            spec=spec,
        )
        self._enter(record, request=command.request, release_key=released)
        return run_id

    def _retry_from(self, command: RetryFrom) -> str:
        """A new run of the source's key, entered at the chosen entry's state and data.

        The source run stays as it is, readable by its ID. The new run starts at
        entry 1 with the source's input and the current definition; the source's
        queued events, timers and receipts are not carried over.
        """
        source = self._load(command.run_id)
        number = source.entry if command.entry is None else command.entry
        _, spec = self._descriptor(source.machine)
        with self.op._state_store.transaction() as connection:
            current = MachinesTable.current(connection, source.machine, source.key)
            chosen = (
                MachinesTable.entry(connection, source.run_id, number)
                if 1 <= number <= source.entry
                else None
            )
            request = RunsTable.read_request(connection, source.run_id)
        refusal = retry_from_refusal(
            status=source.run_status.value,
            newest=current is not None and current[0] == source.run_id,
            entry=number,
            last_entry=source.entry,
            recorded=chosen is not None and chosen.data is not None,
            state_exists=chosen is not None and chosen.state in spec.states,
        )
        if refusal is not None:
            raise WaitRefusalError(refusal, 422 if refusal == "entry_not_visited" else 409)
        assert chosen is not None
        # The last entry's data is the run's current data, also for a run recorded
        # before entries kept theirs.
        payload = source.payload if chosen.data is None else chosen.data.payload
        received = source.received if chosen.data is None else chosen.data.received
        run_id = f"run_{uuid4().hex[:8]}"
        descriptor, root = self.op._registry.resolve_source(source.machine)
        with self.op._lock:
            self.op._runs[run_id] = RunState(
                run_id=run_id,
                flow_name=descriptor.display_name,
                workflow_id=descriptor.workflow_id,
                workflow_display_name=descriptor.display_name,
                triggered_at=time.time(),
                triggered_by=command.trigger,
                project=root.project,
            )
        source.retried_by = RetryLink(run_id=run_id, entry=number)
        record = InstanceRecord(
            run_id=run_id,
            machine=source.machine,
            key=source.key,
            state=chosen.state,
            entry=1,
            spec=spec,
            payload=payload,
            received=received,
            retry_of=RetryLink(run_id=source.run_id, entry=number),
        )
        self._enter(record, request=request, release_key=source.run_id, linked=source)
        return run_id

    @staticmethod
    def _handled(spec: MachineSpec, state: str) -> tuple[str, ...]:
        """The outside events a state handles: by a transition or by a reaction."""
        declaration = spec.states[state]
        return handled_events(
            (edge.event for edge in declaration.transitions),
            declaration.reactions,
            # The answers of a decision state are given by deciding, never sent.
            () if declaration.decision is None else declaration.decision.routes,
        )

    def _validate_event(self, record: InstanceRecord, name: str, payload: JsonValue) -> None:
        state = record.spec.states[record.state]
        # The event's transition, or its reaction: one event is never both.
        edge = next(
            (edge for edge in (*state.transitions, *state.reactions) if edge.event == name),
            None,
        )
        if edge is None and name not in state.defer:
            return
        if edge is not None and edge.payload_schema is None:
            if payload not in ({}, None):
                raise WaitRefusalError("event_payload_must_be_empty", 422)
        else:
            descriptor, root = self.op._registry.resolve_source(record.machine)
            validate_native(descriptor, root, "event", payload, state=record.state, event=name)

    def _defer_inbox_validation(
        self, record: InstanceRecord, summary: str, *, failures: int = 0
    ) -> None:
        retry = self._inbox_retries.setdefault(record.run_id, DefinitionRetry())
        if failures >= 3:
            retry.next_at = float("inf")
            summary = (
                "validation_retry_limit: " + summary + "; repair source and retry state entry"
            )
            self._definition_unavailable(record, summary, reason="validation_retry_limit")
            return
        retry.next_at = time.monotonic() + retry.delay
        retry.delay = min(60.0, retry.delay * 2)
        self._definition_unavailable(record, summary)

    def _recover_inbox(self, record: InstanceRecord) -> bool:
        """Finish deferred validation; one backoff wake, never discard a crashed receipt."""
        retry = self._inbox_retries.get(record.run_id)
        if retry is not None and time.monotonic() < retry.next_at:
            if retry.next_at == float("inf"):
                self._definition_unavailable(
                    record,
                    "validation_retry_limit: repair source and retry state entry",
                    reason="validation_retry_limit",
                )
            else:
                self._definition_unavailable(record, "Validation recovery pending")
            return False
        with self.op._state_store.transaction() as connection:
            inbox = MachinesTable.inbox(connection, record.run_id)
            pending = {
                row[0]
                for row in connection.execute(
                    "SELECT json_extract(record_json, '$.receipt_id') FROM machine_facts "
                    "WHERE run_id=? AND json_extract(record_json, '$.status')='accepted' "
                    "AND json_extract(record_json, '$.reason') "
                    "IN ('definition_unavailable', 'state_missing', 'validation_pending')",
                    (record.run_id,),
                )
            }
            validated = {
                row[0]
                for row in connection.execute(
                    "SELECT json_extract(record_json, '$.receipt_id') FROM machine_facts "
                    "WHERE run_id=? AND json_extract(record_json, '$.status')='validated'",
                    (record.run_id,),
                )
            }
            failures = dict(
                connection.execute(
                    "SELECT json_extract(record_json, '$.receipt_id'), COUNT(*) "
                    "FROM machine_facts WHERE run_id=? "
                    "AND json_extract(record_json, '$.status')='validation_failed' "
                    "AND tseq > COALESCE((SELECT MAX(tseq) FROM machine_facts WHERE run_id=? "
                    "AND json_extract(record_json, '$.status')='validation_retry_reset'), 0) "
                    "GROUP BY json_extract(record_json, '$.receipt_id')",
                    (record.run_id, record.run_id),
                )
            )
        state = record.spec.states[record.state]
        accepts = self._handled(record.spec, record.state)
        for row in inbox:
            if row.receipt_id not in pending - validated:
                continue
            if failures.get(row.receipt_id, 0) >= 3:
                self._defer_inbox_validation(
                    record, f"receipt {row.receipt_id} ({row.event})", failures=3
                )
                return False
            reason = None
            status = "validated"
            if row.event not in accepts and row.event not in state.defer:
                status, reason = "ignored", "not_accepted_by_restored_state"
            else:
                try:
                    self._validate_event(record, row.event, row.payload)
                except (MachineValidationProcessError, TimeoutExpired) as exc:
                    # A crashed or hung validator spends the receipt's budget either way:
                    # three failures stop automatic retries, so repeated 60 s timeouts
                    # cannot keep occupying the machine owner thread.
                    with self.op._state_store.transaction() as connection:
                        MachinesTable.fact(
                            connection,
                            record.run_id,
                            record.entry,
                            status="validation_failed",
                            receipt_id=row.receipt_id,
                            event=row.event,
                            reason=f"{type(exc).__name__}: {exc}"[:2000],
                            at=time.time(),
                        )
                    self._defer_inbox_validation(
                        record,
                        f"receipt {row.receipt_id} ({row.event}): {type(exc).__name__}: {exc}",
                        failures=failures.get(row.receipt_id, 0) + 1,
                    )
                    return False
                except (
                    MachineDefinitionUnavailableError,
                    FileNotFoundError,
                    UnknownWorkflow,
                ) as exc:
                    self._defer_inbox_validation(record, f"{type(exc).__name__}: {exc}")
                    return False
                except ValueError as exc:
                    status, reason = "rejected", str(exc)[:2000]
            with self.op._state_store.transaction() as connection:
                if status != "validated":
                    connection.execute(
                        "DELETE FROM wait_inbox WHERE run_id=? AND receipt_id=?",
                        (record.run_id, row.receipt_id),
                    )
                MachinesTable.fact(
                    connection,
                    record.run_id,
                    record.entry,
                    status=status,
                    event=row.event,
                    receipt_id=row.receipt_id,
                    reason=reason,
                    at=time.time(),
                )
        self._inbox_retries.pop(record.run_id, None)
        return True

    def _send(self, command: Send) -> MachineEventReceipt:
        self.validate_send(command.event, command.payload, command.idempotency_key)
        record = self._load(command.run_id)
        request_json = journal_json(command.payload)
        with self.op._state_store.transaction() as connection:
            # Receipts are deduplicated across every run of the key, so a send repeated
            # after a fresh start answers the earlier run's receipt and never replays
            # onto the new run. One indexed read, as before: the key's runs are few.
            replay = connection.execute(
                "SELECT receipt.request_json, receipt.response_json FROM runs AS run "
                "JOIN wait_receipts AS receipt ON receipt.run_id = run.run_id "
                "WHERE run.workflow_id=? AND run.key=? AND receipt.scope='machine' "
                "AND receipt.address=? AND receipt.idempotency_key=? "
                "ORDER BY run.key_released LIMIT 1",
                (
                    record.machine,
                    canonical_key_json(record.key),
                    command.event,
                    command.idempotency_key,
                ),
            ).fetchone()
        if replay is not None:
            if replay["request_json"] != request_json:
                raise WaitRefusalError("idempotency_conflict", 409)
            self._drive(record)
            return MachineEventReceipt.model_validate_json(replay["response_json"]).model_copy(
                update={"duplicate": True}
            )
        if record.phase in {"final", "closed"}:
            raise WaitRefusalError("run_closed", 409)
        unavailable_reason = None
        validation_failure = None
        try:
            spec = self._current_spec(record, required=True)
        except WaitRefusalError as exc:
            if exc.code == "state_missing" and record.phase != "interrupted":
                raise
            spec = None
            unavailable_reason = exc.code
        # While the definition is unavailable this is durable JSON ingress, not
        # schema acceptance. Validate against the restored native model before
        # the reducer may consume it, and journal any rejection visibly.
        accepted = True
        if spec is not None:
            state = spec.states[record.state]
            accepted = (
                command.event in self._handled(spec, record.state)
                or command.event in state.defer
            )
            try:
                self._validate_event(record, command.event, command.payload)
            except (MachineDefinitionUnavailableError, FileNotFoundError) as exc:
                self._definition_unavailable(record, str(exc))
                spec = None
                unavailable_reason = "definition_unavailable"
                accepted = True
            except (MachineValidationProcessError, TimeoutExpired) as exc:
                # The validator itself failed, not the payload: accept and
                # queue durably, then let inbox recovery retry validation
                # with backoff and show the failure as the run's state.
                validation_failure = f"{type(exc).__name__}: {exc}"
                unavailable_reason = "validation_pending"
                accepted = True
        receipt = MachineEventReceipt(
            receipt_id=uuid4().hex,
            key=command.idempotency_key,
            accepted_at=time.time(),
            duplicate=False,
            status="accepted" if accepted else "ignored",
        )
        with self.op._state_store.transaction() as connection:
            if accepted:
                rows = MachinesTable.inbox(connection, record.run_id)
                if (
                    len(rows) >= 1000
                    or sum(row.size_bytes for row in rows) + len(request_json.encode())
                    > 1_048_576
                ):
                    raise WaitRefusalError("inbox_full", 409)
                connection.execute(
                    "INSERT INTO wait_inbox VALUES (?, ?, ?, ?, ?)",
                    (
                        record.run_id,
                        receipt.receipt_id,
                        command.event,
                        request_json,
                        len(request_json.encode()),
                    ),
                )
            connection.execute(
                "INSERT INTO wait_receipts VALUES (?, 'machine', ?, ?, ?, ?)",
                (
                    record.run_id,
                    command.event,
                    command.idempotency_key,
                    request_json,
                    receipt.model_dump_json(),
                ),
            )
            MachinesTable.fact(
                connection,
                record.run_id,
                record.entry,
                status=receipt.status,
                event=command.event,
                receipt_id=receipt.receipt_id,
                reason=unavailable_reason,
                at=receipt.accepted_at,
            )
            if validation_failure is not None:
                MachinesTable.fact(
                    connection,
                    record.run_id,
                    record.entry,
                    status="validation_failed",
                    receipt_id=receipt.receipt_id,
                    event=command.event,
                    reason=validation_failure,
                    at=receipt.accepted_at,
                )
        if validation_failure is not None:
            self._defer_inbox_validation(record, validation_failure, failures=1)
        # The receipt is durable before publication or driving work.
        with self.op._lock:
            run_status = self.op._runs[record.run_id].status
        self._commit(record, lambda connection: None, run_status)
        self._drive(record)
        return receipt

    def _drive(
        self,
        record: InstanceRecord,
        *,
        manual: bool = False,
        catchup: bool = False,
        restoring: bool = False,
    ) -> None:
        if record.phase != "waiting":
            return
        previous_spec, previous_reason = record.spec, record.reason
        spec = self._current_spec(record)
        if spec is None:
            if record.phase == "waiting":
                self._arm_timers(record, unavailable=True)
            return
        if not self._recover_inbox(record):
            self._arm_timers(record, unavailable=True)
            return
        with self.op._state_store.transaction() as connection:
            timers = MachinesTable.timers(connection, record.run_id, record.entry)
            stored = MachinesTable.ticks(connection, record.run_id, record.entry)
            inbox = MachinesTable.inbox(connection, record.run_id)
            entry = MachinesTable.entry(connection, record.run_id, record.entry)
            # The work that last finished in this entry: its latest reaction run, else
            # the entry hook.
            last = MachinesTable.reaction_runs(
                connection, record.run_id, record.entry, before=None, limit=1
            )
            decision = spec.states[record.state].decision
            # One more read of the run's wait cards, only while it waits at a
            # decision state with no answer yet.
            decision_due = (
                MachinesTable.decision_due(connection, record.run_id, record.entry)
                if decision is not None and record.internal_event is None
                else None
            )
        # A reloaded definition may have lost a reaction. Its tick is dropped, and
        # an event its last run returned is not routed.
        reactions = spec.states[record.state].reactions
        declared = {
            edge.event
            for edge in (*spec.states[record.state].transitions, *reactions)
            if edge.payload_schema is not None
        }
        ticks = [
            tick
            for tick in stored
            if tick.reaction < len(reactions) and reactions[tick.reaction].event is None
        ]
        if last and last[0].reaction >= len(reactions):
            last = []
            record.outcome = record.internal_event = None
        now = time.time()
        if manual:
            # Fire whichever is next, a deadline or a tick.
            pending = [timer.due for timer in timers[:1]] + [tick.due for tick in ticks[:1]]
            if decision_due is not None:
                pending.append(decision_due)
            if not pending:
                raise ValueError("No pending machine timer")
            now = max(now, min(pending))
        if decision is not None and decision_due is not None and decision_due <= now:
            # The timeout passed with no answer: the system gives the declared one,
            # routed like any answer.
            answer = decision_timeout_answer(decision)
            assert answer is not None
            self._answer_decision(
                record,
                decision,
                answer,
                principal="system",
                submitted=answer,
            )
        answered = decision is not None and record.internal_event is not None
        reduction = reduce_machine(
            spec,
            MachineRecord(record.state, record.payload, record.internal_consumed),
            [
                # An event the state declares without data carries none, as in
                # machine.test(): a move then keeps the data already carried.
                BufferedEvent(
                    row.event, row.payload if row.event in declared else None, row.size_bytes
                )
                for row in inbox
            ],
            [(timer.due, timer.target) for timer in timers],
            # A decision state returns its answer, which the shared rules route.
            record.outcome
            if decision is not None
            else event(record.internal_event, record.outcome)
            if record.internal_event
            else record.outcome,
            now,
            work_done=answered or decision is None,
            ticks=[MachineTick(tick.reaction, tick.due, tick.skipped) for tick in ticks],
            busy_since=last[0].started_at if last else entry.entered_at,
            reaction=last[0].reaction if last else None,
        )
        after = [
            TickRecord(
                run_id=record.run_id,
                entry=record.entry,
                reaction=tick.reaction,
                due=tick.due,
                skipped=tick.skipped,
            )
            for tick in reduction.ticks
        ]
        if reduction.finished:
            entry.left_at = time.time()
            entry.disposition = "retained"
            # A final state's entry hook stored its return as the run result when it
            # ended. With no entry hook the run finishes with a null result.
            null_result = (
                self.op._result_store.store(encode_workflow_result(None))
                if spec.states[record.state].work is None
                else None
            )

            def finish(connection: sqlite3.Connection) -> None:
                MachinesTable.write_state_entry(connection, record.run_id, entry)
                MachinesTable.cancel_timers(connection, record.run_id)
                if null_result is not None:
                    RunResultTable.insert(connection, record.run_id, null_result)

            self._commit(record, finish, RunStatus.SUCCESS)
        elif reduction.transition is not None:
            transition = reduction.transition
            old_state_entry = record.entry
            chosen = timers[0] if transition.source == "timer" else None
            if chosen is not None:
                chosen.fired_at = time.time()
                chosen.reason = "manual" if manual else "catchup" if catchup else "due"
            receipt_id = (
                None
                if reduction.consumed_index is None
                else inbox[reduction.consumed_index].receipt_id
            )
            if reduction.exit_work is not None:
                self._start_exit(
                    record,
                    ChosenMove(
                        target=transition.target,
                        event=transition.event,
                        source=transition.source,
                        payload=reduction.record.payload,
                        exit_work=reduction.exit_work,
                    ),
                    chosen,
                    receipt_id,
                )
                return
            # The answer that leaves a decision state goes on to the next entry.
            record.received = (
                record.outcome if answered and transition.source == "internal" else None
            )
            record.state = reduction.record.state
            record.payload = reduction.record.payload
            record.entry += 1
            self._enter(
                record,
                previous=entry,
                consumed_receipt=receipt_id,
                fired=chosen,
                transition=TransitionRecord(
                    **{
                        "from": entry.state,
                        "to": record.state,
                        "event": transition.event,
                        "source": transition.source,
                        "entry": old_state_entry,
                    }
                ),
            )
        elif reduction.reaction is not None:
            self._start_reaction(
                record,
                reduction.reaction,
                after,
                last[0].number if last else 0,
                None if reduction.consumed_index is None else inbox[reduction.consumed_index],
            )
        else:
            consumed_changed = record.internal_consumed != reduction.record.internal_consumed
            record.internal_consumed = reduction.record.internal_consumed
            if sorted(after, key=lambda tick: tick.reaction) != sorted(
                stored, key=lambda tick: tick.reaction
            ):
                # Ticks that fell while the state ran other work were skipped and
                # counted; the tick of a reaction the definition lost is removed.
                with self.op._state_store.transaction() as connection:
                    MachinesTable.stop_ticks(connection, record.run_id)
                    for tick in after:
                        MachinesTable.write_tick(connection, tick)
            # Restarting an idle machine with no new fact must preserve the row,
            # including its per-run revision. Rebuild only the timer heap.
            with self.op._lock:
                run = self.op._runs[record.run_id]
                expected_waits = _open_waits(record.spec.states[record.state])
                changed = (
                    not restoring
                    or previous_spec != record.spec
                    or previous_reason != record.reason
                    or consumed_changed
                    or run.status != RunStatus.WAITING
                    or run.open_waits != expected_waits
                )
            if changed:
                self._commit(record, lambda connection: None, RunStatus.WAITING)
            self._arm_timers(record)

    @staticmethod
    def _stop_ticks(connection: sqlite3.Connection, record: InstanceRecord) -> None:
        """The state's ticks stop; a reaction or exit hook still running is interrupted."""
        MachinesTable.stop_ticks(connection, record.run_id)
        running = MachinesTable.reaction_runs(
            connection, record.run_id, record.entry, before=None, limit=1
        )
        if record.leaving is not None:
            running += (
                MachinesTable.hook_run(connection, record.run_id, record.entry, "exit")[0],
            )
        for run in running:
            if run.ended_at is None:
                run.ended_at = time.time()
                run.outcome = "interrupted"
                MachinesTable.write_hook_run(connection, record.run_id, run)

    def _start_reaction(
        self,
        record: InstanceRecord,
        run: MachineReactionRun,
        ticks: list[TickRecord],
        previous: int,
        consumed: InboxRecord | None,
    ) -> None:
        """Run a reaction's work as "entry N, reaction M", without leaving the state.

        The entry is not re-entered: its record, steps, deadlines and data stay. A
        reaction to an event takes ``consumed`` from the inbox as it starts, so the
        event is used up whatever the outcome; its data is handed to the work after
        the state's data and does not replace it.
        """
        started = HookRunRecord(
            entry=record.entry,
            hook="reaction",
            number=previous + 1,
            reaction=run.reaction,
            tick_at=run.tick_at,
            receipt_id=None if consumed is None else consumed.receipt_id,
            started_at=time.time(),
            skipped_ticks=run.skipped_ticks,
        )
        record.outcome = record.internal_event = None
        record.internal_consumed = False

        def write(connection: sqlite3.Connection) -> None:
            MachinesTable.stop_ticks(connection, record.run_id)
            for tick in ticks:
                MachinesTable.write_tick(connection, tick)
            if consumed is not None:
                connection.execute(
                    "DELETE FROM wait_inbox WHERE run_id=? AND receipt_id=?",
                    (record.run_id, consumed.receipt_id),
                )
                MachinesTable.fact(
                    connection,
                    record.run_id,
                    record.entry,
                    status="consumed",
                    receipt_id=consumed.receipt_id,
                    event=consumed.event,
                    at=started.started_at,
                )
            MachinesTable.write_hook_run(connection, record.run_id, started)

        self.heap = [entry for entry in self.heap if entry[1] != record.run_id]
        heapq.heapify(self.heap)
        self._commit(record, write, RunStatus.PENDING)
        handed = record.model_copy(
            update={
                "hook": HookStart(
                    number=started.number, work=run.work, event_payload=run.payload
                )
            }
        )
        try:
            self.op.start_run(record.machine, run_id=record.run_id, _machine_state_entry=handed)
        except Exception:
            logger.exception(
                "Machine reaction could not start: %s state entry %s reaction %s",
                record.run_id,
                record.entry,
                started.number,
            )
            self.queue.put(
                StateEntryFinished(
                    record.run_id, record.entry, "failed", None, None, started.number
                )
            )

    def _end_hook_run(
        self,
        record: InstanceRecord,
        hook: Literal["reaction", "exit"],
        number: int,
        outcome: Literal["succeeded", "failed", "interrupted"],
        returned_event: str | None = None,
    ) -> None:
        """Record how a reaction run or the exit hook run ended, with its steps.

        A failed or interrupted run leaves the run going: nothing is parked and
        nothing is replayed. After a reaction the machine waits again; after the exit
        hook it moves on, so it stays pending.
        """
        with self.op._state_store.transaction() as connection:
            run, _ = MachinesTable.hook_run(
                connection, record.run_id, record.entry, hook, number
            )
        run.ended_at = time.time()
        run.outcome = outcome
        run.returned_event = returned_event
        snapshot = self.op.get_latest_run_snapshot(
            record.run_id, operator_instance_id=self.op.operator_instance_id
        )
        with self.op._lock:
            live = self.op._runs[record.run_id]
            live.error_code = live.error_step = live.error_message = None
            if outcome == "interrupted":
                # Its steps are kept with the record; none is left looking as if it ran.
                live.nodes = {}
                live.topology = WorkflowTopology()
                live.expansions = {}

        def write(connection: sqlite3.Connection) -> None:
            MachinesTable.write_hook_run(connection, record.run_id, run, snapshot)
            if outcome == "interrupted":
                connection.execute("DELETE FROM run_nodes WHERE run_id=?", (record.run_id,))

        self._commit(record, write, RunStatus.PENDING if hook == "exit" else RunStatus.WAITING)

    def _start_exit(
        self,
        record: InstanceRecord,
        move: ChosenMove,
        fired: TimerRecord | None,
        consumed_receipt: str | None,
    ) -> None:
        """Run the state's exit hook as "entry N, exit", on the state's current data.

        The way out is already chosen and kept on the record: its deadline or event is
        used up now, the state's deadlines and ticks stop, and the move is applied when
        the exit work ends, whatever its outcome. Outside events wait in the inbox.
        """
        started = HookRunRecord(
            entry=record.entry, hook="exit", number=1, started_at=time.time()
        )
        record.leaving = move
        record.outcome = record.internal_event = None

        def write(connection: sqlite3.Connection) -> None:
            self._take_way_out(
                connection,
                record.run_id,
                record.entry,
                fired,
                consumed_receipt,
                move.event,
                started.started_at,
            )
            MachinesTable.cancel_timers(connection, record.run_id, record.entry)
            MachinesTable.stop_ticks(connection, record.run_id)
            MachinesTable.write_hook_run(connection, record.run_id, started)

        self.heap = [entry for entry in self.heap if entry[1] != record.run_id]
        heapq.heapify(self.heap)
        self._commit(record, write, RunStatus.PENDING)
        handed = record.model_copy(
            update={"hook": HookStart(hook="exit", number=1, work=move.exit_work)}
        )
        try:
            self.op.start_run(record.machine, run_id=record.run_id, _machine_state_entry=handed)
        except Exception:
            logger.exception(
                "Machine exit hook could not start: %s state entry %s",
                record.run_id,
                record.entry,
            )
            self.queue.put(
                StateEntryFinished(record.run_id, record.entry, "failed", None, None, exit=True)
            )

    def _apply_move(self, record: InstanceRecord) -> None:
        """Leave the state by the move kept while its exit hook ran; enter the next one."""
        move = record.leaving
        assert move is not None
        with self.op._state_store.transaction() as connection:
            entry = MachinesTable.entry(connection, record.run_id, record.entry)
        old_state_entry = record.entry
        record.leaving = None
        record.state = move.target
        record.payload = move.payload
        record.received = None
        record.entry += 1
        self._enter(
            record,
            previous=entry,
            transition=TransitionRecord(
                **{
                    "from": entry.state,
                    "to": move.target,
                    "event": move.event,
                    "source": move.source,
                    "entry": old_state_entry,
                }
            ),
        )

    def _finished(self, command: StateEntryFinished) -> None:
        record = self._load(command.run_id)
        if record.entry != command.entry or record.phase != "active":
            return
        if command.exit:
            # The exit work's return is shown on its line only; it never routes.
            self._end_hook_run(
                record, "exit", 1, "succeeded" if command.status == "success" else "failed"
            )
            self._apply_move(record)
            return
        if command.reaction is not None:
            succeeded = command.status == "success"
            if succeeded:
                record.outcome, record.internal_event = command.output, command.internal_event
            self._end_hook_run(
                record,
                "reaction",
                command.reaction,
                "succeeded" if succeeded else "failed",
                command.internal_event if succeeded else None,
            )
            self._drive(record)
            return
        with self.op._state_store.transaction() as connection:
            entry = MachinesTable.entry(connection, record.run_id, record.entry)
        entry.snapshot = self.op.get_latest_run_snapshot(
            record.run_id, operator_instance_id=self.op._operator_instance_id
        )
        if command.status == "success":
            record.outcome, record.internal_event = command.output, command.internal_event
            self._commit(
                record,
                lambda connection: MachinesTable.write_state_entry(
                    connection, record.run_id, entry
                ),
                RunStatus.WAITING,
            )
            self._drive(record)
        else:
            run = self.op.get_run(record.run_id)
            assert run is not None
            prefix = f"e{record.entry}."
            step_failed = any(
                node.status == NodeStatus.FAILED
                for node_id, node in run.nodes.items()
                if node_id.startswith(prefix)
            )
            if step_failed:
                # A step of the entry's work failed after its retries: the outcome is
                # known, so the run fails with that step's error, as on Delta and in
                # machine.test().
                status = RunStatus.FAILED
            else:
                # The work never reported a step outcome (its code would not load or
                # its process was lost): the outcome is unknown, so hold the run for a
                # Retry entry, as after a restart.
                record.reason = "outcome_unknown"
                if command.error is not None:
                    record.error = command.error[:_ENTRY_ERROR_LIMIT]
                entry.disposition = "indeterminate"
                status = RunStatus.WAITING

            def finish(connection: sqlite3.Connection) -> None:
                MachinesTable.write_state_entry(connection, record.run_id, entry)
                if status == RunStatus.FAILED:
                    MachinesTable.cancel_timers(connection, record.run_id)
                self._stop_ticks(connection, record)

            self._commit(record, finish, status)

    def _restart(self) -> None:
        with self.op._state_store.transaction() as connection:
            records = MachinesTable.all(connection)

        def next_due(record: InstanceRecord) -> float:
            state = record.spec.states.get(record.state)
            with self.op._state_store.transaction() as connection:
                timers = MachinesTable.timers(connection, record.run_id, record.entry)
                decision_due = (
                    MachinesTable.decision_due(connection, record.run_id, record.entry)
                    if state is not None and state.decision is not None
                    else None
                )
            dues = [timer.due for timer in timers[:1]]
            if decision_due is not None:
                dues.append(decision_due)
            return min(dues, default=float("inf"))

        for record in sorted(records, key=next_due):
            if record.leaving is not None and record.phase == "active":
                with self.op._state_store.transaction() as connection:
                    run, _ = MachinesTable.hook_run(
                        connection, record.run_id, record.entry, "exit"
                    )
                if run.ended_at is None:
                    # An exit hook cut short by the stop is not replayed.
                    self._end_hook_run(record, "exit", 1, "interrupted")
                self._apply_move(record)
                continue
            with self.op._state_store.transaction() as connection:
                parked = record.run_id in RunCallsTable.parents(connection)
                running = [
                    run
                    for run in MachinesTable.reaction_runs(
                        connection, record.run_id, record.entry, before=None, limit=1
                    )
                    if run.ended_at is None and record.phase == "active"
                ]
            if running:
                # A reaction cut short by the stop is not replayed; the run carries on.
                self._end_hook_run(record, "reaction", running[0].number, "interrupted")
                self._drive(record, catchup=True)
                continue
            if parked:
                continue
            state = record.spec.states.get(record.state)
            if record.phase == "active" and state is not None and state.decision is not None:
                # Stopped between entering a decision state and waiting at it:
                # nothing ran, so it waits now, its card already stored.
                self._finished(
                    StateEntryFinished(record.run_id, record.entry, "success", None, None)
                )
                continue
            if record.phase == "active":
                with self.op._state_store.transaction() as connection:
                    called = (
                        connection.execute(
                            "SELECT 1 FROM run_waits WHERE child_run_id=? LIMIT 1",
                            (record.run_id,),
                        ).fetchone()
                        is not None
                    )
                record.reason = "outcome_unknown"
                with self.op._state_store.transaction() as connection:
                    entry = MachinesTable.entry(connection, record.run_id, record.entry)
                entry.disposition = "indeterminate"
                entry.snapshot = self.op.get_latest_run_snapshot(
                    record.run_id, operator_instance_id=self.op.operator_instance_id
                )

                def park(connection: sqlite3.Connection) -> None:
                    MachinesTable.write_state_entry(connection, record.run_id, entry)
                    self._stop_ticks(connection, record)

                self._commit(record, park, RunStatus.FAILED if called else RunStatus.WAITING)
            elif record.phase == "waiting":
                self._drive(record, catchup=True, restoring=True)

    def _publish_family(self, parent_id: str, started: RunStart) -> None:
        """Show a new link in both runs' summaries; run_links stays the record.

        Each link is a new (parent, node) row, so the parent's count only grows by one.
        """
        notifications = []
        with self.op._lock:
            parent = self.op._runs.get(parent_id)
            if parent is not None:
                parent.child_run_count += 1
                notifications.append(self.op._publish_run_locked(parent))
            child = self.op._runs.get(started.run_id)
            if started.created and child is not None and child.parent_run_id is None:
                child.parent_run_id = parent_id
                notifications.append(self.op._publish_run_locked(child))
        for notification in notifications:
            self.op._wait_for_notifications(notification)

    def _step(self, request: MachineStepRequest) -> HostStepOutput:
        if not request.enabled:
            return None
        if isinstance(request.spec, RunOpSpec):
            with self.op._state_store.transaction() as connection:
                previous = RunCallsTable.start(
                    connection, request.parent_run_id, request.node_id
                )
            if previous is not None:
                return previous
            import hashlib

            with self.op._lock:
                project = self.op._runs[request.parent_run_id].project
            # A name means the caller's own project first, as on Avalanche Cloud.
            try:
                descriptor = self.op._registry.resolve(request.target, project)
            except UnknownWorkflow:
                descriptor = self.op._registry.resolve(request.target)
            values = request.input or {}
            key = (
                self.key_fields(descriptor.workflow_id, values)
                if descriptor.key_fields
                else None
            )
            existing = (
                self.key_start(descriptor.workflow_id, key)[0] if key is not None else None
            )
            proposed = (
                "run_" + hashlib.sha256(request.idempotency_key.encode()).hexdigest()[:32]
            )
            existing = existing or (proposed if self.op.get_run(proposed) is not None else None)
            if existing is not None:
                run_id = existing
            elif descriptor.machine_spec_json or descriptor.key_fields:
                run_id = self._start(
                    Start(
                        descriptor.workflow_id,
                        RunRequest(input=values),
                        proposed,
                        TriggerKind.API,
                        Future(),
                    )
                )
            else:
                run_id = self.op.start_run(
                    descriptor.workflow_id,
                    TriggerKind.API,
                    input=values,
                    run_id=proposed,
                )
            with self.op._state_store.transaction() as connection:
                read_state = connection.execute(
                    "SELECT read_state FROM runs WHERE run_id=?", (run_id,)
                ).fetchone()[0]
            started = RunStart(
                run_id=run_id,
                key=key,
                created=existing is None or run_id == proposed,
                read_state=read_state,
            )
            with self.op._state_store.transaction() as connection:
                RunCallsTable.link(connection, request.parent_run_id, request.node_id, started)
            self._publish_family(request.parent_run_id, started)
            parent = self.op.get_run(request.parent_run_id)
            with self.op._lock:
                handle = self.op._active_runs.get(request.parent_run_id)
                cancelled = (
                    parent.status == RunStatus.CANCELLED
                    or handle is not None
                    and handle.cancel_event.is_set()
                )
            if cancelled and started.created:
                self._cancel_created_child(started.run_id)
            return started
        descriptor, spec = self._descriptor(request.spec.machine)
        if isinstance(request.key, str):
            run_id = request.key
            record = self._load(run_id)
            if record.machine != descriptor.workflow_id:
                raise ValueError("Run does not belong to the selected machine")
        else:
            if request.key is None or len(request.key) != len(spec.key_fields):
                raise ValueError("Machine key has the wrong number of fields")
            run_id = self.resolve(
                request.spec.machine, dict(zip(spec.key_fields, request.key, strict=True))
            )
        return self._send(
            Send(run_id, request.event, request.payload, request.idempotency_key, Future())
        )

    def _next_command(self, timeout: float | None) -> Command:
        if self._deferred:
            remaining = self._deferred[0][0] - time.monotonic()
            if remaining <= 0:
                return self._deferred.popleft()[1]
            timeout = remaining if timeout is None else min(timeout, remaining)
        try:
            return self.queue.get(timeout=timeout)
        except queue.Empty:
            if self._deferred and self._deferred[0][0] <= time.monotonic():
                return self._deferred.popleft()[1]
            raise

    def _cancel_created_child(self, run_id: str) -> None:
        self.op._cancel_run_process(run_id)
        with self.op._state_store.transaction() as connection:
            machine = MachinesTable.load(connection, run_id)
        if machine is not None and machine.phase not in {"closed", "final"}:

            def cancel(connection: sqlite3.Connection) -> None:
                MachinesTable.cancel_timers(connection, run_id)
                self._stop_ticks(connection, machine)

            self._commit(machine, cancel, RunStatus.CANCELLED)

    def _arm_run_wait(self, request: MachineStepRequest, reply: Future[HostStepOutput]) -> None:
        if not request.enabled:
            reply.set_result(None)
            return
        with self.op._state_store.transaction() as connection:
            RunCallsTable.arm(connection, request)
        self.run_waiters[(request.parent_run_id, request.node_id)] = reply
        self._resolve_run_waits()

    def _resolve_run_waits(self) -> float | None:
        """Repair terminal-before-subscribe and latch once, on the single owner."""
        with self.op._state_store.transaction() as connection:
            rows = [
                connection.execute(
                    "SELECT * FROM run_waits WHERE parent_run_id=? AND node_id=?", address
                ).fetchone()
                for address in tuple(self.run_waiters)
            ]
        deadline = None
        for row in rows:
            address = (row["parent_run_id"], row["node_id"])
            parent = self.op.get_run(row["parent_run_id"])
            if parent is None or parent.status in TERMINAL_RUN_STATUSES:
                self.run_waiters.pop(address, None)
                continue
            response = (
                MachineStepResponse.model_validate_json(row["response_json"])
                if row["response_json"] is not None
                else None
            )
            if response is None:
                child = self.op.get_run(row["child_run_id"])
                assert child is not None
                if child.status == RunStatus.WAITING:
                    with self.op._state_store.transaction() as connection:
                        machine = MachinesTable.load(connection, child.run_id)
                    if machine is not None and machine.reason == "outcome_unknown":
                        self._commit(machine, lambda connection: None, RunStatus.FAILED)
                        child = self.op.get_run(child.run_id)
                        assert child is not None
                code = None
                detail = ""
                output = None
                if child.status == RunStatus.SUCCESS:
                    try:
                        output = RunResult.from_payload(
                            child.run_id, self.op._get_run_result_payload(child.run_id)
                        )
                    except (OSError, RuntimeError, TypeError, ValueError) as exc:
                        code = "child_run_failed"
                        detail = f": result unavailable ({exc})"
                elif child.status == RunStatus.FAILED:
                    code = "child_run_failed"
                elif child.status == RunStatus.CANCELLED:
                    code = "child_run_cancelled"
                elif row["deadline"] is not None and row["deadline"] <= time.time():
                    code = "child_run_timeout"
                else:
                    if row["deadline"] is not None:
                        deadline = (
                            row["deadline"]
                            if deadline is None
                            else min(deadline, row["deadline"])
                        )
                    continue
                response = MachineStepResponse(
                    node_id=row["node_id"],
                    output=output,
                    error=f"{code}: {child.run_id}{detail}" if code is not None else None,
                )
                with self.op._state_store.transaction() as connection:
                    RunCallsTable.latch(connection, row["parent_run_id"], response)
            future = self.run_waiters.pop(address, None)
            if future is not None:
                if response.error is not None:
                    future.set_exception(ValueError(response.error))
                else:
                    future.set_result(response.output)
        return deadline

    def _loop(self) -> None:
        while True:
            self._pass_reloaded = False
            self._immediate_reload = False
            run_deadline = self._resolve_run_waits()
            timeout = None if not self.heap else max(0, self.heap[0][0] - time.time())
            if run_deadline is not None:
                remaining = max(0, run_deadline - time.time())
                timeout = remaining if timeout is None else min(timeout, remaining)
            try:
                command = self._next_command(timeout)
            except queue.Empty:
                # Snapshot due entries before driving: re-armed retries belong to
                # the next pass, and all runs here share this pass's one reload.
                due = []
                now = time.time()
                while self.heap and self.heap[0][0] <= now:
                    due.append(heapq.heappop(self.heap))
                for _, run_id, entry, index in due:
                    try:
                        record = self._load(run_id)
                        if record.phase == "waiting" and record.entry == entry:
                            with self.op._state_store.transaction() as connection:
                                timers = MachinesTable.timers(connection, run_id, entry)
                            if index == -1 or any(
                                timer.timer_index == index for timer in timers
                            ):
                                self._drive(record)
                    except Exception as exc:
                        self.op._record_fatal_error(exc)
                continue
            self._immediate_reload = isinstance(
                command, (Send, Decide, Retry, Restart, MachineStep)
            )
            if isinstance(command, (Send, Decide, Retry, Restart, MachineStep)):
                self._command_queued_at = command.queued_at
            try:
                match command:
                    case Stop(reply=reply):
                        for _, deferred in self._deferred:
                            if isinstance(
                                deferred, (Send, Decide, Retry, Restart, MachineStep)
                            ):
                                deferred.reply.set_exception(
                                    RuntimeError("Machine host stopped")
                                )
                        self._deferred.clear()
                        reply.set_result(None)
                        return
                    case Start():
                        command.reply.set_result(self._start(command))
                    case RetryFrom():
                        command.reply.set_result(self._retry_from(command))
                    case Send():
                        command.reply.set_result(self._send(command))
                    case Decide():
                        command.reply.set_result(self._decide(command))
                    case MachineStep(request=request, reply=reply):
                        if isinstance(request.spec, WaitSpec):
                            self._arm_run_wait(request, reply)
                        else:
                            reply.set_result(self._step(request))
                    case RunChanged():
                        pass  # The next pass repairs all terminal-to-parent deliveries.
                    case StateEntryFinished():
                        self._finished(command)
                    case CatalogReloaded():
                        self._pass_reloaded = True
                        self._last_reload = time.monotonic()
                        with self.op._state_store.transaction() as connection:
                            records = MachinesTable.all(connection)
                        for record in records:
                            if record.phase == "waiting":
                                self._drive(record, catchup=True)
                        catalog_ids = self.op._registry.view.by_id.keys()
                        for machine in self._definition_retries.keys() - catalog_ids:
                            del self._definition_retries[machine]
                    case Restart(reply=reply):
                        self._restart()
                        reply.set_result(None)
                    case Retry(run_id=run_id, reply=reply):
                        record = self._load(run_id)
                        phase = record.phase
                        if phase not in {"interrupted", "waiting", "needs_attention"}:
                            raise ValueError(
                                "Only an interrupted or waiting machine can be retried"
                            )
                        try:
                            self._current_spec(record, reload=True, required=True)
                        except WaitRefusalError:
                            if record.phase == "waiting":
                                self._arm_timers(record, unavailable=True)
                            raise
                        self._inbox_retries.pop(run_id, None)
                        if record.reason == "validation_retry_limit":
                            record.reason = None
                        with self.op._state_store.transaction() as connection:
                            MachinesTable.fact(
                                connection,
                                run_id,
                                record.entry,
                                status="validation_retry_reset",
                                source="internal",
                                at=time.time(),
                            )
                        if phase == "interrupted":
                            with self.op._state_store.transaction() as connection:
                                previous = MachinesTable.entry(connection, run_id, record.entry)
                            record.entry += 1
                            self._enter(record, previous=previous)
                        else:
                            self._drive(record, catchup=True)
                        reply.set_result(None)
                    case Close(run_id=run_id, reply=reply):
                        record = self._load(run_id)
                        if record.phase not in {"closed", "final"}:

                            def cancel(connection: sqlite3.Connection) -> None:
                                MachinesTable.cancel_timers(connection, run_id)
                                MachinesTable.close_decisions(connection, run_id)
                                self._stop_ticks(connection, record)

                            self._commit(record, cancel, RunStatus.CANCELLED)
                        reply.set_result(None)
                    case FireNextTimer(run_id=run_id, reply=reply):
                        self._drive(self._load(run_id), manual=True)
                        reply.set_result(None)
            except DefinitionReloadDeferredError:
                self._deferred.append((self._last_reload + 1.0, command))
            except Exception as exc:
                if isinstance(command, (StateEntryFinished, CatalogReloaded, RunChanged)):
                    self.op._record_fatal_error(exc)
                else:
                    command.reply.set_exception(exc)
