"""Who holds a data folder's lock: the operator and its run processes, nobody else."""

import os
import subprocess
import sys
import time

import pytest

from runtime.operator import Operator
from runtime.operator.models import RunStatus
from runtime.operator.run_lock import RunLock

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Windows has no such lock")

_FLOWS = """
import multiprocessing, os, subprocess, time
import avalanche as ava

def linger(path):
    os.setsid()
    with open(path, "a") as out:
        out.write(f"{os.getpid()}\\n")
    time.sleep(60)

@ava.step
def slow() -> str:
    time.sleep(60)
    return "slow"

@ava.step
def leave() -> str:
    path = os.environ["LEFT"]
    subprocess.Popen(["/bin/sh", "-c", 'echo $$ >> "$0"; exec sleep 60', path],
                     start_new_session=True, close_fds=False)
    multiprocessing.get_context("fork").Process(target=linger, args=(path,)).start()
    while len(open(path).read().split()) < 2:
        time.sleep(.02)
    time.sleep(60)
    return "left"

@ava.workflow
def flow():
    return slow()

@ava.workflow
def leaving():
    return leave()
"""


@pytest.fixture
def flows(tmp_path):
    path = tmp_path / "flows.py"
    path.write_text(_FLOWS)
    return path


def _open(flows, db):
    return Operator([str(flows)], watch=False, schedule=False, cancel_grace=0.1, state_db=db)


def _own_handles(db) -> int:
    """How many of this process's descriptors are the lock file."""
    lock = os.stat(db.with_name(db.name + "-runs.lock"))
    found = 0
    for name in os.listdir("/dev/fd"):
        try:
            seen = os.fstat(int(name))
        except OSError:
            continue  # the listing's own descriptor
        found += (seen.st_dev, seen.st_ino) == (lock.st_dev, lock.st_ino)
    return found


def _holders(db) -> set[int]:
    """Every process with the lock file open."""
    path = str(db.with_name(db.name + "-runs.lock").resolve())
    if sys.platform != "linux":
        listed = subprocess.run(["lsof", "-t", path], capture_output=True, text=True)
        return {int(pid) for pid in listed.stdout.split()}
    found = set()
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            if any(
                os.readlink(f"/proc/{pid}/fd/{fd}") == path
                for fd in os.listdir(f"/proc/{pid}/fd")
            ):
                found.add(int(pid))
        except OSError:
            continue  # ended meanwhile, or another user's
    return found


def test_a_run_stopped_in_its_first_moments_leaves_the_folder_free_every_time(flows, tmp_path):
    db = tmp_path / "state.db"
    for _ in range(5):
        operator = _open(flows, db)
        try:
            run_id = operator.start_run("flow")
        finally:
            operator.close()
        RunLock.acquire(db, wait=0).close()
    operator = _open(flows, db)
    try:
        assert operator.get_run(run_id).status == RunStatus.FAILED
    finally:
        operator.close()


def test_many_short_runs_leave_one_handle(flows, tmp_path):
    db = tmp_path / "state.db"
    operator = _open(flows, db)
    try:
        for _ in range(12):
            handle_of = operator.start_run("flow")
            process = operator._active_runs[handle_of].process
            process.kill()  # before it has read what it was given
            process.join(10)
            assert not process.is_alive()
        assert _own_handles(db) == 1
    finally:
        operator.close()
    assert _own_handles(db) == 0


def test_only_the_operator_and_its_run_processes_hold_the_lock(flows, tmp_path, monkeypatch):
    db, left = tmp_path / "state.db", tmp_path / "left.txt"
    left.touch()
    monkeypatch.setenv("LEFT", str(left))
    operator = _open(flows, db)
    bystander = None
    pids = []
    try:
        # A child of the operator that is not a run, started with all it can inherit.
        run_id = operator.start_run("leaving")
        coordinator = operator._active_runs[run_id].process.pid
        bystander = subprocess.Popen(["sleep", "60"], close_fds=False)
        # From its first moment, not only once it runs: a killed operator cannot be followed
        # by a new one while this process starts.
        assert coordinator in _holders(db)
        deadline = time.monotonic() + 60
        while len(pids := left.read_text().split()) < 2:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        pids = [int(pid) for pid in pids]
        assert _holders(db) == {os.getpid(), coordinator}
    finally:
        operator.close()
        alive = []
        for pid in pids:
            try:
                os.kill(int(pid), 0)
                alive.append(pid)
            except ProcessLookupError:
                pass
        free = _holders(db)
        for pid in alive:
            os.kill(int(pid), 9)
        if bystander is not None:
            bystander.kill()
            bystander.wait()
    assert len(alive) == 2 and free == set()  # they live on without it
