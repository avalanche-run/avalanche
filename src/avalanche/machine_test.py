"""Native-async deterministic machine driver for SDK operator tests.

The synchronous facade runs a private event loop only while driving work; it
never creates a thread. Async callers use test_async/asend/aadvance_time.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections import deque
from collections.abc import Coroutine, Mapping
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter

from .dag import (
    MapFuture,
    Node,
    NodeFuture,
    ParallelTasks,
    Workflow,
    _bind_implicit_parent_results,
    _build_node_binding_plan,
    _collect_implicit_parent_results,
    _inspect_providers,
    _inspect_runtime_params,
    _resolve_input_refs,
    _resolve_to_ref,
    _reverse_graph,
    machine_work_inputs,
)
from .local_waits import LocalPrincipal, Reconcile, WaitReceipt, WaitRefusalError
from .machine_core import (
    MachineReactionRun,
    MachineRecord,
    MachineTick,
    first_ticks,
    reduce_machine,
)
from .machine_host import (
    MachineEventReceipt,
    MachineKey,
    MachinePayload,
    payload_to_json,
)
from .machine_nodes import MachineNode, execute_machine_node
from .machine_spec import MachineDecisionSpec
from .machine_waits import FlowWaits, MachineWaits
from .policies import MAX_GENERATION, Event, NonRetryableError, OutcomeUnknownError, event
from .results import RunResult, encode_workflow_result
from .run_handle import RunHandle
from .run_keys import allows_fresh_start, canonical_json
from .run_steps import (
    ChildRunError,
    RunNode,
    RunStart,
    RunTarget,
    RunWaitNode,
    check_run_wait,
    operation_enabled,
)
from .runtime import BaseInput, RunContext
from .runtime.providers import PROVIDERS
from .skips import (
    SkippedValue,
    StepSkipped,
    bind_skipped_inputs,
    fills_one_input,
)
from .waits import WaitNode

if TYPE_CHECKING:
    from .machine import Machine

LocalValue = BaseModel | JsonValue


class _Pending(Enum):
    HOLD = "hold"


class MachineHistory(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    state: str
    event: str | None
    source: Literal["internal", "external", "timer"] | None


@dataclass(frozen=True)
class MachineReaction:
    """One run of a reaction: "entry N, reaction M" of the state it ran in."""

    state: str
    entry: int
    number: int
    work: str
    # What started it: the fake-clock time of its tick, or the event it handled.
    tick_at: float | None
    skipped_ticks: int
    outcome: Literal["succeeded", "failed"]
    # What the work returned: of a returned event, its name and the data inside it.
    returned_event: str | None
    result: LocalValue
    # Why it failed, as "ErrorType: message"; None when it succeeded.
    error: str | None = None
    event: str | None = None


@dataclass(frozen=True)
class MachineExit:
    """One run of a state's exit hook: "entry N, exit" of the state it left."""

    state: str
    entry: int
    work: str
    # Where the machine went: the state entered next, and the event that led there
    # (None for a deadline).
    target: str
    event: str | None
    outcome: Literal["succeeded", "failed"]
    result: LocalValue
    # Why it failed, as "ErrorType: message"; None when it succeeded.
    error: str | None = None


@dataclass
class _Leaving:
    """The way out of a state, chosen and kept while its exit hook runs."""

    target: str
    event: str | None
    source: Literal["internal", "external", "timer"]
    payload: LocalValue
    work: str


@dataclass
class _RunningReaction:
    run: MachineReactionRun
    number: int
    # The entry hook's step values and waits, put back when the reaction ends.
    entry_work: tuple[dict, dict, set, dict, dict]
    # The data of the event a reaction to an event handles; its work gets it second.
    event_payload: LocalValue = None


class MachineTest:
    # The reaction running now; its steps are "entry N, reaction M".
    _reaction: _RunningReaction | None = None
    # The way out while the exit hook runs; its steps are "entry N, exit".
    _leaving: _Leaving | None = None
    # The answer of the decision state just left: the entry hook's first steps
    # receive it after the state's data, as a reaction's work receives its event.
    _received: LocalValue = None
    # The answer of the current decision state, once given.
    _answer: BaseModel | None = None

    def __init__(
        self,
        machine: Machine,
        input: BaseInput | Mapping[str, JsonValue],
        *,
        stub: Mapping[Node, list[LocalValue]] | None,
        host: InMemoryMachineHost | None = None,
    ) -> None:
        self.host = host if host is not None else InMemoryMachineHost(stub=stub)
        self.machine = machine
        self.spec = machine.spec
        from .references import LocalReferenceBinder, bind_references

        self.input = bind_references(
            machine.input_type.model_validate(input), LocalReferenceBinder()
        )
        self.state = self.spec.initial
        self.history: list[MachineHistory] = []
        # Every reaction run so far, oldest first, across all state entries.
        self.reactions: list[MachineReaction] = []
        # Every exit hook run so far, oldest first.
        self.exits: list[MachineExit] = []
        self.handle: RunHandle[LocalValue] = RunHandle(uuid4().hex)
        self.waits = MachineWaits(self.handle.run_id)
        self.handle.waits = self.waits
        self.host.register(machine)
        address = (machine.builder.__name__, self.host._key(machine.key(self.input)))
        self.host.instances.setdefault(address, self)
        self._stubs = {node: deque(values) for node, values in (stub or {}).items()}
        # Each expanded ava.decision.map, by its step ID: its per-item decisions.
        self._decision_maps: dict[str, tuple[str, ...]] = {}
        self._busy = False
        self._values: dict[str, LocalValue] = {}
        self._payload: LocalValue = None
        self._work_done = False
        self._internal_consumed = False
        self._entry = 0
        self._enter()
        self.host.attach(self)

    @staticmethod
    def _sync[T](coroutine: Coroutine[None, None, T]) -> T:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coroutine)
        coroutine.close()
        raise RuntimeError("use machine.test_async/asend/aadvance_time inside an event loop")

    def _enter(self, received: LocalValue = None) -> None:
        self._entry += 1
        self._received, self._answer = received, None
        declaration = self.spec.states[self.state]
        self.waits.payloads = self.machine.payloads
        self.waits.enter(self.machine.payloads[self.state], declaration.defer)
        self._due = [
            (self.waits.now() + timer.delay_seconds, timer.target)
            for timer in declaration.timers
        ]
        self._values = {}
        self._map_values: dict[str, dict[int, LocalValue]] = {}
        self._holds: set[str] = set()
        self._attempts: dict[str, int] = {}
        self._work_done = False
        self._internal_consumed = False
        # The work that last finished in this entry and what it returned: the entry
        # hook (None) or a reaction, by its position. Ticks start on a fresh grid.
        self._outcome: LocalValue = None
        self._last_reaction: int | None = None
        self._reaction = None
        self._leaving = None
        self._busy_since = self.waits.now()
        self._ticks: tuple[MachineTick, ...] = first_ticks(
            declaration.reactions, self._busy_since
        )
        if declaration.decision is not None:
            self._arm_decision(declaration.decision)
            return
        # With no entry hook nothing runs: no steps, no waits, the state's data unchanged.
        self._arm_work(
            None if declaration.work is None else self.machine.works[declaration.work]
        )

    def _arm_decision(self, decision: MachineDecisionSpec) -> None:
        """Show a decision state's card and start its timeout; nothing runs.

        The card is addressed by the state's name. With no ``show`` it shows the
        state's data: what the way in carried, the machine input until then.
        """
        wait = decision.wait
        if wait.show is None:
            shown = self.input if self._payload is None else self._payload
            wait = wait.model_copy(update={"show": payload_to_json(shown)})
        self.handle.node_aliases = {}
        self.waits.add_state_entry_waits(
            {self.state: (wait, self.machine.decisions[self.state])}
        )
        self.waits.arm(self.state)

    def _arm_work(self, work: Workflow | None) -> None:
        self.handle.node_aliases = (
            {} if work is None else {slug: name for name, slug in work.node_slugs.items()}
        )
        self.waits.add_state_entry_waits(
            {}
            if work is None
            else {
                name: (ref.node.spec, ref.node.model)
                for name, ref in work.nodes.items()
                if isinstance(ref.node, WaitNode)
            }
        )

    def _start_reaction(self, run: MachineReactionRun, event_payload: LocalValue) -> None:
        """Run a reaction's work on the state's data, without entering the state again."""
        self._reaction = _RunningReaction(
            run,
            sum(reaction.entry == self._entry for reaction in self.reactions) + 1,
            (
                self._values,
                self._map_values,
                self._holds,
                self._attempts,
                self.handle.node_aliases,
            ),
            event_payload,
        )
        self._values, self._map_values, self._holds, self._attempts = {}, {}, set(), {}
        self._busy_since = self.waits.now()
        self._arm_work(self.work)

    async def _run_reaction(self) -> bool:
        """Drive the running reaction; False while one of its steps still waits."""
        reaction = self._reaction
        assert reaction is not None
        work = self.work
        result: LocalValue = None
        error: str | None = None
        try:
            if not await self._run_work():
                return False
            result = work.validate_output(self._output(work.returns))
        except Exception as exc:
            # A reaction that fails after its retries leaves the run going.
            cause = exc.exceptions[0] if isinstance(exc, ExceptionGroup) else exc
            error = f"{type(cause).__name__}: {cause}"
        named = isinstance(result, Event) and result.name is not None
        self.reactions.append(
            MachineReaction(
                state=self.state,
                entry=self._entry,
                number=reaction.number,
                work=reaction.run.work,
                tick_at=reaction.run.tick_at,
                skipped_ticks=reaction.run.skipped_ticks,
                event=reaction.run.event,
                outcome="succeeded" if error is None else "failed",
                returned_event=result.name if named else None,
                result=result.output if named else result,
                error=error,
            )
        )
        (
            self._values,
            self._map_values,
            self._holds,
            self._attempts,
            self.handle.node_aliases,
        ) = reaction.entry_work
        self._reaction = None
        self._outcome, self._last_reaction = result, reaction.run.reaction
        return True

    async def _run_exit(self) -> bool:
        """Drive the exit hook, then take the kept way out whatever its outcome.

        False while one of its steps still waits. Its return is recorded only: it
        never routes.
        """
        leaving = self._leaving
        assert leaving is not None
        work = self.work
        result: LocalValue = None
        error: str | None = None
        try:
            if not await self._run_work():
                return False
            result = work.validate_output(self._output(work.returns))
        except Exception as exc:
            # A failing exit hook is recorded and the machine still moves on.
            cause = exc.exceptions[0] if isinstance(exc, ExceptionGroup) else exc
            error = f"{type(cause).__name__}: {cause}"
        self.exits.append(
            MachineExit(
                state=self.state,
                entry=self._entry,
                work=leaving.work,
                target=leaving.target,
                event=leaving.event,
                outcome="succeeded" if error is None else "failed",
                result=result,
                error=error,
            )
        )
        self._transition(leaving.target, leaving.event, leaving.source, leaving.payload)
        return True

    def send(
        self, name: str, payload: BaseModel | dict[str, JsonValue] | None = None
    ) -> WaitReceipt:
        receipt = self.handle.send_event(
            name,
            {} if payload is None else payload,
            idempotency_key=uuid4().hex,
        )
        if not self._busy:
            self._sync(self._drive_and_wake())
        return receipt

    async def asend(
        self,
        name: str,
        payload: BaseModel | dict[str, JsonValue] | None = None,
    ) -> WaitReceipt:
        receipt = self.handle.send_event(
            name,
            {} if payload is None else payload,
            idempotency_key=uuid4().hex,
        )
        if not self._busy:
            await self._drive_and_wake()
        return receipt

    def decide(
        self,
        node: str,
        payload: BaseModel | dict[str, JsonValue],
        *,
        reason: str,
    ) -> WaitReceipt:
        receipt = self.handle.decide(node, payload, reason=reason, idempotency_key=uuid4().hex)
        if not self._busy:
            self._sync(self._drive_and_wake())
        return receipt

    async def adecide(
        self,
        node: str,
        payload: BaseModel | dict[str, JsonValue],
        *,
        reason: str,
    ) -> WaitReceipt:
        receipt = self.handle.decide(node, payload, reason=reason, idempotency_key=uuid4().hex)
        if not self._busy:
            await self._drive_and_wake()
        return receipt

    def advance_time(self, duration: timedelta) -> None:
        self.handle.advance_time(duration)
        if not self._busy:
            self._sync(self._drive_and_wake())

    async def aadvance_time(self, duration: timedelta) -> None:
        self.handle.advance_time(duration)
        if not self._busy:
            await self._drive_and_wake()

    async def _drive_and_wake(self) -> None:
        await self._drive()
        await self.host.wake_parents()

    def _transition(
        self,
        target: str,
        name: str | None,
        source: Literal["internal", "external", "timer"],
        payload: LocalValue,
        received: LocalValue = None,
    ) -> None:
        self.history.append(MachineHistory(state=self.state, event=name, source=source))
        if payload is not None:
            self._payload = payload
        self.state = target
        # Cancels old timers and drops unaccepted buffered events.
        self._enter(received)

    async def _drive(self) -> None:
        if self._busy or self.handle.done():
            return
        self._busy = True
        try:
            while True:
                if self.handle.cancel_requested():
                    self.handle._execution_receipts.cancel()
                    self.handle._future.cancel()
                    return
                if self._leaving is not None:
                    if not await self._run_exit():
                        return
                    continue
                declaration = self.spec.states[self.state]
                if declaration.work is not None and not self._work_done:
                    if not await self._run_work():
                        return
                    self._work_done = True
                    work = self.machine.works[declaration.work]
                    self._outcome = work.validate_output(self._output(work.returns))
                    if self.handle.cancel_requested():
                        continue
                if (
                    declaration.decision is not None
                    and not self._work_done
                    and self.waits.resolved(self.state)
                ):
                    # Answered, by a person or by the timeout. The shared rules route
                    # the answer; the next entry's first steps receive it.
                    self._answer = self.waits.result(self.state)
                    assert self._answer is not None
                    self._outcome = self._answer.model_dump(mode="json")
                    self._work_done = True
                if self._reaction is not None and not await self._run_reaction():
                    return
                result = self._outcome
                reduction = reduce_machine(
                    self.spec,
                    MachineRecord(self.state, self._payload, self._internal_consumed),
                    tuple(self.waits.buffer),
                    self._due,
                    result,
                    self.waits.now(),
                    work_done=self._work_done,
                    ticks=self._ticks,
                    busy_since=self._busy_since,
                    reaction=self._last_reaction,
                )
                if reduction.finished:
                    self.history.append(
                        MachineHistory(state=self.state, event=None, source=None)
                    )
                    self.handle._set_execution_receipts(())
                    # The run result is the final entry hook's return; of a returned
                    # event, the data inside it. None for a state with no entry hook.
                    named = isinstance(result, Event) and result.name is not None
                    self.handle._future.set_result(result.output if named else result)
                    return
                self._internal_consumed = reduction.record.internal_consumed
                self._ticks = reduction.ticks
                if reduction.reaction is not None:
                    event_payload: LocalValue = None
                    if reduction.consumed_index is not None:
                        # The event is used up as its reaction starts, whatever the outcome.
                        consumed = self.waits.consume()
                        assert consumed is not None
                        event_payload = consumed.payload
                    self._start_reaction(reduction.reaction, event_payload)
                    continue
                transition = reduction.transition
                if transition is None:
                    return
                payload = transition.payload
                if reduction.consumed_index is not None:
                    # The inbox adapter validates a formerly deferred payload at consumption.
                    consumed = self.waits.consume()
                    assert consumed is not None
                    payload = consumed.payload
                if reduction.exit_work is not None:
                    # The way out is chosen; the exit hook runs on the state's data
                    # first, and the move is taken when it ends.
                    self._leaving = _Leaving(
                        transition.target,
                        transition.event,
                        transition.source,
                        payload,
                        reduction.exit_work,
                    )
                    self._values, self._map_values, self._holds, self._attempts = (
                        {},
                        {},
                        set(),
                        {},
                    )
                    self._arm_work(self.work)
                    continue
                self._transition(
                    transition.target,
                    transition.event,
                    transition.source,
                    payload,
                    # Only the answer hands itself on; an outside event that leaves
                    # a decision state withdraws its card.
                    self._answer if transition.source == "internal" else None,
                )
        except Exception as exc:
            self.handle._execution_receipts.set_exception(exc)
            self.handle._future.set_exception(exc)
            raise
        finally:
            self._busy = False

    def _output(self, value):
        if isinstance(value, NodeFuture):
            target = value.chain_end
            if isinstance(target, ParallelTasks):
                return tuple(self._item_output(branch) for branch in target.branches)
            return _resolve_to_ref(target, self._values)
        if isinstance(value, tuple):
            return tuple(self._item_output(item) for item in value)
        return value

    def _item_output(self, value):
        """One returned value of several: a skipped step's is None, as on run()."""
        output = self._output(value)
        return None if isinstance(output, SkippedValue) else output

    @property
    def work(self) -> Workflow:
        """The work running now: the exit hook's, a reaction's, else the entry hook's."""
        if self._leaving is not None:
            return self.machine.works[self._leaving.work]
        if self._reaction is not None:
            return self.machine.works[self._reaction.run.work]
        return self.machine.works[self.spec.states[self.state].work]

    def _event_data(self) -> LocalValue:
        """What a first step of the running work receives after the state's data.

        A reaction to an event gets the event's data; the entry hook of a state
        entered from a decision state gets the answer; the exit hook gets nothing.
        """
        if self._leaving is not None:
            return None
        if self._reaction is not None:
            return self._reaction.event_payload
        return self._received

    @property
    def _scope(self) -> str:
        """Qualifies the steps of a reaction run or the exit hook run inside its entry."""
        if self._leaving is not None:
            return "x."
        return "" if self._reaction is None else f"r{self._reaction.number}."

    def _step_id(self, name: str) -> str:
        return f"e{self._entry}.{self._scope}{name}" if self._entry else name

    async def _run_work(self) -> bool:
        work = self.work
        dependencies = _reverse_graph(work.graph)
        while len(self._values) < len(work.nodes):
            if self.handle.cancel_requested():
                self.handle._execution_receipts.cancel()
                self.handle._future.cancel()
                return False
            ready = [
                name
                for name in work._topological_sort()
                if name not in self._values
                and all(parent in self._values for parent in dependencies.get(name, ()))
            ]
            executable: list[str] = []
            for name in ready:
                ref = work.nodes[name]
                if name in self._holds and not self.waits.resolved(name):
                    continue
                skipped_parent = next(
                    (
                        parent
                        for parent in dependencies.get(name, ())
                        if _is_skipped(self._values[parent])
                    ),
                    None,
                )
                if skipped_parent is not None and (
                    isinstance(ref.node, WaitNode)
                    or ref.node.node_type.value in {"machine", "run"}
                ):
                    # Waits and host operations take no nullable inputs: they are skipped
                    # with any step they depend on, as on run().
                    self._values[name] = _skipped(ref)
                    continue
                if isinstance(ref.node, RunWaitNode):
                    start = _resolve_to_ref(ref.args[0], self._values)
                    if start is None:
                        self._values[name] = None
                        continue
                    assert isinstance(start, RunStart)
                    address = (self.handle.run_id, self._entry, self._scope + name)
                    if address not in self.host.calls:
                        check_run_wait(self.handle.run_id, start.run_id, self.host.waiting())
                        self.host.calls[address] = start
                        self.waits.bind_run(name, start.run_id)
                    child = self.host.runs[start.run_id]
                    if not child._busy and not child.handle.done():
                        try:
                            await child._drive()
                        except Exception:
                            pass  # The child's terminal exception is the call's result.
                    if child.handle.done():
                        self.waits.finish_run(name)
                        self.host.finished_calls.add(address)
                        if child.handle.cancelled():
                            raise ChildRunError("child_run_cancelled", start.run_id)
                        if child.handle.exception() is not None:
                            raise ChildRunError("child_run_failed", start.run_id)
                        result = RunResult.from_payload(start.run_id, encode_workflow_result(
                            child.handle.result()))
                        self._values[name] = ref.node.decode(result)
                    elif self.waits.resolved(name):
                        self.host.finished_calls.add(address)
                        raise ChildRunError("child_run_timeout", start.run_id)
                elif isinstance(ref.node, WaitNode) and ref.node.spec.map_max_items is not None:
                    children = self._decision_maps.get(self._step_id(name))
                    if children is None:
                        children = self._expand_decisions(name, ref)
                        self._decision_maps[self._step_id(name)] = children
                    if all(self.waits.resolved(child) for child in children):
                        self._values[name] = [self.waits.result(child) for child in children]
                elif isinstance(ref.node, WaitNode):
                    self.waits.arm(name)
                    if self.waits.resolved(name):
                        self._values[name] = self.waits.result(name)
                else:
                    executable.append(name)
            if executable:
                # TaskGroup owns sibling cancellation on a failed state entry; no task leaks.
                async with asyncio.TaskGroup() as group:
                    tasks = {
                        name: group.create_task(self._invoke(work.nodes[name], dependencies))
                        for name in executable
                    }
                for name, task in tasks.items():
                    value = task.result()
                    if value is not _Pending.HOLD:
                        self._values[name] = value
                if not any(name in self._values for name in ready):
                    return False
            elif not any(name in self._values for name in ready):
                return False
        return True

    def _expand_decisions(self, name: str, ref: NodeFuture) -> tuple[str, ...]:
        """One decision per item of an ``ava.decision.map``, by the run()'s rules."""
        spec = ref.node.spec
        if spec.map_source_node_id is not None:
            items = _resolve_to_ref(ref.kwargs["items"], self._values)
            if not isinstance(items, list):
                raise TypeError("decision.map input must resolve to a list")
            wire = [
                item.model_dump(mode="json") if isinstance(item, BaseModel) else item
                for item in items
            ]
        else:
            wire = spec.map_items
        shown = (
            None
            if spec.show_node_id is None
            else _resolve_to_ref(ref.kwargs["show"], self._values)
        )
        children = self.waits.expand_decisions(
            name, TypeAdapter(list[JsonValue]).validate_python(wire), arm=shown is None
        )
        for child, item in zip(children, shown or (), strict=False):
            self.waits.arm_shown_decision(child, item.model_dump(mode="json"))
        return children

    def _stub(self, node: Node) -> LocalValue:
        if not self._stubs[node]:
            raise NonRetryableError(f"stub exhausted for step {node.name}")
        value = self._stubs[node].popleft()
        if isinstance(value, Event) and value.name is not None and value.name not in node.emits:
            raise NonRetryableError(f"undeclared event {value.name!r}")
        annotation = inspect.signature(node.fn).return_annotation
        if annotation is inspect.Signature.empty:
            return value
        wire = value.model_dump(mode="python") if isinstance(value, BaseModel) else value
        validated = TypeAdapter(annotation).validate_python(wire)
        return (
            event(value.name, validated.output)
            if isinstance(value, Event) and value.name is not None
            else validated
        )

    async def _invoke(
        self, ref: NodeFuture, dependencies: dict[str, list[str]]
    ) -> LocalValue | _Pending:
        node = ref.node
        work = self.work
        if isinstance(ref, MapFuture):
            mapped, broadcast = _resolve_input_refs(
                [_resolve_to_ref(value, self._values) for value in ref.args],
                ref.kwargs,
                self.input,
                node.name,
                work.name,
            )
            if any(isinstance(value, SkippedValue) for value in mapped):
                # With nothing to map over, the whole map is skipped.
                return _skipped(ref)
            if not all(isinstance(value, list) for value in mapped):
                raise NonRetryableError("map positional inputs must resolve to lists")
            lengths = {len(value) for value in mapped}
            if len(lengths) != 1:
                raise NonRetryableError("map positional inputs must have equal lengths")
            count = lengths.pop()
            if count > ref.map_spec.max_items:
                raise NonRetryableError("map_overflow")
            results = self._map_values.setdefault(ref.future_id, {})
            for index, values in enumerate(zip(*mapped)):
                if index in results:
                    continue
                child = NodeFuture(
                    node=node,
                    future_id=f"{ref.future_id}[{index}]",
                    node_slug=f"{ref.node_slug}[{index}]",
                    graph_ref=ref.graph_ref,
                    args=values,
                    kwargs=broadcast,
                )
                value = await self._invoke(child, dependencies)
                if value is not _Pending.HOLD:
                    results[index] = value
            return (
                # Skipped items are left out of the collected list.
                [
                    results[index]
                    for index in range(count)
                    if not isinstance(results[index], SkippedValue)
                ]
                if len(results) == count
                else _Pending.HOLD
            )
        if ref.future_id in self._holds:
            if not self.waits.resolved(ref.future_id):
                return _Pending.HOLD
            answer = self.waits.result(ref.future_id)
            assert isinstance(answer, Reconcile)
            self._holds.remove(ref.future_id)
            if answer.kind == "done":
                annotation = inspect.signature(node.fn).return_annotation
                return TypeAdapter(annotation).validate_python(answer.output)
            if answer.kind == "fail" or self._attempts[ref.future_id] >= MAX_GENERATION:
                raise OutcomeUnknownError("reconciliation failed or generation ceiling")
        if isinstance(node, RunNode):
            args = [_resolve_to_ref(value, self._values) for value in ref.args]
            kwargs = {
                name: _resolve_to_ref(value, self._values) for name, value in ref.kwargs.items()
            }
            args, kwargs = _resolve_input_refs(args, kwargs, self.input, node.name, work.name)
            bound = inspect.signature(node.fn).bind(*args, **kwargs)
            bound.apply_defaults()
            if not operation_enabled(bound.arguments["when"]):
                return None
            if node.definition is not None:
                self.host.register(node.definition)
            target = TypeAdapter(str).validate_python(bound.arguments["target"], strict=True)
            address = (self.handle.run_id, self._entry, self._scope + ref.future_id)
            if address not in self.host.starts:
                self.host.starts[address] = await self.host._start_run(
                    target, bound.arguments["input"], drive=False)
            started = self.host.starts[address]
            is_call = any(isinstance(item.node, RunWaitNode)
                          and item.node.spec.run_start_node_id == ref.future_id
                          for item in work.nodes.values())
            if not is_call:
                await self.host.runs[started.run_id]._drive()
            return started
        if isinstance(node, MachineNode):
            self.host.register(node.machine)
            context = RunContext(
                run_id=self.handle.run_id,
                workflow_name=work.name,
                node_id=self._step_id(ref.future_id),
                node_name=node.name,
                node_slug=ref.node_slug,
            )
            args = [_resolve_to_ref(value, self._values) for value in ref.args]
            kwargs = {
                name: _resolve_to_ref(value, self._values) for name, value in ref.kwargs.items()
            }
            args, kwargs = _resolve_input_refs(args, kwargs, self.input, node.name, work.name)
            return await execute_machine_node(node, args, kwargs, self.host, context)
        if node in self._stubs:
            return self._stub(node)
        plan = _build_node_binding_plan(
            node.fn, ref.args, ref.kwargs, ref._incoming_refs, providers=PROVIDERS
        )
        context = RunContext(
            run_id=self.handle.run_id,
            workflow_name=work.name,
            node_id=self._step_id(ref.future_id),
            node_name=node.name,
            node_slug=ref.node_slug,
        )
        runtime = _inspect_runtime_params(
            node.fn, (), plan.kwargs, self.input, context, context
        )
        inspected = _inspect_providers(node.fn, plan.kwargs, PROVIDERS)
        providers = {
            name: next(provider for provider in PROVIDERS if provider.can_resolve(value))
            for name, value in inspected.items()
        }
        consuming = {name for name, provider in providers.items() if provider.consumes_upstream}
        skipped = set(runtime) | (set(providers) - consuming)
        args = [_resolve_to_ref(value, self._values) for value in plan.args]
        kwargs = {
            name: _resolve_to_ref(value, self._values)
            for name, value in plan.kwargs.items()
            if name not in runtime and name not in providers
        }
        args, kwargs = _resolve_input_refs(args, kwargs, self.input, node.name, work.name)
        if not ref.args and any(
            binding.may_expand_single_return
            and _is_skipped(self._values[binding.ref.future_id])
            and not fills_one_input(binding.ref.node.fn)
            for binding in plan.implicit_parent_bindings
        ):
            # How many inputs a skipped tuple would have filled is unknown; binding
            # fewer would shift every later input. The step is skipped, as on run().
            return _skipped(ref)
        if not ref.args:
            upstream = _collect_implicit_parent_results(
                ref, work.nodes, self._values, dependencies, ref.future_id
            )
            if not upstream:
                # The state's data, then (in a reaction to an event) the event's data.
                upstream = [
                    value
                    for _, value in machine_work_inputs(
                        node.fn,
                        self._payload,
                        self._event_data(),
                        skipped,
                        consuming,
                        kwargs,
                        state_data_is_input=self._payload is None,
                    )
                ]
            args, implicit = _bind_implicit_parent_results(
                node.fn, upstream, skipped, consuming, kwargs
            )
            kwargs.update(implicit)
        try:
            args, kwargs = bind_skipped_inputs(node.fn, args, kwargs)
        except StepSkipped:
            return _skipped(ref)
        actual_fn = node.fn
        if providers:
            from .dag import _data_param_position
            from .types import ParamContext

            for name, provider in providers.items():
                parents = dependencies.get(ref.future_id, [])
                parent_results = [self._values[parent] for parent in parents]
                slugs = [work.node_slugs[parent] for parent in parents]
                position = _data_param_position(node.fn, name, skipped, consuming)
                resolved = provider.resolve(
                    inspected[name],
                    ParamContext(
                        parent_results=parent_results,
                        param_position=position,
                        node_name=node.name,
                        node_slug=ref.node_slug,
                        upstream_node_slugs=slugs,
                        run_id=self.handle.run_id,
                        executor_type="local",
                    ),
                )
                wrapper = provider.create_wrapper(inspected[name], actual_fn, {name: resolved})
                if wrapper is not None:
                    actual_fn = wrapper
                else:
                    kwargs[name] = resolved
        if plan.positional_call_adapter is not None:
            from .dag import _adapt_positional_call

            actual_fn = _adapt_positional_call(actual_fn, node.fn, plan.positional_call_adapter)
        kwargs.update(runtime)
        args = [
            value.output if isinstance(value, Event) and value.name is not None else value
            for value in args
        ]
        kwargs = {
            name: value.output if isinstance(value, Event) and value.name is not None else value
            for name, value in kwargs.items()
        }
        from .runtime.context import _current_run_context

        token = _current_run_context.set(context)
        try:
            used = self._attempts.get(ref.future_id, 0)
            rounds = max(1, node.policy.effective_retries + 1 - used)
            for attempt in range(rounds):
                self._attempts[ref.future_id] = self._attempts.get(ref.future_id, 0) + 1
                try:
                    from .references import LocalReferenceBinder, bind_references

                    value = actual_fn(
                        *bind_references(args, LocalReferenceBinder()),
                        **bind_references(kwargs, LocalReferenceBinder()),
                    )
                    return await value if inspect.isawaitable(value) else value
                except StepSkipped:
                    # A skip is the step's own outcome: never retried, never a failure.
                    return _skipped(ref)
                except NonRetryableError:
                    raise
                except OutcomeUnknownError:
                    if node.policy.on_uncertain == "hold":
                        annotation = inspect.signature(node.fn).return_annotation
                        if annotation is inspect.Signature.empty:
                            raise TypeError("hold steps require a return annotation") from None
                        self.waits.add_hold(ref.future_id, TypeAdapter(annotation))
                        self.waits.arm(ref.future_id)
                        self._holds.add(ref.future_id)
                        return _Pending.HOLD
                    if node.policy.on_uncertain == "fail" or attempt == rounds - 1:
                        raise
                except Exception:
                    if attempt == rounds - 1:
                        raise
        finally:
            _current_run_context.reset(token)
        raise AssertionError("unreachable retry ladder")


def _skipped(ref: NodeFuture) -> SkippedValue | tuple[SkippedValue, ...]:
    """A skipped step's stand-in output, one per declared return, as on run()."""
    value = SkippedValue(ref.node_slug)
    if ref.node.num_returns > 1 and not isinstance(ref, MapFuture):
        return (value,) * ref.node.num_returns
    return value


def _is_skipped(value: object) -> bool:
    return isinstance(value, SkippedValue) or (
        isinstance(value, tuple) and any(isinstance(item, SkippedValue) for item in value)
    )


def _holds_key(driver) -> bool:
    """Whether a key's current test run keeps the key, by the hosts' shared rule."""
    if driver is None:
        return False
    handle = driver.handle
    if not handle.done():
        return True
    status = (
        "cancelled"
        if handle.cancelled()
        else "failed"
        if handle.exception() is not None
        else "success"
    )
    return not allows_fresh_start(status)


class InMemoryMachineHost:
    """Test-only host: one instance per canonical key and real machine semantics."""

    def __init__(self, *, stub: Mapping[Node, list[LocalValue]] | None = None) -> None:
        self.machines: dict[str, Machine] = {}
        self.flows: dict[str, Workflow] = {}
        self.flow_runs: list[WorkflowTest] = []
        self.keyed_flow_runs: dict[tuple[str, str], WorkflowTest] = {}
        self.instances: dict[tuple[str, str], MachineTest] = {}
        self.receipts: dict[tuple[str, str, str, str], tuple[str, MachineEventReceipt]] = {}
        self.stub = stub
        self.runs: dict[str, MachineTest] = {}
        self.starts: dict[tuple[str, int, str], RunStart] = {}
        self.calls: dict[tuple[str, int, str], RunStart] = {}
        self.finished_calls: set[tuple[str, int, str]] = set()

    def waiting(self) -> dict[str, set[str]]:
        result: dict[str, set[str]] = {}
        for address, start in self.calls.items():
            if address not in self.finished_calls and not self.runs[address[0]].handle.done():
                result.setdefault(address[0], set()).add(start.run_id)
        return result

    def attach(self, driver: MachineTest) -> None:
        self.runs[driver.handle.run_id] = driver
        def cancel() -> None:
            self.cancel_children(driver.handle.run_id)
            if not driver._busy:
                driver.handle._future.cancel()
        driver.handle.on_cancel = cancel

    def cancel_children(self, parent: str) -> None:
        for (run_id, _, _), started in tuple(self.starts.items()):
            if run_id == parent and started.created and started.run_id != parent:
                child = self.runs[started.run_id]
                child.handle.cancel()

    async def wake_parents(self) -> None:
        for address in tuple(self.calls):
            driver = self.runs[address[0]]
            if address not in self.finished_calls and not driver._busy:
                await driver._drive()

    def register(self, target: RunTarget) -> None:
        from .machine import Machine

        if isinstance(target, Machine):
            name = target.builder.__name__
            if name in self.machines and self.machines[name] is not target:
                raise ValueError(f"duplicate machine name {name!r}")
            self.machines[name] = target
        else:
            flow = target if isinstance(target, Workflow) else target()
            self.flows[flow.name] = flow

    @staticmethod
    def _key(key: MachineKey) -> str:
        return canonical_json(key)

    async def _start_run(
        self, target: str, input: BaseInput | dict[str, JsonValue] | None, *, drive: bool = True
    ) -> RunStart:
        """Test scheduler path, not a public host-start transport API."""
        if target in self.flows:
            flow = self.flows[target]
            key = flow.key(input) if flow.key_fields else None
            address = (target, self._key(key)) if key is not None else None
            if address is not None and _holds_key(self.keyed_flow_runs.get(address)):
                return RunStart(
                    run_id=self.keyed_flow_runs[address].handle.run_id,
                    key=list(key),
                    created=False,
                )
            driver = WorkflowTest(flow, input, stub=self.stub, host=self)
            self.flow_runs.append(driver)
            if address is not None:
                self.keyed_flow_runs[address] = driver
            if drive:
                await driver._drive()
            return RunStart(
                run_id=driver.handle.run_id,
                key=list(key) if key is not None else None,
                created=True,
            )
        definition = self.machines[target]
        key = definition.key(input)
        address = (target, self._key(key))
        if _holds_key(self.instances.get(address)):
            return RunStart(
                run_id=self.instances[address].handle.run_id, key=list(key), created=False
            )
        driver = MachineTest(definition, input, stub=self.stub, host=self)
        self.instances[address] = driver
        if drive:
            await driver._drive()
        return RunStart(run_id=driver.handle.run_id, key=list(key), created=True)

    async def send(
        self,
        machine: str,
        key: MachineKey | str,
        event: str,
        payload: MachinePayload,
        idempotency_key: str,
    ) -> MachineEventReceipt:
        if isinstance(key, str):
            key = next(
                definition.key(driver.input)
                for (name, _), driver in self.instances.items()
                if name == machine and driver.handle.run_id == key
                for definition in (self.machines[machine],)
            )
        encoded = self._key(key)
        address = (machine, encoded, event, idempotency_key)
        payload = payload_to_json(payload)
        body = json.dumps(
            {} if payload is None else payload,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        if address in self.receipts:
            previous, receipt = self.receipts[address]
            if previous != body:
                raise WaitRefusalError("conflict", 409)
            return receipt.model_copy(update={"duplicate": True})
        driver = self.instances[(machine, encoded)]
        if driver.handle.done():
            raise WaitRefusalError("run_closed", 409)
        if payload is not None and not isinstance(payload, dict):
            raise WaitRefusalError("event_payload_must_be_object", 422)
        accepted = driver.waits.send_event(
            event,
            {} if payload is None else payload,
            idempotency_key=idempotency_key,
            principal=LocalPrincipal(),
        )
        receipt = MachineEventReceipt(
            receipt_id=accepted.receipt_id,
            key=event,
            accepted_at=accepted.accepted_at.timestamp(),
            duplicate=False,
            status="accepted" if accepted.reason == "accepted" else "ignored",
        )
        self.receipts[address] = (body, receipt)
        if not driver._busy:
            await driver._drive()
        await self.wake_parents()
        return receipt


class WorkflowTest(MachineTest):
    """Reuse the test state entry DAG driver, without a synthetic machine definition."""

    def __init__(
        self,
        workflow: Workflow,
        input: BaseInput | Mapping[str, JsonValue] | None,
        *,
        stub: Mapping[Node, list[LocalValue]] | None = None,
        host: InMemoryMachineHost | None = None,
        targets: tuple[RunTarget, ...] = (),
    ) -> None:
        self._workflow = workflow
        self.host = host if host is not None else InMemoryMachineHost(stub=stub)
        for target in targets:
            self.host.register(target)
        from .references import LocalReferenceBinder, bind_references

        self.input = bind_references(
            workflow.input_type.model_validate(input) if workflow.input_type else None,
            LocalReferenceBinder(),
        )
        self.handle: RunHandle[LocalValue] = RunHandle(uuid4().hex)
        self.waits = FlowWaits(self.handle.run_id)
        self.handle.waits = self.waits
        self.handle.node_aliases = {slug: name for name, slug in workflow.node_slugs.items()}
        self.waits.add_state_entry_waits(
            {
                name: (ref.node.spec, ref.node.model)
                for name, ref in workflow.nodes.items()
                if isinstance(ref.node, WaitNode)
            }
        )
        self._stubs = {node: deque(values) for node, values in (stub or {}).items()}
        # Each expanded ava.decision.map, by its step ID: its per-item decisions.
        self._decision_maps: dict[str, tuple[str, ...]] = {}
        self._values: dict[str, LocalValue] = {}
        self._map_values: dict[str, dict[int, LocalValue]] = {}
        self._holds: set[str] = set()
        self._attempts: dict[str, int] = {}
        self._payload = None
        self._entry = 0
        self._busy = False
        self.host.attach(self)
        self.host.flows[workflow.name] = workflow
        if workflow.key_fields:
            address = (workflow.name, self.host._key(workflow.key(self.input)))
            self.host.keyed_flow_runs.setdefault(address, self)

    @property
    def work(self) -> Workflow:
        return self._workflow

    async def _drive(self) -> None:
        if self._busy or self.handle.done():
            return
        self._busy = True
        try:
            if await self._run_work():
                result = self.work.validate_output(self._output(self.work.returns))
                self.handle._set_execution_receipts(())
                self.handle._future.set_result(result)
        except Exception as exc:
            self.handle._execution_receipts.set_exception(exc)
            self.handle._future.set_exception(exc)
            raise
        finally:
            self._busy = False
