"""The refresh state of one data flow, and its two transitions, shared by every host.

A data flow runs one refresh at a time. Its state names the refresh running now,
whether one more refresh follows it, and a generation that every change bumps. A
host stores the state its own way (a SQLite row on the local operator, an object on
Delta) and writes a transition only if the generation is still the one it read
(compare-and-swap). So any number of triggers during one refresh queue exactly one
follow-up, a trigger racing the end of a refresh is never lost, and a refresh run is
started only after the write that names it as running succeeded.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

type RefreshTrigger = Literal["schedule", "commit", "manual", "follow_up"]


class RefreshState(BaseModel):
    """``running``: the refresh run now; ``follow_up``: one more refresh follows it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    running: str | None = None
    follow_up: bool = False
    generation: int = Field(default=0, ge=0)
    # The generation of the write that started ``running``: a host that derives a
    # refresh run's identity from (data flow, generation) re-derives it from this.
    started: int | None = None
    # Whether ``running`` is a full refresh: a host that creates the refresh run
    # again under the same identity (Delta's lost-reply replay) sends this input.
    running_full: bool = False
    # A refresh that left failed streaming units sets when its automatic follow-up
    # may start; any refresh that starts clears it (other triggers do not wait).
    follow_up_not_before: datetime | None = None


@dataclass(frozen=True)
class RefreshAnswer:
    """What a trigger did: started ``run_id``, or queued a follow-up of ``run_id``."""

    run_id: str
    queued_follow_up: bool


def triggered(
    state: RefreshState, new_run: Callable[[int], str], *, full: bool = False
) -> tuple[RefreshState, RefreshAnswer]:
    """The state after a trigger: a new running refresh, or the follow-up queued.

    ``new_run(generation)`` names the refresh run the written state starts; ``full``
    is recorded for it. A trigger that only queues a follow-up queues a normal one.
    """
    generation = state.generation + 1
    if state.running is not None:
        queued = state.model_copy(update={"follow_up": True, "generation": generation})
        return queued, RefreshAnswer(state.running, queued_follow_up=True)
    run_id = new_run(generation)
    started = state.model_copy(
        update={
            "running": run_id,
            "follow_up": False,
            "generation": generation,
            "started": generation,
            "running_full": full,
            "follow_up_not_before": None,
        }
    )
    return started, RefreshAnswer(run_id, queued_follow_up=False)


def claimed(state: RefreshState, claim: str) -> RefreshState | None:
    """The state while an operation that needs the data flow idle (a reset) runs.

    ``None`` when a refresh is running. ``claim`` holds the data flow as if it were a
    refresh, but starts no run (``started`` stays unset); triggers meanwhile queue
    one follow-up, which ``ended(state, claim, ...)`` starts.
    """
    if state.running is not None:
        return None
    return state.model_copy(
        update={
            "running": claim,
            "follow_up": False,
            "generation": state.generation + 1,
            "started": None,
            "running_full": False,
        }
    )


def ended(
    state: RefreshState, run_id: str, new_run: Callable[[int], str]
) -> tuple[RefreshState, str | None] | None:
    """The state after refresh ``run_id`` ended, and the follow-up run it starts.

    ``None`` when ``run_id`` is not the running refresh (its end was applied already).
    """
    if state.running != run_id:
        return None
    generation = state.generation + 1
    follow_up = new_run(generation) if state.follow_up else None
    after = state.model_copy(
        update={
            "running": follow_up,
            "follow_up": False,
            "generation": generation,
            "started": None if follow_up is None else generation,
            "running_full": False,  # a follow-up is a normal refresh
            # A follow-up that starts now no longer waits for a backoff.
            "follow_up_not_before": (
                state.follow_up_not_before if follow_up is None else None
            ),
        }
    )
    return after, follow_up


FOLLOW_UP_BACKOFF_CAP_SECONDS = 3600.0


def follow_up_backoff(attempts: int, first_seconds: float = 60.0) -> float:
    """Seconds before the follow-up of a refresh whose failed units have ``attempts``.

    1 min after the first failed attempt, doubling per attempt, at most 1 h.
    """
    return min(first_seconds * 2 ** (attempts - 1), FOLLOW_UP_BACKOFF_CAP_SECONDS)
