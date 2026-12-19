"""Declarative machine authoring; builders run once, work runs on state entry."""

from __future__ import annotations

import inspect
import warnings
from collections import defaultdict
from collections.abc import Callable, Coroutine, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import timedelta
from enum import Enum
from functools import update_wrapper
from types import FrameType
from typing import Literal, get_args, get_origin, overload

from pydantic import BaseModel, JsonValue

from .dag import MapFuture, Node, NodeFuture, Workflow, WorkflowContext, _workflow_context
from .machine_host import MachineEventReceipt, MachineHost, MachineKey, MachinePayload
from .machine_spec import (
    MachineDecisionSpec,
    MachineMapSpec,
    MachineReactionSpec,
    MachineSpec,
    MachineStateSpec,
    MachineTimerSpec,
    MachineTransitionSpec,
    MachineWorkSpec,
    route_event_name,
)
from .policies import Event, WaitSpec
from .runtime import BaseInput
from .webhook import Webhook


@dataclass
class _Capture:
    states: list[State] = field(default_factory=list)
    frame: FrameType | None = None


_capture: ContextVar[_Capture | None] = ContextVar("avalanche_machine", default=None)


@dataclass
class _Arrow:
    state: State
    event: str | None = None
    payload: type[BaseModel] | None = None
    delay: timedelta | None = None

    def __rshift__(self, target: State) -> State:
        if not isinstance(target, State):
            raise ValueError("unknown target state: use a state from this machine")
        self.state.edges.append((self, target))
        return target


@dataclass(frozen=True)
class _OnEvent:
    """The trigger of a reaction to an event: its name and the model of its data."""

    name: str
    payload: type[BaseModel] | None


@dataclass
class _Reaction:
    """What ``state.on(event, run=...)`` returns: a reaction, which takes no target.

    A target given anyway is refused when the machine is built, with the state's name.
    """

    state: State
    event: str

    def __rshift__(self, target: State) -> State:
        self.state.targeted_reactions.append(self.event)
        return target


@dataclass(eq=False)
class State:
    # The entry hook: the work run each time the state is entered. None runs nothing.
    on_entry: Node | Callable[[], Workflow] | None
    initial: bool
    final: bool
    defer: tuple[str, ...]
    edges: list[tuple[_Arrow, State]] = field(default_factory=list)
    # Reactions, in the order written: the interval, cron expression or event, and
    # the work it runs.
    reactions: list[tuple[timedelta | str | _OnEvent, Node | Callable[[], Workflow]]] = field(
        default_factory=list
    )
    # Events given both run= and >> target, refused when the machine is built.
    targeted_reactions: list[str] = field(default_factory=list)
    # The exit hook: the work run once a way out is chosen, before the next state's
    # entry hook. None runs nothing.
    on_exit: Node | Callable[[], Workflow] | None = None

    @overload
    def on(self, name: str, *, payload: type[BaseModel] | None = None) -> _Arrow: ...

    @overload
    def on(
        self,
        name: str,
        *,
        payload: type[BaseModel] | None = None,
        run: Node | Callable[[], Workflow],
    ) -> _Reaction: ...

    def on(
        self,
        name: str,
        *,
        payload: type[BaseModel] | None = None,
        run: Node | Callable[[], Workflow] | None = None,
    ) -> _Arrow | _Reaction:
        """An event this state takes: ``>> target`` moves the machine on it.

        With ``run=``, the state handles it without being left: ``run`` (one step or
        workflow) receives the state's data, then the event's data, and the machine
        stays. Such an event takes no ``>> target``.
        """
        if not name:
            raise ValueError("event names must be nonempty")
        if payload is not None and not issubclass(payload, BaseModel):
            raise TypeError("event payload must be a Pydantic model")
        if run is not None:
            self.reactions.append((_OnEvent(name, payload), run))
            return _Reaction(self, name)
        return _Arrow(self, event=name, payload=payload)

    def after(self, delay: timedelta) -> _Arrow:
        if delay.total_seconds() < 0:
            raise ValueError("timer delay must be nonnegative")
        return _Arrow(self, delay=delay)

    def every(self, interval: timedelta | str, *, run: Node | Callable[[], Workflow]) -> None:
        """Run work on a timer while the machine stays in this state.

        ``interval`` is a timedelta of at least 1 minute, first run one interval
        after the state is entered, or a five-field cron expression in UTC
        (``"0 9 * * 1-5"``), first run at its next matching time after entry.

        ``run`` is one step or workflow, like the entry hook. It receives the state's
        data. The state is not left or entered again: the entry hook is not rerun
        and ``after()`` deadlines keep their time.
        """
        if not isinstance(interval, (timedelta, str)):
            raise TypeError("every() takes a timedelta interval or a cron expression")
        self.reactions.append((interval, run))


def state(
    work: Node | Callable[[], Workflow] | None = None,
    *,
    on_entry: Node | Callable[[], Workflow] | None = None,
    on_exit: Node | Callable[[], Workflow] | None = None,
    initial: bool = False,
    final: bool = False,
    defer: list[str] | tuple[str, ...] = (),
) -> State:
    """Declare a state. Its entry hook is one step or workflow, run on each entry.

    Name the entry hook with ``on_entry=``; the first unnamed argument means the
    same. With no entry hook, entering the state runs nothing: the machine waits
    at once and the state's data is unchanged.

    ``on_exit=`` is the exit hook, one step or workflow: it runs on the state's
    data once a way out is chosen (a deadline, a returned event or an outside
    event), before the next state's entry hook, and the machine moves on whether
    it succeeds or fails. It cannot change the destination, so it declares no
    events. A final state takes none.
    """
    capture = _capture.get()
    if capture is None:
        raise RuntimeError("ava.state must be used inside an @ava.machine builder")
    if work is not None and on_entry is not None:
        raise TypeError(
            "ava.state takes one entry hook: give it as on_entry= or as the first "
            "argument, not both"
        )
    frame = inspect.currentframe()
    assert frame is not None
    capture.frame = frame.f_back
    del frame
    result = State(
        work if on_entry is None else on_entry, initial, final, tuple(defer), on_exit=on_exit
    )
    capture.states.append(result)
    return result


@dataclass(eq=False, kw_only=True)
class _DecisionState(State):
    """A state that runs no work: it waits for a typed answer and leaves by its value.

    Each value of the answer's route field is an event of the state, so
    ``gate.on("approve") >> build`` is the way out taken on that answer. Another
    event is an outside event, as on any state.
    """

    wait: WaitSpec
    route: str
    routes: tuple[str, ...]
    # The model of the answer, which the hosts validate an answer against.
    outcome: type[Event]

    def on(
        self,
        name: str,
        *,
        payload: type[BaseModel] | None = None,
        run: Node | Callable[[], Workflow] | None = None,
    ) -> _Arrow | _Reaction:
        if run is not None:
            raise ValueError("a decision state runs no work, so it takes no reaction (run=)")
        if payload is not None and name in self.routes:
            raise ValueError(
                f"{name!r} is an answer of this decision, not an outside event: "
                "it takes no payload"
            )
        return super().on(name, payload=payload)

    def after(self, delay: timedelta) -> _Arrow:
        raise ValueError(
            "a decision state takes no after(): give the decision a timeout and on_timeout"
        )

    def every(self, interval: timedelta | str, *, run: Node | Callable[[], Workflow]) -> None:
        raise ValueError("a decision state runs no work, so it takes no every()")


def _route_values(annotation: object) -> tuple[JsonValue, ...] | None:
    """The values of an answer field that can route a decision; None when it cannot."""
    if get_origin(annotation) is Literal:
        return get_args(annotation)
    if annotation is bool:
        return (True, False)
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return tuple(member.value for member in annotation)
    return None


def _decision_route(outcome: type[Event], route: str | None) -> tuple[str, tuple[str, ...]]:
    """The route field of a decision's answer and its values as event names."""
    if route is None:
        literals = [
            name
            for name, info in outcome.model_fields.items()
            if get_origin(info.annotation) is Literal
        ]
        if len(literals) != 1:
            raise ValueError(
                f"{outcome.__name__} has {len(literals)} Literal fields: name the field "
                "that chooses the way out with route="
            )
        route = literals[0]
    if route not in outcome.model_fields:
        raise ValueError(f"route {route!r} is not a field of {outcome.__name__}")
    values = _route_values(outcome.model_fields[route].annotation)
    if values is None:
        raise ValueError(
            f"route {route!r} of {outcome.__name__} must be a Literal, an Enum or a bool"
        )
    try:
        routes = tuple(route_event_name(value) for value in values)
    except ValueError as error:
        raise ValueError(
            f"route {route!r} of {outcome.__name__}: every value must be a nonempty "
            "string or a boolean"
        ) from error
    if len(set(routes)) != len(routes):
        raise ValueError(f"route {route!r} of {outcome.__name__} has two values of one name")
    return route, routes


def _decision_state(
    outcome: type[Event],
    *,
    prompt: str,
    timeout: timedelta | float | None,
    route: str | None = None,
    show: JsonValue | BaseModel = None,
    on_timeout: Event | None = None,
) -> _DecisionState:
    """Declare a decision state: a state that asks for a typed answer and runs no work.

    Entering it shows the card (``prompt``, and ``show`` or else the data the state
    carries) and waits. The answer is an ``outcome``; the value of its ``route``
    field, a Literal, an Enum or a bool, names the way out: ``gate.on(value) >>
    target``, one for every value. ``route`` may be left out when the answer has
    exactly one Literal field. The next state is handed the data the decision state
    carried, and its first steps receive the answer after it.

    ``timeout`` is required; None waits until answered. A decision state with a
    timeout must declare ``on_timeout``, the answer given then, routed like any other.
    """
    from .waits import _decision_node

    capture = _capture.get()
    if capture is None:
        raise RuntimeError("a decision state must be declared inside an @ava.machine builder")
    if isinstance(show, NodeFuture):
        raise TypeError("a decision state shows a constant, or by default its own data")
    node, _ = _decision_node(
        outcome, prompt=prompt, timeout=timeout, show=show, on_timeout=on_timeout
    )
    field_name, routes = _decision_route(outcome, route)
    frame = inspect.currentframe()
    assert frame is not None
    capture.frame = frame.f_back
    del frame
    result = _DecisionState(
        None,
        False,
        False,
        (),
        wait=node.spec,
        route=field_name,
        routes=routes,
        outcome=outcome,
    )
    capture.states.append(result)
    return result


def _reaction_spec(trigger: timedelta | str | _OnEvent, work: str) -> MachineReactionSpec:
    if isinstance(trigger, _OnEvent):
        return MachineReactionSpec(
            work=work,
            event=trigger.name,
            payload_schema=None
            if trigger.payload is None
            else trigger.payload.model_json_schema(),
        )
    if isinstance(trigger, str):
        return MachineReactionSpec(work=work, cron=trigger)
    return MachineReactionSpec(work=work, interval_seconds=trigger.total_seconds())


def _work_graph(work: Node | Callable[[], Workflow], input_type: type[BaseInput]) -> Workflow:
    if not isinstance(work, Node):
        graph = work()
        if not isinstance(graph, Workflow):
            raise TypeError("state work must be an ava.step or ava.workflow")
        return graph
    context = WorkflowContext()
    token = _workflow_context.set(context)
    try:
        result = work()
    finally:
        _workflow_context.reset(token)
    return Workflow(
        graph=context.graph,
        nodes=context.node_instances,
        name=work.name,
        returns=result,
        input_type=input_type,
        emits=work.emits,
    )


def work_spec(work: Workflow) -> MachineWorkSpec:
    if len(work.nodes) > 64:
        raise ValueError(f"state state entry work {work.name!r} exceeds 64 nodes")
    output_node = work.output_node
    schema = (
        work.output_type.model_json_schema()
        if work.output_type is not None
        else output_node.node.step_interface.step_output.json_schema
        if output_node is not None
        else None
    )
    return MachineWorkSpec(
        node_ids=tuple(work._topological_sort()),
        graph={name: tuple(children) for name, children in work.graph.items()},
        node_slugs=work.node_slugs,
        node_types={name: ref.node.node_type.value for name, ref in work.nodes.items()},
        node_policies={name: ref.node.policy for name, ref in work.nodes.items()},
        node_waits=work.node_waits,
        node_machines=work.node_machines,
        node_runs=work.node_runs,
        node_output_schemas={
            name: ref.node.step_interface.step_output.json_schema
            for name, ref in work.nodes.items()
            if ref.node.step_interface.step_output.json_schema is not None
        },
        node_emits={name: ref.node.emits for name, ref in work.nodes.items()},
        map_specs={
            name: MachineMapSpec(
                **ref.map_spec.model_dump(),
                sources=tuple(
                    arg.future_id if isinstance(arg, NodeFuture) else len(arg)
                    for arg in ref.args
                ),
            )
            for name, ref in work.nodes.items()
            if isinstance(ref, MapFuture)
        },
        emits=work.emits,
        output_node_id=output_node.future_id if output_node is not None else None,
        output_schema=schema,
    )


class MachineDiscoveryWarning(UserWarning):
    """A declared event has no accepting state."""


class _MachineWorkflow(Workflow):
    # Each work graph's hook as written (a step or a workflow builder), by work name.
    work_hooks: dict[str, Node | Callable[[], Workflow]]

    def run(self, *args, **kwargs):
        raise RuntimeError(
            "machine execution requires a machine-capable host; use machine.test locally"
        )


class Machine:
    """Cached discovery builder and local test entry point, not a live instance."""

    __avalanche_workflow__ = True
    __avalanche_machine__ = True

    def __init__(
        self,
        builder: Callable[[], State | None],
        input_type: type[BaseInput],
        key: tuple[str, ...],
        cron: str | None = None,
        webhook: Webhook | bool | None = None,
    ) -> None:
        update_wrapper(self, builder)
        self.builder = builder
        self.input_type = input_type
        self.key_fields = key
        from .run_keys import key_declarations

        self.key_declarations = key_declarations(input_type, key)
        self.cron = cron
        self.webhook = webhook
        self._definition: Workflow | None = None
        self.works: dict[str, Workflow] = {}
        self.payloads: dict[str, dict[str, type[BaseModel] | None]] = {}
        # Each decision state's answer model, by the state's name.
        self.decisions: dict[str, type[Event]] = {}

    def __call__(self) -> Workflow:
        if self._definition is not None:
            return self._definition
        capture = _Capture()
        token = _capture.set(capture)
        try:
            self.builder()
            if capture.frame is None:
                raise ValueError("machine requires exactly one initial state")
            names = {
                value: name
                for name, value in capture.frame.f_locals.items()
                if isinstance(value, State)
            }
        finally:
            capture.frame = None
            _capture.reset(token)
        if set(names) != set(capture.states):
            raise ValueError("each state must be assigned a unique builder-local name")
        states: dict[str, MachineStateSpec] = {}
        works: dict[str, Workflow] = {}
        captured_work: dict[Node | Callable[[], Workflow], Workflow] = {}
        payloads: dict[str, dict[str, type[BaseModel] | None]] = {}
        decisions: dict[str, type[Event]] = {}

        def capture_work(hook: Node | Callable[[], Workflow]) -> str:
            if hook not in captured_work:
                work = _work_graph(hook, self.input_type)
                if work.name in works:
                    raise ValueError(f"duplicate machine work name {work.name!r}")
                captured_work[hook] = work
                works[work.name] = work
            return captured_work[hook].name

        for definition, name in names.items():
            for event in definition.targeted_reactions:
                raise ValueError(
                    f"event {event!r} in state {name} runs work in the state (run=), so "
                    "it takes no >> target; to run work and then move, return an event "
                    "that has a transition"
                )
            hook = definition.on_entry
            # The answers of a decision state are not outside events: its inbox
            # takes none of them.
            routes: tuple[str, ...] = ()
            if isinstance(definition, _DecisionState):
                routes = definition.routes
                decisions[name] = definition.outcome
            transitions: list[MachineTransitionSpec] = []
            timers: list[MachineTimerSpec] = []
            payloads[name] = {}
            for edge, target in definition.edges:
                if target not in names:
                    raise ValueError(f"unknown target state from {name}")
                if edge.event is not None:
                    transitions.append(
                        MachineTransitionSpec(
                            event=edge.event,
                            target=names[target],
                            payload_schema=(
                                edge.payload.model_json_schema()
                                if edge.payload is not None
                                else None
                            ),
                        )
                    )
                    if edge.event not in routes:
                        payloads[name][edge.event] = edge.payload
                else:
                    assert edge.delay is not None
                    timers.append(
                        MachineTimerSpec(
                            delay_seconds=edge.delay.total_seconds(), target=names[target]
                        )
                    )
            states[name] = MachineStateSpec(
                work=None if hook is None else capture_work(hook),
                initial=definition.initial,
                final=definition.final,
                defer=definition.defer,
                transitions=tuple(transitions),
                timers=tuple(timers),
                reactions=tuple(
                    _reaction_spec(trigger, capture_work(run))
                    for trigger, run in definition.reactions
                ),
                exit_work=None
                if definition.on_exit is None
                else capture_work(definition.on_exit),
                decision=MachineDecisionSpec(
                    wait=definition.wait, route=definition.route, routes=definition.routes
                )
                if isinstance(definition, _DecisionState)
                else None,
            )
            for trigger, _ in definition.reactions:
                if isinstance(trigger, _OnEvent):
                    payloads[name][trigger.name] = trigger.payload
        initials = [name for name, declaration in states.items() if declaration.initial]
        if len(initials) != 1:
            raise ValueError("machine requires exactly one initial state")
        specs = {name: work_spec(work) for name, work in works.items()}
        all_emits = {event for spec in specs.values() for event in spec.emits}
        for name, declaration in states.items():
            # The events the state's own work may return: its entry hook and reactions.
            hooks = [declaration.work, *(reaction.work for reaction in declaration.reactions)]
            emits = {event for hook in hooks if hook is not None for event in specs[hook].emits}
            if declaration.decision is not None:
                # The answers of a decision state are the events it returns.
                emits.update(declaration.decision.routes)
            for transition in declaration.transitions:
                if transition.event not in all_emits or transition.event in emits:
                    continue
                if not any(hooks):
                    raise ValueError(
                        f"internal event {transition.event!r} cannot be returned in {name}: "
                        "the state has no entry hook"
                    )
                raise ValueError(
                    f"internal event {transition.event!r} not declared in {name} work emits"
                )
        accepted = {
            edge.event for declaration in states.values() for edge in declaration.transitions
        }
        deferred = {event for declaration in states.values() for event in declaration.defer}
        for event in sorted((all_emits | deferred) - accepted):
            warnings.warn(
                f"event {event!r} is accepted by no state",
                MachineDiscoveryWarning,
                stacklevel=2,
            )
        spec = MachineSpec(
            name=self.__name__,
            input_schema=self.input_type.model_json_schema(),
            key_fields=self.key_fields,
            key_declarations=self.key_declarations,
            initial=initials[0],
            states=states,
            work_graphs=specs,
        )
        result = _MachineWorkflow(
            defaultdict(list),
            {},
            name=self.__name__,
            input_type=self.input_type,
            key=self.key_fields,
            cron=self.cron,
            webhook=self.webhook,
        )
        result.machine_spec = spec
        result.work_hooks = {work.name: hook for hook, work in captured_work.items()}
        self.works, self.payloads, self.decisions = works, payloads, decisions
        self._definition = result
        return result

    @property
    def spec(self) -> MachineSpec:
        spec = self().machine_spec
        assert spec is not None
        return spec

    def test(
        self,
        input: BaseInput | Mapping[str, JsonValue],
        *,
        stub: Mapping[Node, list[BaseModel | JsonValue]] | None = None,
    ):
        from .machine_test import MachineTest

        driver = MachineTest(self, input, stub=stub)
        driver._sync(driver._drive())
        return driver

    async def test_async(
        self,
        input: BaseInput | Mapping[str, JsonValue],
        *,
        stub: Mapping[Node, list[BaseModel | JsonValue]] | None = None,
    ):
        from .machine_test import MachineTest

        driver = MachineTest(self, input, stub=stub)
        await driver._drive()
        return driver

    @overload
    def send(
        self,
        key: MachineKey | str | NodeFuture,
        event: str | NodeFuture,
        payload: MachinePayload | NodeFuture = None,
        idempotency_key: str | NodeFuture | None = None,
        *,
        when: bool | NodeFuture = True,
    ) -> NodeFuture: ...

    @overload
    def send(
        self,
        key: MachineKey | str,
        event: str,
        payload: MachinePayload = None,
        idempotency_key: str | None = None,
        *,
        host: MachineHost,
    ) -> Coroutine[None, None, MachineEventReceipt]: ...

    def send(
        self,
        key: MachineKey | str | NodeFuture,
        event: str | NodeFuture,
        payload: MachinePayload | NodeFuture = None,
        idempotency_key: str | NodeFuture | None = None,
        *,
        host: MachineHost | None = None,
        when: bool | NodeFuture = True,
    ) -> NodeFuture | Coroutine[None, None, MachineEventReceipt]:
        """Declare a send; outside a workflow both host and replay identity are explicit."""
        from .machine_nodes import MachineNode

        if _workflow_context.get() is not None:
            if host is not None:
                raise TypeError("host= is not allowed in a declared machine step")
            return MachineNode(self)(
                key,
                event,
                payload=payload,
                idempotency_key=idempotency_key,
                when=when,
            )
        if host is None:
            raise TypeError("machine.send outside a workflow requires host=")
        if when is not True:
            raise TypeError("when= is only supported in declared graph operations")
        if (
            isinstance(key, NodeFuture)
            or isinstance(event, NodeFuture)
            or isinstance(payload, NodeFuture)
        ):
            raise TypeError("node futures require a workflow")
        if (
            not isinstance(idempotency_key, str)
            or not idempotency_key
            or len(idempotency_key) > 256
            or any(not c.isprintable() for c in idempotency_key)
        ):
            raise ValueError("idempotency_key must contain 1-256 printable characters")
        if not event or event in {".", ".."} or "/" in event:
            raise ValueError("event must be a nonempty path segment")
        if not isinstance(key, str) and len(key) != len(self.key_fields):
            raise ValueError("machine key has the wrong number of fields")
        return host.send(self.builder.__name__, key, event, payload, idempotency_key)

    def key(self, input: BaseInput | Mapping[str, JsonValue]) -> tuple[JsonValue, ...]:
        from .run_keys import derive_run_key

        return derive_run_key(self.input_type, self.spec.key_fields, input)


def machine(
    *,
    input: type[BaseInput],
    key: tuple[str, ...],
    cron: str | None = None,
    webhook: Webhook | bool | None = None,
) -> Callable[[Callable[[], State | None]], Machine]:
    if not issubclass(input, BaseInput):
        raise TypeError("machine input must be a BaseInput model")
    return lambda builder: Machine(builder, input, key, cron=cron, webhook=webhook)
