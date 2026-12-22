"""A machine whose state runs an agent step on a backend that cannot be copied."""

from dspy.adapters import JSONAdapter
from dspy.utils import DummyLM
from predict_rlm.backends import DirectPythonBackend

import avalanche as ava


class Case(ava.BaseInput):
    ticket: int


class Verdict(ava.Signature):
    """Say whether the ticket can be closed."""

    ticket: int = ava.InputField()
    verdict: str = ava.OutputField()


def _scripted_agent() -> ava.runtimes.PredictRLM:
    model = DummyLM(
        [{"plan": "Answer.", "code": "SUBMIT(verdict=f'close {ticket}')"}],
        adapter=JSONAdapter(),
    )
    # The backend holds a lock, so nothing may copy the state's work.
    return ava.runtimes.PredictRLM(
        lm=model, sub_lm=model, interpreter=DirectPythonBackend(), max_iterations=1
    )


@ava.step
def read(case: Case) -> int:
    return case.ticket


@ava.agent_step(Verdict, runtime=_scripted_agent())
async def judge(case: Case, *, agent: ava.Agent) -> str:
    return (await agent(ticket=case.ticket)).outputs.verdict


@ava.machine(input=Case, key=("ticket",))
def agent_review():
    pending = ava.state(read, initial=True)
    judged = ava.state(judge, final=True)
    pending.on("approved") >> judged
