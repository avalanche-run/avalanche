"""Validate native machine input/event types in an isolated latest-source process.

The operator retains descriptors, never live tenant classes. JSON Schema cannot
validate runtime File/Directory wire values, so reuse the machine's Pydantic types
at this import boundary instead of reverse-compiling schemas or forking validators.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter, ValidationError

from avalanche.machine import Machine
from avalanche.run_input import (
    RunInputInvalidError,
    build_run_input,
    describe_validation_errors,
    input_invalid_message,
)
from avalanche.run_keys import derive_run_key

from .discovery import ConfiguredRoot
from .models import WorkflowDescriptor
from .source import resolve_live_source


class ValidationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    op: Literal["key", "input", "event", "decision"]
    root: str
    relative_file: str
    builder: str
    value: JsonValue
    state: str = ""
    event: str = ""


class MachineDefinitionUnavailableError(ValueError):
    """Source could not be imported/built; no payload validation took place."""


class MachineValidationProcessError(RuntimeError):
    """The validator exited without a definition or payload validation result."""


class ValidationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    value: JsonValue = None
    error: str | None = None
    definition_unavailable: bool = False
    # The run's input or key fields were refused: the caller's input, not the code.
    input_invalid: bool = False


def validate_native(
    descriptor: WorkflowDescriptor,
    configured_root: ConfiguredRoot,
    op: Literal["key", "input", "event", "decision"],
    value: JsonValue,
    *,
    state: str = "",
    event: str = "",
) -> JsonValue:
    root, relative_file = resolve_live_source(configured_root, descriptor.locator)
    request = ValidationRequest(
        op=op,
        root=str(root),
        relative_file=relative_file,
        builder=descriptor.locator.builder_symbol,
        value=value,
        state=state,
        event=event,
    )
    completed = subprocess.run(
        [sys.executable, "-m", "runtime.operator.machine_validation"],
        input=request.model_dump_json(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if completed.returncode != 0:
        raise MachineValidationProcessError(
            f"Machine validation process exited with status {completed.returncode}"
        )
    response = ValidationResponse.model_validate_json(completed.stdout)
    if response.error is not None:
        if response.definition_unavailable:
            raise MachineDefinitionUnavailableError(response.error)
        if response.input_invalid:
            raise RunInputInvalidError(response.error)
        raise ValueError(response.error)
    return response.value


def main() -> None:
    from .run_worker import _import_workflow_module

    request = ValidationRequest.model_validate_json(sys.stdin.read())
    # Keep incidental tenant-import output out of the control frame.
    from contextlib import redirect_stdout

    try:
        with redirect_stdout(sys.stderr):
            root = Path(request.root)
            sys.path.insert(0, str(root))
            try:
                module = _import_workflow_module(root, request.relative_file)
                builder = vars(module)[request.builder]
                workflow = builder()
            except Exception as exc:
                # This isolated tenant-code boundary distinguishes source/build
                # failures from a successfully loaded model refusing a payload.
                raise MachineDefinitionUnavailableError(f"{type(exc).__name__}: {exc}") from exc
            wire = json.dumps(request.value, allow_nan=False)
            if request.op == "key":
                if workflow.input_type is None or not workflow.key_fields:
                    raise ValueError("Workflow does not declare a run key")
                values = TypeAdapter(dict[str, JsonValue]).validate_python(request.value)
                fields = workflow.key_fields
                try:
                    value = list(derive_run_key(workflow.input_type, fields, values))
                except ValueError as exc:
                    raise RunInputInvalidError(
                        f"The run's input is invalid: {exc} ({workflow.input_type.__name__})"
                    ) from exc
            elif request.op == "input":
                if workflow.input_type is None:
                    value = request.value
                elif isinstance(builder, Machine):
                    try:
                        value = workflow.input_type.model_validate_json(
                            wire, strict=True
                        ).model_dump(mode="json")
                    except ValidationError as exc:
                        raise RunInputInvalidError(
                            input_invalid_message(workflow.input_type, exc)
                        ) from exc
                else:
                    # A flow's run builds its input with this same rule.
                    value = build_run_input(workflow.input_type, request.value).model_dump(
                        mode="json"
                    )
            elif request.op == "decision":
                # The answer of a decision state, against the model it declares.
                if not isinstance(builder, Machine):
                    raise ValueError("Target is not a machine")
                if request.state not in builder.decisions:
                    raise ValueError("not_a_decision")
                value = (
                    builder.decisions[request.state]
                    .model_validate_json(wire, strict=True)
                    .model_dump(mode="json")
                )
            else:
                if not isinstance(builder, Machine):
                    raise ValueError("Target is not a machine")
                machine = builder
                if request.state not in machine.spec.states:
                    raise ValueError("state_missing")
                from avalanche.machine_waits import validate_event_payload

                edges = machine.payloads[request.state]
                models = (
                    (edges[request.event],)
                    if request.event in edges
                    else tuple(
                        edges[request.event]
                        for edges in machine.payloads.values()
                        if request.event in edges
                    )
                )
                payload = validate_event_payload(request.value, models)
                value = (
                    payload.model_dump(mode="json") if payload is not None else request.value
                )
        response = ValidationResponse(value=value)
    except MachineDefinitionUnavailableError as exc:
        response = ValidationResponse(error=str(exc), definition_unavailable=True)
    except RunInputInvalidError as exc:
        response = ValidationResponse(error=str(exc), input_invalid=True)
    except ValidationError as exc:
        response = ValidationResponse(
            error=("Invalid answer: " if request.op == "decision" else "Invalid event data: ")
            + describe_validation_errors(exc)
        )
    except (ValueError, KeyError) as exc:
        response = ValidationResponse(error=str(exc))
    sys.stdout.write(response.model_dump_json())


if __name__ == "__main__":
    main()
