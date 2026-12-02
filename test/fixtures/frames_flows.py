"""Real local fixture: data frames between machine state entries and agent steps.

A machine state entry owns the frames its hooks write (entry hook, reactions and
exit hook), stored under ``entries/{n}/``; the next entry receives the reference
as its state data and reads it in the shape its parameter asks for. An agent step
returns and receives frames like any workflow step: the run owns them.
"""

import os
from pathlib import Path
from typing import ClassVar

import polars as pl
from pydantic import BaseModel

import avalanche as ava
from avalanche.agent.contract import AgentRunOutcome, JsonOutputs
from avalanche.agent.native.predict_rlm import (
    PredictRLMTokenUsage,
    PredictRLMTraceHeader,
    PredictRLMUsage,
)
from avalanche.agent.trace import AgentTrace, AgentTraceHeader

ROWS = 10_000


class Order(ava.BaseInput):
    order: int
    journal: str


def _note(journal: str, line: str) -> None:
    with Path(journal).open("a") as output:
        output.write(line + "\n")


@ava.step(emits=("loaded",))
def load(order: Order) -> ava.Event[pl.DataFrame]:
    rows = pl.DataFrame({"id": range(ROWS)}).with_columns(x=pl.col("id") % 7)
    return ava.event("loaded", rows)


@ava.step(emits=("scored",))
def score(rows: pl.DataFrame) -> ava.Event[pl.DataFrame]:
    return ava.event("scored", rows.with_columns(score=pl.col("x") * 2))


@ava.step
def snapshot(rows: pl.DataFrame) -> pl.DataFrame:
    """The exit hook of the scoring state: its frame belongs to the scoring entry."""
    return rows.head(10)


@ava.step
def total(rows: ava.Chunks[pl.DataFrame]) -> int:
    return sum(int(chunk["score"].sum()) for chunk in rows)


@ava.step
def peek(rows: pl.LazyFrame) -> pl.DataFrame:
    """A reaction while reviewing: its frame belongs to the reviewing entry."""
    return rows.filter(pl.col("score") == 12).collect()


@ava.step
def report(rows: pl.DataFrame) -> int:
    return rows.height


@ava.machine(input=Order, key=("order",))
def frames_order():
    loading = ava.state(load, initial=True)
    scoring = ava.state(score, on_exit=snapshot)
    review = ava.state(total)
    closed = ava.state(report, final=True)
    loading.on("loaded") >> scoring
    scoring.on("scored") >> review
    review.on("peek", run=peek)
    review.on("done") >> closed


class Label(ava.Signature):
    """Name the rows."""

    text: str = ava.InputField()
    label: str = ava.OutputField()


NO_TOKENS = PredictRLMTokenUsage(input_tokens=0, output_tokens=0, cost=0.0, cache_hits=0)


class ScriptedRuntime(BaseModel):
    """Answers every call with one fixed label and journals the call."""

    kind: ClassVar[str] = "scripted"
    journal: str

    def merged_over(self, base):
        return self.model_copy()

    def declaration(self, *, workflow_default):
        return ava.runtimes.PredictRLM().declaration(workflow_default=None)

    async def invoke(self, request, events):
        _note(self.journal, "agent:" + request.inputs.text)
        outputs = JsonOutputs(text='{"label": "sevens"}')
        header = AgentTraceHeader(
            status="succeeded",
            stop_reason="submit",
            model=None,
            duration_ms=1,
            usage=None,
            turn_count=0,
            tool_call_count=0,
            external_run_id=None,
            session_id=None,
            native=PredictRLMTraceHeader(
                sub_model=None,
                max_iterations=1,
                usage=PredictRLMUsage(main=NO_TOKENS, sub=NO_TOKENS),
                telemetry_ref=None,
            ),
        )
        events.finished(header, outputs=outputs, complete=True)
        return AgentRunOutcome(outputs=outputs, trace=AgentTrace(header=header, turns=()))


@ava.step
def seed() -> pl.DataFrame:
    return pl.DataFrame({"id": range(ROWS)}).with_columns(x=pl.col("id") % 7)


# The test names the journal before the operator starts the run's process.
@ava.agent_step(
    Label,
    runtime=ScriptedRuntime(journal=os.environ.get("FRAMES_AGENT_JOURNAL", os.devnull)),
    retries=0,
)
async def label(rows: pl.DataFrame, *, agent: ava.Agent) -> pl.DataFrame:
    answer = await agent(text=f"{rows.height} rows")
    return rows.with_columns(label=pl.lit(answer.outputs.label))


@ava.step
def count(rows: ava.Chunks[pl.DataFrame]) -> int:
    return sum(chunk.filter(pl.col("label") == "sevens").height for chunk in rows)


@ava.workflow
def frames_agent():
    return count(label(seed()))
