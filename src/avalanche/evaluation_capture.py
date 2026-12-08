"""Process-local handoff of an agent step's evaluation, and its one shared judgment."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TypeVar, cast

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from .agent.trace import AgentTrace
from .evaluations import EvalContext, EvaluationResult, Evaluations

InputT = TypeVar("InputT")
OutputT = TypeVar("OutputT")


@dataclass(frozen=True)
class EvaluationSubmission:
    """Live execution objects; the collector must snapshot them before returning."""

    evaluations: Evaluations[BaseModel, BaseModel]
    context: EvalContext[BaseModel, BaseModel] | None
    runtime_defaults: Mapping[str, JsonValue]
    error: str | None = None


@dataclass(frozen=True)
class EvaluationCaptureError:
    """A collector failure retained for operator reporting, never workflow failure."""

    submission: EvaluationSubmission
    error: str


class EvaluationOutcome(BaseModel):
    """One judged agent call: its result or the reason it has none, as validated JSON."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    result: EvaluationResult | None = None
    error: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_outcome(self) -> EvaluationOutcome:
        if (self.result is None) == (self.error is None):
            raise ValueError("Evaluation outcome requires either a result or an error")
        return self


async def evaluate_submission(submission: EvaluationSubmission) -> EvaluationOutcome:
    """Judge one captured agent call, as every host does; failures become the outcome.

    The resolved ``timeout`` bounds the whole evaluation (selectors, classifier
    requests and composites), not only each request. An evaluation that runs past
    it, or fails, is recorded as an error and never fails the agent step.
    """
    if submission.error is not None:
        return EvaluationOutcome(error=submission.error)
    if submission.context is None:
        raise TypeError("an evaluation submission without an error carries its context")
    try:
        runtime = submission.evaluations.runtime(submission.runtime_defaults)
    except Exception as error:
        return EvaluationOutcome(error=_error_message(error))
    try:
        async with asyncio.timeout(runtime.timeout) as deadline:
            result = await submission.evaluations.evaluate(
                submission.context, runtime_defaults=submission.runtime_defaults
            )
    except TimeoutError as error:
        if not deadline.expired():
            return EvaluationOutcome(error=_error_message(error))
        return EvaluationOutcome(
            error=f"Evaluation timed out after {runtime.timeout:g} s; "
            "raise the evaluation's timeout= to give it longer"
        )
    except Exception as error:
        return EvaluationOutcome(error=_error_message(error))
    return EvaluationOutcome(result=result)


EvaluationSubmitCallback = Callable[[EvaluationSubmission], None]
_EVALUATION_COLLECTOR: ContextVar[
    tuple[EvaluationSubmitCallback, list[EvaluationCaptureError]] | None
] = ContextVar("avalanche_evaluation_collector", default=None)


@contextmanager
def capture_evaluations(
    submit_callback: EvaluationSubmitCallback,
) -> Iterator[list[EvaluationCaptureError]]:
    """Install a synchronous snapshot callback and expose any failed handoffs.

    No selectors or model calls run here. The callback receives live values only
    for the duration of its call and must own its snapshot before returning.
    """
    errors: list[EvaluationCaptureError] = []
    token = _EVALUATION_COLLECTOR.set((submit_callback, errors))
    try:
        yield errors
    finally:
        _EVALUATION_COLLECTOR.reset(token)


def _error_message(error: BaseException) -> str:
    try:
        return f"{type(error).__name__}: {error}"
    except BaseException:
        return type(error).__name__


def _diagnostic(message: str) -> None:
    # Custom logging handlers (including warnings-as-errors) must not affect a step.
    try:
        logging.getLogger(__name__).warning(message)
    except BaseException:
        pass


class _StepEvaluationCapture:
    def __init__(
        self,
        evaluations: Evaluations[BaseModel, BaseModel],
        step_name: str,
    ) -> None:
        self.evaluations = evaluations
        self.step_name = step_name
        self.collector = _EVALUATION_COLLECTOR.get()

    def submit(
        self,
        inputs: BaseModel,
        output: BaseModel,
        trace: AgentTrace,
    ) -> None:
        # An agent step calls its agent once (``Agent`` enforces it), so its one
        # successful return is submitted here, with no await before or during handoff.
        if self.collector is None:
            _diagnostic(
                f"Evaluations for agent step {self.step_name!r} were not evaluated: "
                "embedded execution has no operator evaluation collector."
            )
            return

        from .classifier.classifier_step import _WORKFLOW_CLASSIFIER_DEFAULTS

        context: EvalContext[BaseModel, BaseModel] | None = None
        error = None
        runtime_defaults: Mapping[str, JsonValue] = {}
        try:
            runtime_defaults = _WORKFLOW_CLASSIFIER_DEFAULTS.get()
            context = EvalContext(inputs=inputs, output=output, trace=trace)
        except BaseException as exc:
            error = _error_message(exc)
        submission = EvaluationSubmission(
            evaluations=self.evaluations,
            context=context,
            runtime_defaults=runtime_defaults,
            error=error,
        )
        callback, errors = self.collector
        try:
            callback_result = callback(submission)
            if inspect.isawaitable(callback_result):
                if inspect.iscoroutine(callback_result):
                    callback_result.close()
                raise TypeError("evaluation submit callback must be synchronous")
        except BaseException as exc:
            error = _error_message(exc)
            errors.append(EvaluationCaptureError(submission, error))
            _diagnostic(
                f"Evaluation submission for agent step {self.step_name!r} failed: {error}"
            )


_STEP_EVALUATION_CAPTURE: ContextVar[_StepEvaluationCapture | None] = ContextVar(
    "avalanche_step_evaluation_capture", default=None
)


@contextmanager
def capture_step_evaluations(
    evaluations: Evaluations[InputT, OutputT] | None,
    *,
    step_name: str,
) -> Iterator[None]:
    """Isolate this step's capture slot, including steps without evaluations."""
    capture = (
        _StepEvaluationCapture(
            cast("Evaluations[BaseModel, BaseModel]", evaluations), step_name
        )
        if evaluations is not None
        else None
    )
    token = _STEP_EVALUATION_CAPTURE.set(capture)
    try:
        yield
    finally:
        _STEP_EVALUATION_CAPTURE.reset(token)


__all__ = [
    "EvaluationCaptureError",
    "EvaluationOutcome",
    "EvaluationSubmission",
    "EvaluationSubmitCallback",
    "capture_evaluations",
    "evaluate_submission",
]
