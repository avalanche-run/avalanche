"""The frame owner and store in effect while a run's steps execute."""

from __future__ import annotations

import threading
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from ._io import write_frame
from ._models import FrameOwner, FrameRef
from ._store import FrameStore


class _WrittenFrames:
    """Frames this scope already stored, by object, so each is written once.

    A step result is encoded more than once (its step result, a saved output, the
    run result) and a ``Chunks`` parameter needs the reference of a frame still in
    memory; all of them reuse the first write. Entries go when the frame does.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._refs: dict[int, tuple[weakref.ref[object], FrameRef]] = {}

    def get_or_write(self, value: object, scope: FrameScope) -> FrameRef:
        key = id(value)
        with self._lock:
            entry = self._refs.get(key)
            if entry is not None and entry[0]() is value:
                return entry[1]
            ref = write_frame(value, scope.owner, scope.store)

            def forget(dead: weakref.ref[object], key: int = key) -> None:
                # Runs from garbage collection: no lock, and only its own entry.
                current = self._refs.get(key)
                if current is not None and current[0] is dead:
                    self._refs.pop(key, None)

            self._refs[key] = (weakref.ref(value, forget), ref)
            return ref


@dataclass(frozen=True)
class FrameScope:
    """Where frames returned now are written, and who owns them."""

    owner: FrameOwner
    store: FrameStore
    _written: _WrittenFrames = field(default_factory=_WrittenFrames, compare=False, repr=False)

    def store_frame(self, value: object) -> FrameRef:
        """Write ``value`` under this scope once and return its reference."""
        return self._written.get_or_write(value, self)


class FrameScopeError(RuntimeError):
    """A frame was returned or read where no frame store is open."""


_FRAME_SCOPE: ContextVar[FrameScope | None] = ContextVar("avalanche_frame_scope", default=None)


@contextmanager
def frame_scope(owner: FrameOwner, store: FrameStore) -> Iterator[FrameScope]:
    """Open a frame scope for the code run inside it.

    The host opens one around a run (the local run worker: the run as owner,
    the store in ``lake/`` beside ``state.db``). Threads and tasks started
    inside inherit it through the copied context, as the run driver does.
    A machine state entry opens its own scope with the entry as owner.
    """
    scope = FrameScope(owner=owner, store=store)
    token = _FRAME_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _FRAME_SCOPE.reset(token)


def current_frame_scope() -> FrameScope | None:
    """The innermost open frame scope, or None outside any."""
    return _FRAME_SCOPE.get()


def require_frame_scope() -> FrameScope:
    """The open frame scope; raises ``FrameScopeError`` outside one."""
    scope = _FRAME_SCOPE.get()
    if scope is None:
        raise FrameScopeError(
            "no frame store is open here: frames are stored by the local operator "
            "(`ava operator` / `ava dev`) for runs whose id is letters, digits, '_' and '-'"
        )
    return scope
