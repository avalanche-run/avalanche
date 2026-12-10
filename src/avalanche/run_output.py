"""Check a run's output against its workflow's output model, the same way on every host.

A run whose returned value fails the model cannot succeed on a retry: every host
fails it once, as ``output_invalid``, with the model's own messages. A returned
step that was skipped gives the run no output: it succeeds with a null result.
An output model describes one step's value, so a workflow with ``output=`` must
return one step: several values (``a() & b()``, a tuple, a ``.map``) are refused
when the workflow is defined.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from pydantic import BaseModel, ValidationError

from .policies import NonRetryableError
from .run_input import describe_validation_errors

if TYPE_CHECKING:
    from .dag import Workflow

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


def check_output_return(output_type: type[BaseModel], name: str, returns: object) -> None:
    """Refuse ``output=`` on a workflow that returns several steps' values."""
    from .dag import MapFuture, NodeFuture, ParallelTasks

    target = returns.chain_end if isinstance(returns, NodeFuture) else returns
    if isinstance(target, (ParallelTasks, tuple, MapFuture)):
        raise ValueError(
            f"Workflow '{name}' declares output={output_type.__name__} but returns several "
            "values (a() & b(), a tuple or a .map). Return one step that builds the "
            f"{output_type.__name__} from them, or drop output=."
        )


def returned_output_check(workflow: Workflow, node_id: str) -> Callable[[object], None] | None:
    """The run's output check for ``node_id``'s value, or None when it is not the output.

    A host that runs steps one by one checks the output once, in the step that returns
    it, on the value it already holds; it finds that step from the result binding every
    host resolves.
    """
    from .results import RESULT_BINDING, NodeResultBinding, capture_result_binding

    if workflow.output_type is None:
        return None
    binding = RESULT_BINDING.validate_python(capture_result_binding(workflow.returns))
    if not isinstance(binding, NodeResultBinding) or binding.node_id != node_id:
        return None
    index = binding.index

    def check(value: object) -> None:
        workflow.validate_output(value if index is None else value[index])

    return check
