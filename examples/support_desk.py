"""Handle an event without leaving the state: comments on an open ticket.

Run with `ava dev support_desk.py`, then `ava run support_desk --input '{"ticket":1}'`
and open it:

    ava machine send support_desk open --key ticket=1 \
      --data '{"ticket":1,"title":"Reset my password"}' --idempotency-key open-1

Each comment runs `triage` in `open_`; the machine stays there, so the entry hook
is not rerun and the 7-day deadline keeps its time:

    ava machine send support_desk comment --key ticket=1 \
      --data '{"text":"still broken"}' --idempotency-key comment-1
"""

from datetime import timedelta

from pydantic import BaseModel

import avalanche as ava


class Ticket(ava.BaseInput):
    ticket: int


class Opened(BaseModel):
    ticket: int
    title: str


class Comment(BaseModel):
    text: str


@ava.step
def acknowledge(opened: Opened) -> str:
    """Replace with a reply to the customer."""
    return f"acknowledged {opened.title}"


@ava.step(emits=("escalate",))
def triage(opened: Opened, comment: Comment) -> ava.Event[str] | str:
    """Receives the state's data, then the comment. Returns the event to escalate."""
    if "urgent" in comment.text:
        return ava.event("escalate", f"{opened.title}: {comment.text}")
    return f"noted on {opened.title}: {comment.text}"


@ava.step
def page_oncall(reason: str) -> str:
    return f"paged: {reason}"


@ava.step
def close_ticket(opened: Opened) -> str:
    return f"{opened.title} closed"


@ava.machine(input=Ticket, key=("ticket",))
def support_desk():
    new = ava.state(initial=True)
    open_ = ava.state(on_entry=acknowledge)
    escalated = ava.state(on_entry=page_oncall, final=True)
    closed = ava.state(on_entry=close_ticket, final=True)
    new.on("open", payload=Opened) >> open_
    # A reaction: runs on each comment while the machine stays in `open_`.
    open_.on("comment", payload=Comment, run=triage)
    open_.on("escalate") >> escalated
    open_.on("close") >> closed
    open_.after(timedelta(days=7)) >> closed


def test_support_desk() -> None:
    m = support_desk.test(Ticket(ticket=1))
    m.send("open", {"ticket": 1, "title": "Reset my password"})
    m.send("comment", {"text": "still broken"})
    assert m.state == "open_"
    assert [run.result for run in m.reactions] == ["noted on Reset my password: still broken"]
    m.send("comment", {"text": "urgent: locked out"})
    assert m.state == "escalated"
    assert m.handle.result() == "paged: Reset my password: urgent: locked out"


if __name__ == "__main__":
    test_support_desk()
