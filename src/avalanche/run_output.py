"""Check a run's output against its workflow's output model, the same way on every host.

A run whose returned value fails the model cannot succeed on a retry: every host
fails it once, as ``output_invalid``, with the model's own messages. A returned
step that was skipped gives the run no output: it succeeds with a null result.
"""

from __future__ import annotations

from pydantic import BaseModel, ValidationError

from .policies import NonRetryableError
from .run_input import describe_validation_errors

OUTPUT_INVALID = "output_invalid"


class RunOutputInvalidError(NonRetryableError):
    """The run's returned value does not satisfy its workflow's output model."""

    code = OUTPUT_INVALID


def validate_run_output[M: BaseModel](output_type: type[M], value: object) -> M:
    """The validated output, or RunOutputInvalidError naming the model's messages."""
    try:
        return output_type.model_validate(value)
    except ValidationError as exc:
        raise RunOutputInvalidError(
            "The run's output does not match its output model "
            f"{output_type.__name__}: {describe_validation_errors(exc)} "
            f"(returned {type(value).__name__})"
        ) from exc
