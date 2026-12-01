"""A machine that starts idle: its initial state has no entry hook.

Run with `ava dev helpdesk.py`, then `ava run helpdesk --input '{"ticket":1}'`.
The run waits in `idle` until an event arrives:

    ava machine send helpdesk --key ticket=1 requested \
      --data '{"title":"Reset my password"}' --idempotency-key helpdesk-1
"""

from pydantic import BaseModel

import avalanche as ava


class Ticket(ava.BaseInput):
    ticket: int


class Request(BaseModel):
    title: str


@ava.step
def summarize(request: Request) -> str:
    return f"Handled: {request.title}"


@ava.machine(input=Ticket, key=("ticket",))
def helpdesk():
    # No entry hook: entering runs nothing and the machine waits at once.
    idle = ava.state(initial=True)
    # The run result is the entry hook's return.
    handled = ava.state(on_entry=summarize, final=True)
    # A final state with no entry hook finishes the run with a null result.
    withdrawn = ava.state(final=True)
    idle.on("requested", payload=Request) >> handled
    idle.on("withdrawn") >> withdrawn
