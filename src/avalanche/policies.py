"""Versioned, provider-neutral contracts pinned at workflow admission.

This is metadata, not an external-effect exactly-once guarantee. Durable hosts
must commit an attempt-start fence for hold/fail before entering user code.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

UncertaintyPolicy = Literal["retry", "hold", "fail"]
MAX_GENERATION = 8


_FAILURE_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class NonRetryableError(Exception):
    """A known terminal failure; remaining automatic retries are skipped.

    A subclass may name its failure with ``code``, a stable snake_case word that
    every host shows with the step's error.
    """

    retryable = False
    outcome_unknown = False
    code: ClassVar[str | None] = None

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        if cls.code is not None and not _FAILURE_CODE.fullmatch(cls.code):
            raise TypeError(
                f"{cls.__name__}.code must be snake_case of at most 64 characters, "
                f"got {cls.code!r}"
            )


def failure_code(exc: BaseException) -> str | None:
    """The code a step's failure names itself by, or ``None`` for an unnamed one."""
    return exc.code if isinstance(exc, NonRetryableError) else None


def is_failure_code(value: object) -> bool:
    """Whether ``value`` is a well-formed failure code; hosts check codes they did not make."""
    return isinstance(value, str) and _FAILURE_CODE.fullmatch(value) is not None


class OutcomeUnknownError(Exception):
    """An external operation may have completed; apply on_uncertain policy."""

    outcome_unknown = True


class DecisionTimeoutError(NonRetryableError):
    """A decision expired without a declared typed timeout outcome."""

    code = "decision_timeout"


class StepPolicy(BaseModel):
    """Extra attempts, bounded by the host's hard generation ceiling."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    retries: int = Field(default=MAX_GENERATION - 1, ge=0, strict=True)
    on_uncertain: UncertaintyPolicy = "retry"

    @property
    def effective_retries(self) -> int:
        return min(self.retries, MAX_GENERATION - 1)


class Event[T = JsonValue](BaseModel):
    """Typed decision answer or named work event; audit identity is separate.

    Decisions subclass this model with their own fields. Named work events carry
    ``name`` and ``output``; unset envelope fields stay off the decision wire. A
    machine state's event may carry a data frame (``Event[pl.DataFrame]``): the
    frame is stored and the next state entry receives it by reference, so frame
    types are allowed as ``T``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)
    name: str | None = Field(default=None, min_length=1, exclude_if=lambda value: value is None)
    output: T = Field(default=None, exclude_if=lambda value: value is None)


class _NamedEvent[T](Event[T]):
    name: str | None = Field(..., min_length=1)
    output: T = Field(...)


def event[T](name: str, output: T) -> Event[T]:
    """Return one typed value containing a transition name and its data output."""
    return _NamedEvent[T](name=name, output=output)


class WaitSpec(BaseModel):
    """Serializable admission contract. Deadline is computed once when armed.

    ``schema_`` is exported as ``schema`` on the wire. Models/classes are kept
    only in the live authoring node, never in discovery or cached descriptors.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    @model_validator(mode="after")
    def validate_json_contract(self) -> WaitSpec:
        json.dumps(self.model_dump(mode="json"), allow_nan=False)
        if self.until is not None and self.until.utcoffset() is None:
            raise ValueError("until must be timezone-aware")
        return self

    kind: Literal["sleep", "event", "decision", "run"]
    run_start_node_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    timeout_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    until: datetime | None = None
    key: str | None = None
    schema_: dict[str, JsonValue] = Field(default_factory=dict, alias="schema")
    prompt: str | None = None
    show_node_id: str | None = None
    show_index: int | None = None
    show: JsonValue = None
    on_timeout: dict[str, JsonValue] | None = None
    # No longer authored or read. Accepted for one release so discovery caches and
    # manifests written by earlier versions still load.
    assignees: tuple[str, ...] = ()
    approvers: tuple[str, ...] | None = None
    map_items: list[JsonValue] | None = None
    map_source_node_id: str | None = None
    map_source_index: int | None = None
    map_max_items: int | None = Field(default=None, ge=0, le=64, strict=True)
