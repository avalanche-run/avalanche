"""Clock-neutral machine transition and inbox policy, shared by hosts and tests.

The caller owns execution, clocks, payload validation and persistence. A reducer
never executes work or mutates an inbox. Timers are supplied as entry deadlines,
ticks as the next time of each timed reaction.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, JsonValue

from .machine_spec import MachineReactionSpec, MachineSpec
from .policies import Event, NonRetryableError

MachineValue = BaseModel | JsonValue


class InboxFact(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    event: str
    kind: str


@dataclass(frozen=True)
class BufferedEvent:
    name: str
    payload: MachineValue
    size: int


@dataclass(frozen=True)
class MachineRecord:
    state: str
    payload: MachineValue = None
    # The end of the work that last finished (the entry hook or a reaction) has been
    # handled: its returned event considered, and the ticks that fell while it ran
    # skipped. Cleared when a reaction is started, so each is done once per work.
    internal_consumed: bool = False


@dataclass(frozen=True)
class MachineTick:
    """The next tick of one timed reaction of the current state entry."""

    # The reaction's position in the state's reactions, as written.
    reaction: int
    due: float
    # Ticks skipped since this reaction last ran; its next run takes the count.
    skipped: int = 0


@dataclass(frozen=True)
class MachineReactionRun:
    """A reaction the host runs now, on the state's data, without leaving the state."""

    reaction: int
    work: str
    trigger: Literal["tick", "event"]
    tick_at: float | None = None
    skipped_ticks: int = 0
    event: str | None = None
    payload: MachineValue = None


@dataclass(frozen=True)
class MachineTransition:
    target: str
    event: str | None
    source: Literal["internal", "external", "timer"]
    payload: MachineValue


@dataclass(frozen=True)
class MachineReduction:
    """The next move. At most one of finished, transition and reaction is set.

    Leaving a state that has an exit hook takes two steps: ``transition`` is the way
    out, already chosen; the host runs ``exit_work`` on the data of the state being
    left, then applies ``record`` whatever that work's outcome.
    """

    record: MachineRecord
    finished: bool = False
    transition: MachineTransition | None = None
    consumed_index: int | None = None
    reaction: MachineReactionRun | None = None
    exit_work: str | None = None
    # The state's ticks after this move; none once the state is left.
    ticks: tuple[MachineTick, ...] = ()


def retain_inbox(
    inbox: Sequence[BufferedEvent],
    accepts: Collection[str],
    defer: Collection[str],
) -> tuple[tuple[BufferedEvent, ...], tuple[InboxFact, ...]]:
    retained = tuple(event for event in inbox if event.name in accepts or event.name in defer)
    dropped = tuple(
        InboxFact(event=event.name, kind="event_dropped")
        for event in inbox
        if event.name not in accepts and event.name not in defer
    )
    return retained, dropped


def consumable_index(inbox: Sequence[BufferedEvent], accepts: Collection[str]) -> int | None:
    return next((index for index, event in enumerate(inbox) if event.name in accepts), None)


def handled_events(
    transitions: Iterable[str], reactions: Iterable[MachineReactionSpec]
) -> tuple[str, ...]:
    """The outside events a state handles: those with a transition or with a reaction.

    Both kinds are kept in the inbox on entry and taken from it in arrival order.
    """
    return (
        *transitions,
        *(reaction.event for reaction in reactions if reaction.event is not None),
    )


def _cron_after(expression: str, time: float) -> float:
    """The first time strictly after ``time`` that a five-field UTC cron expression matches."""
    # Imported here so that importing the SDK does not load croniter for the
    # machines, nearly all of them, that have no cron reaction.
    from croniter import croniter

    start = datetime.fromtimestamp(time, UTC)
    return croniter(expression, start).get_next(datetime).timestamp()


def _grid_steps(due: float, interval: float, time: float, *, after: bool) -> int:
    """Intervals from ``due`` to the first grid time at ``time`` or later; never negative.

    With ``after``, to the first grid time strictly later than ``time``. The grid of
    a tick is its due time plus whole intervals.
    """

    def reached(steps: int) -> bool:
        at = due + steps * interval
        return at > time if after else at >= time

    steps = max(0, math.floor((time - due) / interval))
    # Division and multiplication may round differently by one step.
    while not reached(steps):
        steps += 1
    while steps > 0 and reached(steps - 1):
        steps -= 1
    return steps


def first_ticks(
    reactions: Sequence[MachineReactionSpec], entered_at: float
) -> tuple[MachineTick, ...]:
    """The ticks of a state just entered, one for each timed reaction.

    An interval ticks first one interval after entry, on a grid fixed from entry
    that starts afresh on each entry, the same state or not. A cron expression
    ticks first at its next matching time after entry.
    """
    return tuple(
        MachineTick(
            index,
            _cron_after(reaction.cron, entered_at)
            if reaction.cron is not None
            else entered_at + reaction.interval_seconds,
        )
        for index, reaction in enumerate(reactions)
        if reaction.event is None
    )


def _next_tick(reaction: MachineReactionSpec, due: float, now: float) -> float:
    """The first tick time strictly after ``now`` of a reaction whose tick is ``due``."""
    if reaction.cron is not None:
        return _cron_after(reaction.cron, now)
    interval = reaction.interval_seconds
    return due + _grid_steps(due, interval, now, after=True) * interval


def _skip_busy_ticks(
    ticks: Sequence[MachineTick],
    reactions: Sequence[MachineReactionSpec],
    busy_since: float,
    now: float,
) -> tuple[MachineTick, ...]:
    """Skip and count the ticks whose time fell strictly inside the busy period.

    A tick already due when the state became busy stays due and runs once.
    """
    result = []
    for tick in ticks:
        reaction = reactions[tick.reaction]
        if reaction.cron is not None:
            # One step per matching time of the busy period; a cron matches at most
            # once a minute.
            pending = tick.due > busy_since
            at = tick.due if pending else _cron_after(reaction.cron, busy_since)
            skipped = tick.skipped
            while at < now:
                skipped += 1
                at = _cron_after(reaction.cron, at)
            result.append(MachineTick(tick.reaction, at if pending else tick.due, skipped))
            continue
        interval = reaction.interval_seconds
        first = _grid_steps(tick.due, interval, busy_since, after=True)
        end = _grid_steps(tick.due, interval, now, after=False)
        due = tick.due + end * interval if first == 0 else tick.due
        result.append(MachineTick(tick.reaction, due, tick.skipped + max(0, end - first)))
    return tuple(result)


def reduce_machine(
    spec: MachineSpec,
    record: MachineRecord,
    inbox: Sequence[BufferedEvent],
    timers: Sequence[tuple[float, str]],
    outcome: MachineValue,
    now: float,
    *,
    work_done: bool,
    ticks: Sequence[MachineTick] = (),
    busy_since: float | None = None,
    reaction: int | None = None,
) -> MachineReduction:
    """Select the next move of a machine from its spec; see ``reduce_state``.

    ``reaction`` is the position of the reaction that returned ``outcome``; None
    when the entry hook did. A state with no entry hook has finished its work on entry.
    """
    declaration = spec.states[record.state]
    work = declaration.work if reaction is None else declaration.reactions[reaction].work
    return reduce_state(
        record,
        inbox,
        timers,
        outcome,
        now,
        final=declaration.final,
        transitions={edge.event: edge.target for edge in declaration.transitions},
        emits=() if work is None else spec.work_graphs[work].emits,
        work_done=work_done or declaration.work is None,
        reactions=declaration.reactions,
        exit_work=declaration.exit_work,
        ticks=ticks,
        busy_since=busy_since,
    )


def reduce_state(
    record: MachineRecord,
    inbox: Sequence[BufferedEvent],
    timers: Sequence[tuple[float, str]],
    outcome: MachineValue,
    now: float,
    *,
    final: bool,
    transitions: Mapping[str, str],
    emits: Collection[str],
    work_done: bool,
    reactions: Sequence[MachineReactionSpec] = (),
    exit_work: str | None = None,
    ticks: Sequence[MachineTick] = (),
    busy_since: float | None = None,
) -> MachineReduction:
    """Select the next move of a state that is free, in this order.

    1. A final state finishes the run.
    2. The earliest passed deadline takes its transition.
    3. The event returned by the work that just finished takes its transition,
       if the state has one. A returned event never selects a reaction.
    4. The earliest due tick runs its reaction; ticks due at the same moment run
       one after the other, in the order written.
    5. The oldest outside event the state handles takes its transition or runs
       its reaction.

    The current state is given by what the rule reads: whether it is final, its
    transitions as event to target, its reactions, its exit work, and the events
    that the work that just finished (the entry hook or a reaction) may return.
    A host that stores the spec in another form calls this directly.

    Nothing interrupts running work: ``work_done`` is false while the entry hook
    runs, and the host does not ask while a reaction or the exit hook runs. A
    state with no entry hook has finished its work on entry: ``reduce_machine``
    reads that from the spec, and a direct caller passes ``work_done`` true. Equal
    timer deadlines retain declaration order. None payloads preserve the previous
    transition payload.

    ``busy_since`` is when the work that last finished started (the entry time for
    the entry hook). It is read once, when the rules are first asked after that
    work: a tick whose time fell strictly inside the busy period is skipped and
    counted, and its next time is the first grid time not before ``now``. A tick
    whose time passed while the state was free runs once, however late, and its
    next time is the first grid time after ``now``.
    """
    if not work_done:
        return MachineReduction(record, ticks=tuple(ticks))
    if final:
        return MachineReduction(record, finished=True)
    expired = [(due, target) for due, target in timers if due <= now]
    transition = None
    index = None
    consumed = record.internal_consumed
    if expired:
        _, target = min(expired, key=lambda timer: timer[0])
        transition = MachineTransition(target, None, "timer", None)
    else:
        if not consumed:
            consumed = True
            if busy_since is not None:
                ticks = _skip_busy_ticks(ticks, reactions, busy_since, now)
            if isinstance(outcome, Event) and outcome.name is not None:
                if outcome.name not in emits:
                    raise NonRetryableError(f"undeclared workflow event {outcome.name!r}")
                if outcome.name in transitions:
                    transition = MachineTransition(
                        transitions[outcome.name], outcome.name, "internal", outcome.output
                    )
        run = None
        due = [tick for tick in ticks if tick.due <= now]
        if transition is None and due:
            tick = min(due, key=lambda item: (item.due, item.reaction))
            following = _next_tick(reactions[tick.reaction], tick.due, now)
            ticks = tuple(
                MachineTick(tick.reaction, following) if item is tick else item
                for item in ticks
            )
            run = MachineReactionRun(
                tick.reaction,
                reactions[tick.reaction].work,
                "tick",
                tick_at=tick.due,
                skipped_ticks=tick.skipped,
            )
        if transition is None and run is None:
            index = consumable_index(inbox, handled_events(transitions, reactions))
            if index is not None:
                event = inbox[index]
                if event.name in transitions:
                    transition = MachineTransition(
                        transitions[event.name], event.name, "external", event.payload
                    )
                else:
                    position = next(
                        position
                        for position, reaction in enumerate(reactions)
                        if reaction.event == event.name
                    )
                    run = MachineReactionRun(
                        position,
                        reactions[position].work,
                        "event",
                        event=event.name,
                        payload=event.payload,
                    )
        if run is not None:
            return MachineReduction(
                MachineRecord(record.state, record.payload),
                consumed_index=index,
                reaction=run,
                ticks=tuple(ticks),
            )
    if transition is None:
        return MachineReduction(
            MachineRecord(record.state, record.payload, consumed), ticks=tuple(ticks)
        )
    payload = transition.payload if transition.payload is not None else record.payload
    return MachineReduction(
        MachineRecord(transition.target, payload),
        transition=transition,
        consumed_index=index,
        exit_work=exit_work,
    )
