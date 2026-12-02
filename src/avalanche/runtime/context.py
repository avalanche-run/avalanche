from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
)

from avalanche.file import File as File


class BaseInput(BaseModel):
    """Base class for workflow run input models."""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")


class BaseContext(BaseModel):
    """Base class for workflow run context models."""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")


class Rerun(BaseModel):
    """Run-scoped request to re-execute part of a previous workflow run."""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    run_id: str
    start: tuple[str, ...]
    mode: Literal["autorun", "lazy"] = "autorun"
    deployment_id: str | None = None
    row_sources: dict[str, str] = Field(default_factory=dict)
    """A planned rerun's skipped steps by slug, with the run holding each one's rows."""

    @field_validator("start", mode="before")
    @classmethod
    def _normalize_start(cls, value: Any) -> tuple[str, ...]:
        if isinstance(value, str):
            return (value,)
        if isinstance(value, (list, tuple)):
            return tuple(value)
        return value

    @field_validator("start")
    @classmethod
    def _validate_start(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise ValueError("rerun start must include at least one node slug")
        if any(not isinstance(item, str) or not item for item in value):
            raise ValueError("rerun start entries must be non-empty strings")
        return value


class RunContext(BaseContext):
    """Runtime metadata injected into annotated node parameters."""

    run_id: str
    workflow_name: str
    executor_type: str = "local"
    rerun: Rerun | None = None
    node_id: str | None = None
    node_name: str | None = None
    node_slug: str | None = None
    lineage_vector: dict[str, str] = Field(default_factory=dict, exclude=True)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @property
    def step_key(self) -> str:
        """Stable logical operation key; never contains an attempt/generation ID."""
        if self.node_id is None:
            raise ValueError("step_key is only available inside a node invocation")
        mapped = re.fullmatch(r"(.+)\[(0|[1-9][0-9]*)\]", self.node_id)
        if mapped is not None:
            return f"{self.run_id}:{mapped.group(1)}:{mapped.group(2)}"
        return f"{self.run_id}:{self.node_id}"

    def for_node(self, *, node_id: str, node_name: str, node_slug: str) -> "RunContext":
        return self.model_copy(
            update={
                "node_id": node_id,
                "node_name": node_name,
                "node_slug": node_slug,
                "lineage_vector": dict(self.lineage_vector),
            }
        )


_current_run_context: ContextVar[RunContext | None] = ContextVar(
    "_current_run_context",
    default=None,
)


def get_current_run_context() -> RunContext | None:
    """Return the RunContext for the currently executing workflow node, if any."""
    return _current_run_context.get()


# Counters that start over with each step invocation (each attempt), so whatever
# a step opens in order (table writers) gets the same ordinal in every attempt.
_invocation_counters: ContextVar[dict[str, int] | None] = ContextVar(
    "_invocation_counters",
    default=None,
)


def next_invocation_ordinal(key: str) -> int:
    """The next ordinal (0, 1, ...) for ``key`` in the step invocation running now.

    Raises ``LookupError`` outside a step invocation.
    """
    counters = _invocation_counters.get()
    if counters is None:
        raise LookupError("no step invocation is running")
    ordinal = counters.get(key, 0)
    counters[key] = ordinal + 1
    return ordinal


@contextmanager
def step_invocation(context: RunContext) -> Iterator[None]:
    """One step invocation: its RunContext and fresh ordinal counters, for any host."""
    token = _current_run_context.set(context)
    counters_token = _invocation_counters.set({})
    try:
        yield
    finally:
        _invocation_counters.reset(counters_token)
        _current_run_context.reset(token)


def _run_with_context(context: RunContext, fn: Any, /, *args: Any, **kwargs: Any) -> Any:
    """Execute a function with a RunContext available to framework helpers."""
    from runtime._async import resolve_awaitable

    with step_invocation(context):
        return resolve_awaitable(fn(*args, **kwargs))


def run_with_context(context: RunContext, fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Execute a function with a RunContext available to framework helpers."""
    return _run_with_context(context, fn, *args, **kwargs)
