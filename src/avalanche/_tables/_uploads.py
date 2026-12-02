"""The seq fence shared by SQLite and object-store writer records.

Committed data stays. A live claim waits, as does another reaper's mark. Otherwise
mark before deleting, resume one's own mark after a crash, then record completion.
A commit cannot cross either mark; a fresh upload clears only a completed mark.
Hosts own transactions/CAS, claim liveness and deletion, not these decisions.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

from ._errors import TableError


class SeqState(BaseModel):
    model_config = ConfigDict(frozen=True)

    committed: bool = False
    claimed: bool = False
    reaping: int | None = None
    reaped: bool = False

    @property
    def expired(self) -> bool:
        return self.reaping is not None or self.reaped

    def for_upload(self) -> SeqState:
        if self.reaping is not None:
            raise TableError("upload_expired: files are being deleted; the step may retry")
        return self.model_copy(update={"reaped": False})

    def after_delete(self, owner: int) -> SeqState:
        if self.reaping != owner:
            return self
        return self.model_copy(update={"reaping": None, "reaped": True})


def reap_seq(
    state: SeqState, owner: int
) -> tuple[Literal["committed", "claimed", "busy", "reaping"], SeqState]:
    """Decide once under the host's write fence, returning the outcome and next state."""
    if state.committed:
        return "committed", state
    if state.claimed:
        return "claimed", state
    if state.reaping is not None:
        return "reaping" if state.reaping == owner else "busy", state
    return "reaping", state.model_copy(update={"reaping": owner, "reaped": False})
