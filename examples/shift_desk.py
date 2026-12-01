"""A state with an entry hook and an exit hook.

Run with `ava dev shift_desk.py`, then `ava run shift_desk --input '{"ticket":1}'`.
Assign it, then close it; the agent's seat is released when `working` is left:

    ava machine send shift_desk assigned --key ticket=1 --data '{"name":"Ada"}' \
      --idempotency-key shift-1-assigned
    ava machine send shift_desk done --key ticket=1 --data '{"by":"Ada"}' \
      --idempotency-key shift-1-done
    ava run result RUN_ID --entry 2 --exit --json   # what the exit hook returned
"""

from datetime import timedelta

from pydantic import BaseModel

import avalanche as ava


class Ticket(ava.BaseInput):
    ticket: int


class Agent(BaseModel):
    name: str


class Done(BaseModel):
    by: str


@ava.step
def take_seat(ticket: Ticket, agent: Agent) -> str:
    return f"{agent.name} took a seat for ticket {ticket.ticket}"


@ava.step
def release_seat(ticket: Ticket, agent: Agent) -> str:
    # The exit hook gets the data of the state being left: the agent who had the
    # seat, even when the ticket is handed to someone else.
    return f"{agent.name} released the seat of ticket {ticket.ticket}"


@ava.step
def close(ticket: Ticket, done: Done) -> str:
    return f"ticket {ticket.ticket} closed by {done.by}"


@ava.step
def expire(ticket: Ticket, agent: Agent) -> str:
    return f"ticket {ticket.ticket} expired with {agent.name}"


@ava.machine(input=Ticket, key=("ticket",))
def shift_desk():
    waiting = ava.state(initial=True)
    # Every way out of working (done, reassigned, the deadline) runs release_seat
    # first; reassigned goes back to working, so release_seat runs, then take_seat.
    working = ava.state(on_entry=take_seat, on_exit=release_seat)
    closed = ava.state(on_entry=close, final=True)
    expired = ava.state(on_entry=expire, final=True)
    waiting.on("assigned", payload=Agent) >> working
    working.on("reassigned", payload=Agent) >> working
    working.on("done", payload=Done) >> closed
    working.after(timedelta(hours=8)) >> expired
