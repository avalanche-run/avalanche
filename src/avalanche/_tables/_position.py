"""Streaming-table positions: which input commits a table has done, kept on every commit.

A streaming table's current position is the position of its latest commit
(``CommitRecord.position``); there is no separate cursor. A reader's position
says, per input table id, which input versions are done (``through`` low-water
mark plus sparse ``also`` above it) and which are quarantined. A source's
position is the user's own JSON under ``source``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, NonNegativeInt, PositiveInt

from ._errors import AlreadyConsumedError, NotQuarantinedError


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class InputDone(_Record):
    """The versions of one input table a reader has done or quarantined."""

    through: NonNegativeInt = 0
    """Every version up to this one is done."""
    also: tuple[PositiveInt, ...] = ()
    """Done versions above ``through``, ascending, never ``through + 1``."""
    quarantined: tuple[PositiveInt, ...] = ()

    def done(self, version: int) -> bool:
        return version <= self.through or version in self.also

    def with_done(self, version: int) -> InputDone:
        """This position plus ``version``, ``also`` folded into ``through`` when contiguous."""
        through, also = self.through, set(self.also) | {version}
        while through + 1 in also:
            through += 1
            also.remove(through)
        return self.model_copy(update={"through": through, "also": tuple(sorted(also))})


class SourceValue(_Record):
    source: JsonValue


class StreamPosition(_Record):
    """``CommitRecord.position`` of a streaming-table commit."""

    kind: Literal["position"] = "position"
    version: Literal[1] = 1
    value: SourceValue | dict[str, InputDone] = Field(union_mode="left_to_right")

    @classmethod
    def of(cls, stored: Mapping[str, JsonValue] | None) -> StreamPosition:
        """The position a commit stores; an empty reader position before any commit."""
        return cls(value={}) if stored is None else cls.model_validate(stored)

    def as_record(self) -> dict[str, JsonValue]:
        return self.model_dump(mode="json")


def unit_position(parent: StreamPosition, consumes: Mapping[str, int]) -> StreamPosition:
    """``parent`` plus the one input commit a unit consumed.

    Raises ``AlreadyConsumedError`` when ``parent`` already has it done: the
    at-most-once rule every host's committer applies under its commit lock.
    """
    ((table_id, version),) = consumes.items()
    if isinstance(parent.value, SourceValue):
        raise ValueError("a reader unit cannot follow a source position")
    current = parent.value.get(table_id, InputDone())
    if current.done(version):
        raise AlreadyConsumedError(f"input commit {table_id}/{version} is already done")
    return parent.model_copy(
        update={"value": {**parent.value, table_id: current.with_done(version)}}
    )


def release_quarantined(
    table_name: str, current: StreamPosition, version: int
) -> tuple[str, StreamPosition]:
    """Force-retry: the released commit id and the ``retry`` commit's position.

    Removes input ``version`` from ``quarantined``; ``NotQuarantinedError`` when the
    position does not hold it. One rule for both hosts.
    """
    inputs = {} if isinstance(current.value, SourceValue) else current.value
    held = [i for i, done in inputs.items() if version in done.quarantined]
    if not held:
        raise NotQuarantinedError(
            f"input version {version} is not quarantined in {table_name!r}"
        )
    (input_id,) = held
    done = inputs[input_id]
    released = done.model_copy(
        update={"quarantined": tuple(v for v in done.quarantined if v != version)}
    )
    return f"{input_id}/{version}", current.model_copy(
        update={"value": {**inputs, input_id: released}}
    )
