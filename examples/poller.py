"""Poll while the machine waits in one state: check every 2 minutes, give up after 10.

Run with `ava dev poller.py`, then `ava run poller --input '{"build":1}'`. The entry
hook runs once. Every 2 minutes `check_ci` runs again without leaving the state, so
the 10-minute deadline keeps its time. Read a check with:

    ava run result RUN_ID --entry 1 --reaction 1 --json

Under `ava dev`, skip the waiting with the "fire the next timer now" control:

    curl -X POST -H 'content-type: application/json' -d '{}' \
      http://127.0.0.1:7435/api/v1/runs/RUN_ID/machine/timers:fire-next
"""

from datetime import timedelta

import avalanche as ava


class Build(ava.BaseInput):
    build: int


@ava.step
def start_ci(build: Build) -> str:
    """Replace with the call that starts the build."""
    return f"build {build.build} started"


@ava.step(emits=("ci_passed",))
def check_ci(build: Build) -> ava.Event[str] | str:
    """Replace with a call to the CI service. Return the event once the build is green."""
    return "still running"


@ava.step
def announce(build: Build, result: str) -> str:
    return f"build {build.build}: {result}"


@ava.step
def give_up(build: Build) -> str:
    return f"build {build.build}: no result after 10 minutes"


@ava.machine(input=Build, key=("build",))
def poller():
    waiting_for_ci = ava.state(on_entry=start_ci, initial=True)
    passed = ava.state(on_entry=announce, final=True)
    gave_up = ava.state(on_entry=give_up, final=True)
    # A reaction: runs on a timer while the machine stays in the state.
    waiting_for_ci.every(timedelta(minutes=2), run=check_ci)
    waiting_for_ci.on("ci_passed") >> passed
    waiting_for_ci.after(timedelta(minutes=10)) >> gave_up


def test_poller() -> None:
    m = poller.test(
        Build(build=1),
        stub={check_ci: ["still running", "still running", ava.event("ci_passed", "green")]},
    )
    for _ in range(3):
        m.advance_time(timedelta(minutes=2))
    assert [run.outcome for run in m.reactions] == ["succeeded"] * 3
    assert m.state == "passed"
    assert m.handle.result() == "build 1: green"

    m = poller.test(Build(build=2))
    for _ in range(5):
        m.advance_time(timedelta(minutes=2))
    assert m.state == "gave_up" and len(m.reactions) == 4


if __name__ == "__main__":
    test_poller()
