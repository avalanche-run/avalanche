"""Lightweight authoring mirror of delta_api_spec.manifests machine contracts.

Like WaitSpec, these descriptors contain JSON only, never live Python work.
Delta validates the exported document at its manifest admission boundary.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from .machine_host import MachineOpSpec
from .mapping import MapSpec
from .policies import StepPolicy, WaitSpec
from .run_steps import RunOpSpec

MIN_REACTION_INTERVAL_SECONDS = 60
_CRON_BASELINE = datetime(2000, 1, 1, tzinfo=UTC)
_RANDOM_CRON_MEMBER = re.compile(r"(?i:r)(?:\(\d+-\d+\))?(?:/\d+)?")


def _valid_reaction_cron(expression: str) -> bool:
    """Five fields, each one valid, and a time that comes around.

    A random member (``R``) is refused because every host must compute the same
    ticks; an expression that never matches (``0 0 31 2 *``) has no next tick.
    """
    # Imported here so that importing the SDK does not load croniter for the
    # machines, nearly all of them, that have no cron reaction.
    from croniter import CroniterBadDateError, croniter

    fields = expression.split()
    if len(fields) != 5 or not croniter.is_valid(expression):
        return False
    if any(_RANDOM_CRON_MEMBER.fullmatch(member) for f in fields for member in f.split(",")):
        return False
    try:
        croniter(expression, _CRON_BASELINE).get_next(datetime)
    except CroniterBadDateError:
        return False
    return True


class MachineTransitionSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    event: str = Field(min_length=1)
    target: str
    payload_schema: dict[str, JsonValue] | None = None


class MachineTimerSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    delay_seconds: float = Field(ge=0, allow_inf_nan=False)
    target: str


class MachineReactionSpec(BaseModel):
    """Work a state runs without leaving it, on exactly one trigger.

    The trigger is a fixed interval, a five-field UTC cron expression, or an event.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    work: str
    interval_seconds: float | None = Field(
        default=None, allow_inf_nan=False, exclude_if=lambda value: value is None
    )
    cron: str | None = Field(default=None, exclude_if=lambda value: value is None)
    event: str | None = Field(
        default=None, min_length=1, exclude_if=lambda value: value is None
    )
    payload_schema: dict[str, JsonValue] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


def route_event_name(value: JsonValue) -> str:
    """The event name of one value of a decision's route field.

    A string is its own name; a boolean is ``"true"`` or ``"false"``.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str) and value:
        return value
    raise ValueError("a decision is routed by a nonempty string or a boolean")


class MachineDecisionSpec(BaseModel):
    """What makes a state a decision state: its card and how the answer leaves it.

    A decision state runs no work. It shows ``wait`` (a decision: schema, prompt,
    what to show, timeout and timeout answer) and waits for a typed answer.
    ``route`` names one field of the answer; ``routes`` are that field's values
    as event names, each one a transition of the state.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    wait: WaitSpec
    route: str = Field(min_length=1)
    routes: tuple[str, ...] = Field(min_length=1)


class MachineStateSpec(BaseModel):
    """One state: its entry work, its ways out, and its exit work and reactions.

    The exit work, the reactions and the decision are left out of the exported
    JSON when unset.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    work: str | None = Field(default=None, exclude_if=lambda value: value is None)
    initial: bool = False
    final: bool = False
    defer: tuple[str, ...] = ()
    transitions: tuple[MachineTransitionSpec, ...] = ()
    timers: tuple[MachineTimerSpec, ...] = ()
    exit_work: str | None = Field(default=None, exclude_if=lambda value: value is None)
    reactions: tuple[MachineReactionSpec, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    decision: MachineDecisionSpec | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


def _decision_state_error(name: str, state: MachineStateSpec) -> str | None:
    """Why a decision state cannot be loaded, or None. ``state.decision`` is set."""
    decision = state.decision
    assert decision is not None
    wait = decision.wait
    if wait.kind != "decision":
        return f"decision state {name} declares a {wait.kind} wait"
    if state.initial or state.final:
        return f"decision state {name} cannot be the initial or a final state"
    if state.work is not None or state.exit_work is not None or state.reactions:
        return f"decision state {name} runs no work: it takes no hook and no reaction"
    if state.timers:
        return (
            f"decision state {name} takes no deadline: give the decision a timeout "
            "and a timeout answer"
        )
    if wait.approvers is not None or wait.assignees:
        return f"decision state {name} takes no approvers or assignees"
    if (
        wait.show_node_id is not None
        or wait.map_items is not None
        or wait.map_source_node_id is not None
        or wait.map_max_items is not None
    ):
        return f"decision state {name} shows a constant or its own data, and is not mapped"
    if len(set(decision.routes)) != len(decision.routes):
        return f"decision state {name} has a duplicate route value"
    properties = wait.schema_.get("properties")
    if not isinstance(properties, dict) or decision.route not in properties:
        return (
            f"decision state {name} is routed by {decision.route!r}, not a field of its answer"
        )
    events = {transition.event for transition in state.transitions}
    for value in decision.routes:
        if value not in events:
            return (
                f"decision state {name} has no transition for the answer "
                f"{decision.route}={value!r}"
            )
    if wait.timeout_seconds is not None and wait.on_timeout is None:
        return f"decision state {name} has a timeout and no timeout answer: declare on_timeout"
    if wait.timeout_seconds == 0:
        return f"decision state {name} has a zero-second timeout; give it a positive one"
    if wait.on_timeout is not None:
        answer = wait.on_timeout.get(decision.route)
        try:
            routed = route_event_name(answer)
        except ValueError:
            routed = None
        if routed not in decision.routes:
            return (
                f"decision state {name} has a timeout answer "
                f"{decision.route}={answer!r} that no route takes"
            )
    return None


class MachineMapSpec(MapSpec):
    sources: tuple[str | int, ...] = ()


class MachineWorkSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    node_ids: tuple[str, ...] = Field(max_length=64)
    graph: dict[str, tuple[str, ...]]
    node_slugs: dict[str, str]
    node_types: dict[str, str]
    node_policies: dict[str, StepPolicy]
    node_waits: dict[str, WaitSpec] = Field(default_factory=dict)
    node_machines: dict[str, MachineOpSpec] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    node_runs: dict[str, RunOpSpec] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    map_specs: dict[str, MachineMapSpec] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    node_emits: dict[str, tuple[str, ...]]
    node_output_schemas: dict[str, dict[str, object]] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    emits: tuple[str, ...] = ()
    output_node_id: str | None = None
    output_schema: dict[str, JsonValue] | None = None

    @model_validator(mode="after")
    def validate_work(self) -> MachineWorkSpec:
        positions = {name: index for index, name in enumerate(self.node_ids)}
        if len(positions) != len(self.node_ids):
            raise ValueError("duplicate work node IDs")
        nodes = set(positions)
        if not set(self.node_output_schemas).issubset(nodes):
            raise ValueError("node_output_schemas keys must be a subset of node_ids")
        for metadata in (self.node_slugs, self.node_types, self.node_policies, self.node_emits):
            if set(metadata) != nodes:
                raise ValueError("work node metadata must cover exactly node_ids")
        if not set(self.map_specs) <= nodes:
            raise ValueError("unknown work map node")
        expanded = (
            len(nodes)
            + sum(spec.max_items for spec in self.map_specs.values())
            + sum(wait.map_max_items or 0 for wait in self.node_waits.values())
        )
        if expanded > 64:
            raise ValueError(
                "state state entry work exceeds 64 nodes including mapped children"
            )
        if not set(self.node_runs) <= nodes:
            raise ValueError("unknown work run node")
        if not set(self.node_machines) <= nodes:
            raise ValueError("unknown work machine node")
        if not set(self.node_waits) <= nodes:
            raise ValueError("unknown work wait node")
        for parent, children in self.graph.items():
            if parent not in nodes or not set(children) <= nodes:
                raise ValueError("unknown work graph node")
            if any(positions[parent] >= positions[child] for child in children):
                raise ValueError("work node_ids must be topological (no cycles)")
        if self.output_node_id is not None and self.output_node_id not in nodes:
            raise ValueError("unknown work output node")
        expected = (
            self.node_emits[self.output_node_id] if self.output_node_id is not None else ()
        )
        if self.emits != expected:
            raise ValueError("work emits must match its returned node emits")
        return self


class MachineSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal["avalanche.machine/v1"] = "avalanche.machine/v1"
    name: str
    input_schema: dict[str, JsonValue]
    key_fields: tuple[str, ...] = Field(min_length=1)
    key_declarations: dict[str, JsonValue] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    initial: str
    states: dict[str, MachineStateSpec]
    work_graphs: dict[str, MachineWorkSpec]

    @model_validator(mode="after")
    def validate_machine(self) -> MachineSpec:
        initials = [name for name, state in self.states.items() if state.initial]
        if initials != [self.initial]:
            raise ValueError("machine requires exactly one initial state")
        properties = self.input_schema.get("properties", {})
        if not isinstance(properties, dict) or not set(self.key_fields) <= properties.keys():
            raise ValueError("machine key fields must be declared input fields")
        if len(set(self.key_fields)) != len(self.key_fields):
            raise ValueError("duplicate machine key fields")
        for name, state in self.states.items():
            if state.decision is not None:
                error = _decision_state_error(name, state)
                if error is not None:
                    raise ValueError(error)
            if state.work is not None and state.work not in self.work_graphs:
                raise ValueError(f"unknown work graph for state {name}")
            if state.final and (state.transitions or state.timers):
                raise ValueError(f"final state {name} has outgoing transitions")
            if state.final and state.exit_work is not None:
                raise ValueError(f"final state {name} has an exit hook")
            if state.final and state.reactions:
                raise ValueError(f"final state {name} has reactions")
            if not (
                state.final
                or state.work is not None
                or state.transitions
                or state.timers
                or state.reactions
            ):
                raise ValueError(
                    f"state {name} can never do anything: it has no entry hook, "
                    "transitions, deadlines or reactions"
                )
            if state.work is None and any(timer.delay_seconds == 0 for timer in state.timers):
                # Nothing runs on entry, so a zero deadline would leave at once and,
                # through another such state, switch states as fast as the host saves.
                raise ValueError(
                    f"state {name} has no entry hook and a zero-second deadline; "
                    "give the deadline a positive delay"
                )
            events = [transition.event for transition in state.transitions]
            if len(events) != len(set(events)):
                raise ValueError(f"duplicate event transition in state {name}")
            for edge in (*state.transitions, *state.timers):
                if edge.target not in self.states:
                    raise ValueError(f"unknown target state {edge.target}")
            if state.exit_work is not None:
                if state.exit_work not in self.work_graphs:
                    raise ValueError(f"unknown exit work graph for state {name}")
                if self.work_graphs[state.exit_work].emits:
                    raise ValueError(f"exit work for state {name} declares events")
            reacted: set[str] = set()
            for reaction in state.reactions:
                if reaction.work not in self.work_graphs:
                    raise ValueError(f"unknown reaction work graph for state {name}")
                triggers = (reaction.interval_seconds, reaction.cron, reaction.event)
                if sum(trigger is not None for trigger in triggers) != 1:
                    raise ValueError(
                        f"a reaction in state {name} needs exactly one trigger: "
                        "interval_seconds, cron or event"
                    )
                if reaction.payload_schema is not None and reaction.event is None:
                    raise ValueError(
                        f"a reaction in state {name} has a payload schema but no event"
                    )
                if (
                    reaction.interval_seconds is not None
                    and reaction.interval_seconds < MIN_REACTION_INTERVAL_SECONDS
                ):
                    raise ValueError(
                        f"a reaction interval in state {name} is under "
                        f"{MIN_REACTION_INTERVAL_SECONDS} seconds"
                    )
                if reaction.cron is not None and not _valid_reaction_cron(reaction.cron):
                    raise ValueError(
                        f"reaction cron {reaction.cron!r} in state {name} is not a valid "
                        "five-field expression"
                    )
                if reaction.event is None:
                    continue
                if reaction.event in events:
                    raise ValueError(
                        f"event {reaction.event!r} in state {name} is both a transition "
                        "and a reaction"
                    )
                if reaction.event in reacted:
                    raise ValueError(
                        f"event {reaction.event!r} in state {name} has two reactions"
                    )
                reacted.add(reaction.event)
        return self
