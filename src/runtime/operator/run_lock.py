"""One owner of a data folder at a time, run processes included.

The database's own lock belongs to the operator alone, so it is free the moment the
operator dies, while a run process may still be working: in another container the next
operator can neither see nor stop it. Every run process therefore holds this second
lock too. It is one ``flock`` on one open file that each run process inherits as it is
spawned, and the system frees it when the last of them is gone, however it ended. So
it cannot go stale, and nothing is checked while runs work.

What a step starts must not keep it. It is closed on exec, and in a child made by
Python's fork (``os.fork``, ``multiprocessing``). A fork made by C code keeps it until
that child execs or ends. Closing never frees the lock for the others; ``LOCK_UN``
would, so nothing here calls it.

The file lists the process group of each run started since it was locked: the next
operator stops those it can see, as it always did, and names the others.

Windows has no such lock: a run's processes end with the operator there.
"""

from __future__ import annotations

import os
import time
from multiprocessing.context import assert_spawning
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from .run_processes import (
    DEFAULT_CANCEL_GRACE_SECONDS,
    RunProcess,
    current_boot,
    stop_run_process,
)
from .state.errors import StateStoreError

LOCK_SUFFIX = "-runs.lock"
"""Next to the database and named after it: only its own operator's runs hold it."""
WAIT_SECONDS = 10.0
_POLL_SECONDS = 0.05
_open_locks: set[int] = set()


class _Holder(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    process: RunProcess


class RunsStillWorkingError(StateStoreError):
    """A run process of an earlier operator still holds the data folder."""

    def __init__(self, path: Path, here: list[_Holder]) -> None:
        self.path = path
        if here:
            what = "; ".join(
                f"run {item.run_id}, process group {item.process.process_group}"
                for item in here
            )
        else:
            what = "none of them is visible here, so probably in another container"
        super().__init__(
            f"Run processes of an earlier operator still use {path.parent}: {what}. "
            "Nothing was changed. Stop them, or their container, then start again."
        )


class RunLock:
    """The lock, held from ``acquire`` until every holder closed it or ended."""

    def __init__(self, descriptor: int) -> None:
        self.descriptor = descriptor
        _open_locks.add(descriptor)

    @classmethod
    def acquire(cls, database: Path, *, wait: float | None = None) -> RunLock | None:
        """Wait for an earlier operator's run processes to end, stopping those seen here.

        Call while holding the database's own lock: then whoever holds this one is a
        run process whose operator is gone, never one of a running operator.
        """
        if os.name == "nt":
            return None
        import fcntl

        path = database.with_name(database.name + LOCK_SUFFIX)
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
        descriptor = os.open(path, flags, 0o600)
        try:
            deadline = time.monotonic() + (WAIT_SECONDS if wait is None else wait)
            stopped = False
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    pass
                if not stopped:
                    stopped = True
                    for holder in _visible(path):
                        stop_run_process(holder.process, grace=DEFAULT_CANCEL_GRACE_SECONDS)
                if time.monotonic() >= deadline:
                    raise RunsStillWorkingError(path, _visible(path))
                time.sleep(_POLL_SECONDS)
            os.ftruncate(descriptor, 0)
            return cls(descriptor)
        except BaseException:
            os.close(descriptor)
            raise

    def __reduce__(self):
        """Hand the lock to a run process, which inherits it as it is spawned.

        Only while spawning: any other time ``DupFd`` makes a copy in this process, which
        would keep the lock until a run process fetched it, so for good if that was
        stopped first.
        """
        from multiprocessing.reduction import DupFd  # not on Windows, which has no lock

        assert_spawning(self)
        return _adopt, (DupFd(self.descriptor),)

    def record(self, run_id: str, process: RunProcess) -> None:
        line = _Holder(run_id=run_id, process=process).model_dump_json() + "\n"
        os.write(self.descriptor, line.encode())

    def close(self) -> None:
        if self.descriptor in _open_locks:
            _open_locks.remove(self.descriptor)
            os.close(self.descriptor)


def _adopt(inherited) -> RunLock:
    """In a run process: keep the operator's lock for as long as this process lives."""
    descriptor = inherited.detach()
    os.set_inheritable(descriptor, False)
    return RunLock(descriptor)


def _visible(path: Path) -> list[_Holder]:
    """The listed runs of this boot and container."""
    found = []
    for line in path.read_text().splitlines():
        try:
            holder = _Holder.model_validate_json(line)
        except ValidationError:
            continue  # cut off by a crash
        if holder.process.booted == current_boot():
            found.append(holder)
    return found


def _close_after_fork() -> None:
    for descriptor in _open_locks:
        try:
            os.close(descriptor)
        except OSError:
            pass
    _open_locks.clear()


if os.name != "nt":
    os.register_at_fork(after_in_child=_close_after_fork)
