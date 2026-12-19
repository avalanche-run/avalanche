"""A decision state: a person approves a plan or sends it back.

Run with `ava dev plan_review.py`, then `ava run plan_review --input '{"ticket":1}'`.
The machine writes a plan, then waits in `approve_plan` for an answer. Send the
plan back once, then approve it:

    ava run decide RUN_ID approve_plan \
      '{"verdict":"request changes","feedback":"add tests"}' \
      --reason "too thin" --idempotency-key review-1
    ava run decide RUN_ID approve_plan '{"verdict":"approve"}' \
      --reason "good" --idempotency-key review-2
    ava result RUN_ID --wait --json
"""

from datetime import timedelta
from typing import Literal

from pydantic import BaseModel

import avalanche as ava


class Ticket(ava.BaseInput):
    ticket: int


class Plan(BaseModel):
    round: int
    notes: list[str] = []


class PlanReview(ava.Event):
    verdict: Literal["approve", "request changes"]
    feedback: str = ""


@ava.step(emits=("planned",))
def write_plan(
    ticket: Ticket, previous: Plan | None = None, review: PlanReview | None = None
) -> ava.Event[Plan]:
    # The first entry has no plan yet. An entry reached by "request changes"
    # receives the plan the reviewer saw, then their answer.
    if previous is None or review is None:
        return ava.event("planned", Plan(round=1))
    return ava.event(
        "planned", Plan(round=previous.round + 1, notes=[*previous.notes, review.feedback])
    )


@ava.step
def build_plan(ticket: Ticket, plan: Plan, review: PlanReview) -> str:
    return (
        f"ticket {ticket.ticket}: built plan {plan.round} with {plan.notes} ({review.verdict})"
    )


@ava.machine(input=Ticket, key=("ticket",))
def plan_review():
    plan = ava.state(on_entry=write_plan, initial=True)
    # Runs no work: shows the plan it carries and waits. The answer's verdict
    # chooses the way out, and three days of silence answer "request changes".
    approve_plan = ava.decision(
        PlanReview,
        prompt="Approve this plan?",
        route="verdict",
        timeout=timedelta(days=3),
        on_timeout=PlanReview(verdict="request changes", feedback="No answer in 3 days."),
    )
    build = ava.state(on_entry=build_plan, final=True)
    dropped = ava.state(final=True)
    plan.on("planned") >> approve_plan
    approve_plan.on("approve") >> build
    approve_plan.on("request changes") >> plan
    approve_plan.on("withdrawn") >> dropped


def test_plan_review() -> None:
    m = plan_review.test(Ticket(ticket=1))
    assert m.state == "approve_plan"
    m.decide(
        "approve_plan", {"verdict": "request changes", "feedback": "add tests"}, reason="thin"
    )
    assert m.state == "approve_plan"  # planned again, asked again
    m.advance_time(timedelta(days=3))  # no answer: the timeout sends it back too
    m.decide("approve_plan", PlanReview(verdict="approve"), reason="good")
    assert m.handle.result(timeout=5) == (
        "ticket 1: built plan 3 with ['add tests', 'No answer in 3 days.'] (approve)"
    )


if __name__ == "__main__":
    test_plan_review()
