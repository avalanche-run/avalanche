"""Spawn-safe per-run coordinator target and serializable event protocol."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import inspect
import json
import logging
import multiprocessing
import os
import sys
import threading
import time
import traceback
from contextvars import ContextVar, Token
from functools import wraps
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any, Callable, Protocol
from uuid import uuid4

from pydantic import ValidationError
from pydantic_core import PydanticSerializationError, to_jsonable_python

from avalanche._agent_evidence import (
    AgentEvidenceObserverEvent,
    capture_agent_evidence,
    capture_agent_log_node,
    current_agent_log_node_id,
)
from avalanche._dataflow import DataflowWorkflow
from avalanche._frames import FrameOwner, frame_fallback, frame_scope
from avalanche._tables import LocalTableCatalog, TableScope, table_scope
from avalanche.classifier import capture_classifier_evidence
from avalanche.classifier.models import ClassifierInvocation
from avalanche.dag import MapFuture, Workflow
from avalanche.evaluation_capture import capture_evaluations
from avalanche.integrations.accounts import install_account_source
from avalanche.integrations.providers import (
    CatalogBindings,
    install_catalog_bindings,
    install_catalog_project,
)
from avalanche.machine import Machine
from avalanche.mapping import NodesExpanded
from avalanche.policies import Event, failure_code
from avalanche.references import local_run_directory
from avalanche.reruns import (
    NotReusableStepOutput,
    PlannedRerun,
    RerunRefusal,
    RerunRefusedError,
    SavedStepOutput,
    plan_rerun,
)
from avalanche.run_handle import RunHandle
from avalanche.run_input import RunInputInvalidError, build_run_input
from avalanche.run_names import name_run
from avalanche.run_output import RunOutputInvalidError
from avalanche.runtime import BaseInput

from ..executor import LocalExecutor
from .evaluation_worker import EvaluationRequest, snapshot_evaluation
from .frame_lake import RecordedFrameStore
from .hooks import RunHooks
from .integration_accounts import OperatorAccounts
from .machine_state_entry import qualify_state_entry
from .models import node_display_name
from .project_source import import_source_file, load_project_source
from .registry import (
    agent_field_schemas_for_workflow,
    agent_instruction_lines_for_workflow,
    agent_models_for_workflow,
    agent_runtime_kinds_for_workflow,
    classifier_metadata_for_workflow,
    evaluation_metadata_for_workflow,
)
from .result_store import (
    ResultPublicationCancelledError,
    detach_transferred_bundle_descriptor,
    publish_workflow_result,
)
from .results import encode_workflow_result
from .run_lock import RunLock
from .run_processes import end_with_parent
from .state.machines import InstanceRecord
from .state.step_outputs import ReusedOutputRecord
from .step_io import preview_step_inputs, preview_value, step_signatures
from .step_outputs import LocalSavedOutputProvider, RerunAssignment, StepOutputWriter
from .wait_control import FinalWaitSnapshot, serve_wait_controls
from .workflow_metadata import (
    MAX_PREPARED_INPUT_LENGTH,
    PreparedRunInput,
    input_declaration_for_workflow,
    map_specs_for_workflow,
    node_docstring_lines_for_workflow,
    step_interface_for_workflow,
)

_MAX_PROBLEM_DETAIL = 512

_log_attempt: ContextVar[str] = ContextVar("operator_log_attempt", default="")
_log_node: ContextVar[str] = ContextVar("operator_log_node", default="")


def run_worker(
    import_root: str,
    workflow_relative_module_file: str,
    builder_symbol: str,
    run_id: str,
    assignment_event: Any,
    input_value: dict[str, Any] | None,
    context_value: dict[str, Any] | None,
    event_queue: Any,
    cancel_event: Any,
    start_event: Any,
    transferred_result_bundle_descriptor: Any,
    result_bundle_identity: tuple[int, int],
    step_output_folder: str,
    control_connection: Connection | None = None,
    cancel_reader: Connection | None = None,
    machine_state_entry: InstanceRecord | None = None,
    machine_reader: Connection | None = None,
    resume_results: dict[str, str] | None = None,
    accounts_connection: Connection | None = None,
    rerun_assignment_json: str | None = None,
    catalog_bindings: CatalogBindings | None = None,
    catalog_project: str | None = None,
    *,
    frame_lake: str,
    table_holder: str,
    table_owners: dict[str, str],
    principal_name: str,
    run_lock: Any = None,
) -> None:
    """Detach exactly one inode-bound bundle capability and close it on exit.

    Frames the run's steps return are owned by the run, or by the state entry for
    a machine state entry's runs, and written to the operator's ``frame_lake``
    folder. A run id that cannot name a folder
    (letters, digits, ``_`` and ``-`` only) gets no frame scope, so returning a
    frame there fails with ``FrameScopeError``; every other value still works.

    Named tables live in the catalog under the same folder; ``table_holder`` (the
    root of the run's rerun chain, or the machine instance) holds the versions
    the run reads, so its reruns read them too. ``table_owners`` names the data
    flow of each data-flow table, which only that data flow's refresh writes.
    """
    if run_lock is not None:
        # Held until this process ends, so that no later operator overlaps with it.
        RunLock.adopt(run_lock.detach())
    bundle_descriptor: int | None = None
    store: RecordedFrameStore | None = None
    try:
        bundle_descriptor = detach_transferred_bundle_descriptor(
            transferred_result_bundle_descriptor,
            result_bundle_identity,
        )
        try:
            # A machine state entry owns the frames all its runs write (entry hook,
            # reactions, exit hook): they live under entries/{n}/ until the entry
            # that reads them ends.
            owner: FrameOwner | None = FrameOwner(
                run=run_id,
                entry=None if machine_state_entry is None else machine_state_entry.entry,
            )
        except ValidationError:
            owner = None
        if owner is None:
            scope = contextlib.nullcontext()
        else:
            store = RecordedFrameStore(Path(frame_lake))
            scope = frame_scope(owner, store)
        tables = TableScope(
            catalog=LocalTableCatalog(Path(frame_lake), run_id=run_id),
            holder=table_holder,
            run_id=run_id,
            entry=None if machine_state_entry is None else machine_state_entry.entry,
            owners=table_owners,
        )
        with scope, table_scope(tables):
            _run_worker(
                import_root,
                workflow_relative_module_file,
                builder_symbol,
                run_id,
                assignment_event,
                input_value,
                context_value,
                event_queue,
                cancel_event,
                start_event,
                bundle_descriptor,
                result_bundle_identity,
                step_output_folder,
                control_connection,
                cancel_reader,
                machine_state_entry,
                machine_reader,
                resume_results,
                accounts_connection,
                rerun_assignment_json,
                catalog_bindings,
                catalog_project,
                principal_name=principal_name,
            )
    finally:
        if store is not None:
            store.close()
        if bundle_descriptor is not None:
            os.close(bundle_descriptor)


def _run_worker(
    import_root: str,
    workflow_relative_module_file: str,
    builder_symbol: str,
    run_id: str,
    assignment_event: Any,
    input_value: dict[str, Any] | None,
    context_value: dict[str, Any] | None,
    event_queue: Any,
    cancel_event: Any,
    start_event: Any,
    result_bundle_descriptor: int,
    result_bundle_identity: tuple[int, int],
    step_output_folder: str,
    control_connection: Connection | None = None,
    cancel_reader: Connection | None = None,
    machine_state_entry: InstanceRecord | None = None,
    machine_reader: Connection | None = None,
    resume_results: dict[str, str] | None = None,
    accounts_connection: Connection | None = None,
    rerun_assignment_json: str | None = None,
    catalog_bindings: CatalogBindings | None = None,
    catalog_project: str | None = None,
    *,
    principal_name: str,
) -> None:
    """Import/build exactly once, prepare, wait for the parent, and execute."""
    event_queue = _SealableEventQueue(event_queue)
    if os.name != "nt":
        try:
            os.setsid()
        except OSError:
            pass
        end_with_parent()
    root = Path(import_root)
    _log_attempt.set(uuid4().hex)
    stdout = _QueueStream(event_queue, "operator", logging.INFO)
    stderr = _QueueStream(event_queue, "operator", logging.ERROR)
    sys.stdout = stdout
    sys.stderr = stderr
    _install_log_capture(event_queue)

    executor: LocalExecutor | None = None
    terminal_event: dict[str, Any] | None = None
    run_handle: RunHandle | None = None
    planned_rerun: PlannedRerun | None = None
    rerun_provider: LocalSavedOutputProvider | None = None
    try:
        if not assignment_event.wait(timeout=30.0):
            raise TimeoutError("Coordinator process ownership was not confirmed")
        os.chdir(root)
        sys.path.insert(0, str(root))
        importlib.invalidate_caches()
        module = _import_workflow_module(root, workflow_relative_module_file)
        builder = getattr(module, builder_symbol, None)
        if (
            not callable(builder)
            or not getattr(builder, "__avalanche_workflow__", False)
            or getattr(builder, "__module__", None) != module.__name__
        ):
            raise LookupError(f"Workflow builder is unavailable: {builder_symbol}")
        workflow = builder()
        if machine_state_entry is not None:
            if not isinstance(builder, Machine):
                raise TypeError("Machine builder was replaced by an ordinary workflow")
            if machine_state_entry.state not in builder.spec.states:
                raise ValueError("state_missing")
            hook = machine_state_entry.hook
            workflow = qualify_state_entry(
                builder.works[
                    builder.spec.states[machine_state_entry.state].work
                    if hook is None
                    else hook.work
                ],
                machine_state_entry.entry,
                None if hook is None else "x" if hook.hook == "exit" else f"r{hook.number}",
            )
        if not isinstance(workflow, Workflow):
            raise TypeError("Marked builder did not return a Workflow")
        if isinstance(workflow, DataflowWorkflow):
            # A refresh fills its mapped steps before the topology is published.
            workflow.prepare(input_value)
        validated_input: BaseInput | None = None
        prepared_input: PreparedRunInput | None = None
        if workflow.input_type is not None:
            # Validate once here so the run executes exactly the values it reports.
            validated_input = build_run_input(workflow.input_type, input_value)
            prepared_input = _display_copy(validated_input)
        if rerun_assignment_json is not None:
            # Checked against the code this process just imported, which is the code
            # that runs, and before the operator records anything.
            rerun_assignment = RerunAssignment.model_validate_json(rerun_assignment_json)
            rerun_provider = rerun_assignment.provider()
            planned_rerun = PlannedRerun(
                plan_rerun(
                    workflow, rerun_assignment.rerun, rerun_assignment.index, rerun_provider
                ),
                rerun_provider,
            )
            _put_preparation_event(event_queue, {"type": "rerun_accepted"})
        _put_preparation_event(
            event_queue,
            {
                "type": "prepared",
                **_workflow_metadata(workflow),
                "input": None if prepared_input is None else prepared_input.model_dump(),
                "run_name": None
                if workflow.run_name is None
                else name_run(workflow.run_name, validated_input),
            },
        )
    except RerunRefusedError as exc:
        _put_preparation_event(
            event_queue,
            {
                "type": "rerun_refused",
                "refusal": _bounded_refusal(exc.refusal).model_dump_json(),
            },
        )
        return
    except RunInputInvalidError as exc:
        # The run's own input, not the workflow code: the model's message is the cause.
        _put_preparation_event(
            event_queue,
            {
                "type": "prepare_failed",
                "code": exc.code,
                "error": _bounded_event_text(str(exc), 65_536),
                "traceback": "",
            },
        )
        return
    except BaseException as exc:
        _put_preparation_event(
            event_queue,
            {
                "type": "prepare_failed",
                "code": "",
                "error": _bounded_event_text(f"{type(exc).__name__}: {exc}", 65_536),
                "traceback": _bounded_event_text(traceback.format_exc(), 262_144),
            },
        )
        return

    parent = multiprocessing.parent_process()
    while not start_event.wait(0.05):
        if cancel_event.is_set():
            _put_run_event(event_queue, {"type": "terminal", "status": "cancelled"})
            return
        # A rerun has no stored process group until its checks pass, so an operator
        # killed before that cannot stop this process after a restart.
        if parent is not None and not parent.is_alive():
            return

    try:
        executor = LocalExecutor()
        if catalog_bindings is not None:
            install_catalog_bindings(catalog_bindings)
        install_catalog_project(None if catalog_project is None else Path(catalog_project))
        if accounts_connection is not None:
            # Steps that declare integrations ask the operator for their accounts
            # when they start; the run started below inherits this source.
            install_account_source(OperatorAccounts(accounts_connection))

        # The operator graph displays a decision map as one declared node.
        # Keep worker/journal identities per item, but scope operator previews
        # and lifecycle observations to that group. Never relax the operator
        # protocol's rejection of genuinely unpublished node identities.
        item_groups = {
            f"{node_id}[{index}]": node_id
            for node_id, spec in workflow.node_waits.items()
            if spec.map_max_items is not None
            for index in range(spec.map_max_items)
        }
        show_groups = {
            f"{node_id}.show[{index}]": node_id
            for node_id, spec in workflow.node_waits.items()
            if spec.map_max_items is not None
            for index in range(spec.map_max_items)
        }

        show_groups.update(
            {
                f"{node_id}.show": node_id
                for node_id, spec in workflow.node_waits.items()
                if spec.map_max_items is not None
            }
        )

        # A decision map's show steps and items only feed its one declared node,
        # which is what a rerun reuses.
        step_outputs = StepOutputWriter(Path(step_output_folder), workflow.node_slugs)
        # A machine run repeats its steps across state entries and cannot be rerun, so it
        # saves no step outputs.
        saves_outputs = machine_state_entry is None
        # A resumed run restores its finished steps' results; their outputs were
        # saved and recorded before the restart.
        restored = frozenset(resume_results or ())
        map_groups = {
            node_id for node_id, node in workflow.nodes.items() if isinstance(node, MapFuture)
        }

        def wrap_fn(node_id: str, fn: Callable[..., Any]) -> Callable[..., Any]:
            owner = show_groups.get(node_id, node_id)
            saves = saves_outputs and node_id not in show_groups
            saved_outputs = step_outputs if saves else None
            return _with_local_node_observers(
                owner, node_id, fn, stdout, stderr, event_queue, saved_outputs
            )

        def nodes_expanded(expansion: NodesExpanded) -> None:
            if expansion.parent in map_groups:
                step_outputs.note_map_size(expansion.parent, expansion.n_expected)
            if expansion.parent not in show_groups:
                _put_run_event(
                    event_queue,
                    {"type": "nodes_expanded", "expansion": expansion.model_dump_json()},
                )

        def node_succeeded(node_id: str) -> None:
            if node_id in show_groups or node_id in item_groups:
                return
            _put_run_event(
                event_queue,
                {
                    "type": "node_succeeded",
                    "node_id": node_id,
                    "timestamp": time.time(),
                    **(
                        {"saved_output": step_outputs.finish(node_id).model_dump_json()}
                        if saves_outputs and node_id not in restored
                        else {}
                    ),
                },
            )

        def node_failed(node_id: str, exc: Exception) -> None:
            step_outputs.discard(node_id)
            if node_id not in item_groups:
                _put_run_event(
                    event_queue,
                    {
                        "type": "node_failed",
                        "error_type": type(exc).__name__,
                        "node_id": show_groups.get(node_id, node_id),
                        "timestamp": time.time(),
                        "error": _bounded_event_text(f"{type(exc).__name__}: {exc}", 65_536),
                        **({"error_code": code} if (code := failure_code(exc)) else {}),
                    },
                )

        def node_retrying(
            node_id: str, attempt: int, max_attempts: int, exc: Exception
        ) -> None:
            # The failed attempt's error is shown on the step and logged; the next
            # attempt starts with its own node_started.
            owner = show_groups.get(node_id, item_groups.get(node_id, node_id))
            error = f"{type(exc).__name__}: {exc}"
            now = time.time()
            if node_id not in item_groups and node_id not in show_groups:
                _put_run_event(
                    event_queue,
                    {
                        "type": "node_retrying",
                        "node_id": node_id,
                        "timestamp": time.time(),
                        "attempt": attempt + 1,
                        "max_attempts": max_attempts,
                        "error": _bounded_event_text(error, 4096),
                    },
                )
            _put_run_event(
                event_queue,
                {
                    "type": "log",
                    "timestamp": now,
                    "level": logging.WARNING,
                    "node_id": owner,
                    "message": _bounded_event_text(
                        f"attempt {attempt}/{max_attempts} failed: {error}; retrying", 65_536
                    ),
                },
            )

        def node_skipped(node_id: str, reason: str) -> None:
            step_outputs.discard(node_id)
            if node_id not in item_groups:
                _put_run_event(
                    event_queue,
                    {
                        "type": "node_skipped",
                        "node_id": show_groups.get(node_id, node_id),
                        "timestamp": time.time(),
                        "reason": reason,
                    },
                )

        def completed_value(node_id: str, value: object) -> object:
            # Waits and decisions complete here without a task; map groups never do.
            if (
                saves_outputs
                and node_id not in restored
                and node_id not in show_groups
                and node_id not in item_groups
            ):
                step_outputs.save_if_unsaved(node_id, value)
            return record_result(node_id, value)

        def node_reused(node_id: str, source_run_id: str) -> None:
            slug = workflow.node_slugs[node_id]
            entry = rerun_assignment.index.outputs[slug]
            record = ReusedOutputRecord(
                node_id=node_id,
                step_slug=slug,
                source_run_id=source_run_id,
                reason=entry.reason if isinstance(entry, NotReusableStepOutput) else None,
            )
            _put_run_event(
                event_queue,
                {"type": "node_reused", "reused_output": record.model_dump_json()},
            )

        if planned_rerun is not None:
            assert rerun_provider is not None
            # Steps edit the run's directory in place; a rerun starts from the
            # directory as its reused steps left it.
            rerun_provider.seed_run_directory(
                (
                    SavedStepOutput(slug=step.slug, run_id=step.source_run_id)
                    for step in planned_rerun.plan.reused
                ),
                local_run_directory(run_id).path,
            )
        _put_run_event(event_queue, {"type": "running", "timestamp": time.time()})
        from .machine_steps import MachineStepPending

        machine_pending = MachineStepPending()

        def machine_step(request):
            future = machine_pending.register(request)
            _put_run_event(
                event_queue, {"type": "machine_step", "request_json": request.model_dump_json()}
            )
            return future

        def record_result(node_id, value):
            _put_run_event(
                event_queue,
                {
                    "type": "step_result",
                    "node_id": node_id,
                    "value_json": encode_workflow_result(value).value_json,
                },
            )
            return value

        hooks = RunHooks(
            on_wait_armed=lambda node_id, kind: _put_run_event(
                event_queue, {"type": "wait_armed", "node_id": node_id, "kind": kind}
            ),
            on_wait_resolved=lambda node_id: _put_run_event(
                event_queue, {"type": "wait_resolved", "node_id": node_id}
            ),
            resume_results=resume_results,
            machine_step=machine_step,
            machine_payload=machine_state_entry.payload
            if machine_state_entry is not None
            else None,
            # A reaction to an event gets the event's data; the entry hook of a state
            # entered from a decision state gets the answer.
            machine_event_payload=None
            if machine_state_entry is None
            else machine_state_entry.received
            if machine_state_entry.hook is None
            else machine_state_entry.hook.event_payload,
            on_nodes_expanded=nodes_expanded,
            on_node_start=lambda node_id: (
                None
                if node_id in show_groups or node_id in item_groups
                else _put_run_event(
                    event_queue,
                    {"type": "node_started", "node_id": node_id, "timestamp": time.time()},
                )
            ),
            on_node_success=node_succeeded,
            on_node_failure=node_failed,
            on_node_retry=node_retrying,
            on_node_skipped=node_skipped,
            on_node_reused=None if planned_rerun is None else node_reused,
            cancel_requested=cancel_event.is_set,
            wrap_fn=wrap_fn,
            unwrap_result=completed_value,
        )
        run_handle = workflow.run(
            executor=executor,
            hooks=hooks,
            input=input_value if validated_input is None else validated_input,
            context=context_value,
            run_id=run_id,
            planned_rerun=planned_rerun,
        )
        if control_connection is not None:
            serve_wait_controls(
                run_handle,
                control_connection,
                cancel_reader,
                machine_reader,
                machine_pending,
                principal_name=principal_name,
            )
        result = run_handle.result()
        status = "cancelled" if cancel_event.is_set() else "success"
        terminal_event = {"type": "terminal", "status": status}
        if status == "success":
            # A final state's entry hook gives the run its result: of a returned
            # event, the data inside it. The event's name stays in the machine outcome.
            final_event = (
                machine_state_entry is not None
                and machine_state_entry.spec.states[machine_state_entry.state].final
                and isinstance(result, Event)
                and result.name is not None
            )
            encoded_result = encode_workflow_result(result.output if final_event else result)
            manifest_sha256 = publish_workflow_result(
                encoded_result,
                result_bundle_descriptor,
                result_bundle_identity,
                cancel_event,
            )
            if cancel_event.is_set():
                terminal_event = {"type": "terminal", "status": "cancelled"}
            else:
                terminal_event["result_manifest_sha256"] = manifest_sha256
                if machine_state_entry is not None:
                    terminal_event["machine_outcome_json"] = json.dumps(
                        {
                            "event": result.name if isinstance(result, Event) else None,
                            # A frame becomes the next entry's data by reference,
                            # owned by this entry.
                            "output": to_jsonable_python(
                                result.output if isinstance(result, Event) else result,
                                fallback=frame_fallback,
                            ),
                        },
                        allow_nan=False,
                    )
    except ResultPublicationCancelledError:
        terminal_event = {"type": "terminal", "status": "cancelled"}
    except BaseException as exc:
        if cancel_event.is_set():
            terminal_event = {"type": "terminal", "status": "cancelled"}
        else:
            _put_run_event(
                event_queue,
                {
                    "type": "log",
                    "timestamp": time.time(),
                    "level": logging.ERROR,
                    "node_id": "operator",
                    "message": _bounded_event_text(
                        f"Run failed: {exc}\n{traceback.format_exc()}",
                        65_536,
                    ),
                },
            )
            terminal_event = {
                "type": "terminal",
                "status": "failed",
                "error": _bounded_event_text(f"{type(exc).__name__}: {exc}", 65_536),
                # A run-level failure that names itself (output_invalid), not a step's.
                **({"error_code": exc.code} if isinstance(exc, RunOutputInvalidError) else {}),
            }
    finally:
        if executor is not None:
            executor.shutdown()
        # The terminal success event is a protocol boundary: the operator
        # quiesces the coordinator and rejects every event observed after it.
        # Flush partial captured output first so interpreter shutdown cannot
        # turn pre-terminal output into a late protocol event.
        stdout.flush()
        stderr.flush()
        if terminal_event is not None:
            if run_handle is not None:
                try:
                    run_handle.waits.close()
                    _put_run_event(
                        event_queue,
                        {
                            "type": "wait_snapshot",
                            "snapshot": FinalWaitSnapshot.capture(run_handle).model_dump_json(),
                        },
                    )
                except Exception as exc:
                    # Export is a required protocol boundary, not best-effort
                    # display data. Report its failure and the original outcome
                    # explicitly instead of exiting without a terminal event.
                    error = _bounded_event_text(
                        f"Wait snapshot export failed after {terminal_event['status']}: "
                        f"{type(exc).__name__}: {exc}; "
                        f"original error: {terminal_event.get('error', '')}",
                        65_536,
                    )
                    _put_run_event(
                        event_queue,
                        {
                            "type": "log",
                            "timestamp": time.time(),
                            "level": logging.ERROR,
                            "node_id": "operator",
                            "message": error,
                        },
                    )
                    terminal_event = {"type": "terminal", "status": "failed", "error": error}
            _put_terminal_run_event(event_queue, terminal_event)


def _import_workflow_module(root: Path, relative_file: str):
    path = root / relative_file
    if not path.is_file() or path.suffix != ".py":
        raise FileNotFoundError(f"Workflow module is unavailable: {relative_file}")
    load_project_source()
    parts = [path.stem]
    parent = path.parent
    while parent != root and (parent / "__init__.py").is_file():
        parts.append(parent.name)
        parent = parent.parent
    if parent == root and len(parts) > 1:
        module_name = ".".join(reversed(parts))
        return importlib.import_module(module_name)

    # A standalone module may be nested under a configured directory without
    # being a package. Load that exact file while allowing its directory to
    # provide sibling imports.
    module_name = f"_avalanche_run_{path.stem}_{abs(hash(relative_file))}"
    sys.path.insert(0, str(path.parent))
    return import_source_file(module_name, path)


def _display_copy(validated_input: BaseInput) -> PreparedRunInput | None:
    """Report the run's input values; values that cannot be shown never block the run."""
    try:
        # Field names, not aliases, key both the values and the declared schema.
        values_json = validated_input.model_dump_json(by_alias=False)
    except PydanticSerializationError:
        return None
    if len(values_json) > MAX_PREPARED_INPUT_LENGTH:
        return None
    return PreparedRunInput(
        values_json=values_json,
        supplied_fields=tuple(sorted(validated_input.model_fields_set)),
    )


def _workflow_metadata(workflow: Workflow) -> dict[str, Any]:
    node_ids = workflow._topological_sort()
    return {
        "display_name": workflow.name,
        "node_ids": node_ids,
        "graph": {key: list(value) for key, value in workflow.graph.items()},
        "node_types": {
            node_id: workflow.nodes[node_id].node.node_type.value for node_id in node_ids
        },
        "display_names": {nid: node_display_name(workflow, nid) for nid in node_ids},
        "agent_field_schemas_json": agent_field_schemas_for_workflow(workflow, node_ids),
        "agent_instruction_lines": agent_instruction_lines_for_workflow(workflow, node_ids),
        "agent_runtime_kinds": agent_runtime_kinds_for_workflow(workflow, node_ids),
        "agent_models": agent_models_for_workflow(workflow, node_ids),
        "classifier_metadata_json": classifier_metadata_for_workflow(workflow, node_ids),
        "evaluation_metadata_json": evaluation_metadata_for_workflow(workflow, node_ids),
        "step_interface_json": step_interface_for_workflow(workflow, node_ids),
        "map_specs": {
            key: spec.model_dump(mode="json")
            for key, spec in map_specs_for_workflow(workflow, node_ids).items()
        },
        "input_declaration_json": input_declaration_for_workflow(workflow, node_ids),
        "standard_step_docstring_lines": node_docstring_lines_for_workflow(workflow, node_ids),
    }


class _SealableEventQueue:
    """Serialize the terminal event and reject asynchronous writes after it."""

    def __init__(self, event_queue: Any) -> None:
        self._event_queue = event_queue
        self._lock = threading.Lock()
        self._sealed = False
        self._log_records = 0
        self._log_bytes = 0
        self._log_truncated = False

    def put(self, event: dict[str, Any]) -> None:
        with self._lock:
            if self._sealed:
                return
            if event["type"] == "log":
                size = len(event["message"].encode())
                if self._log_records >= 10_000 or self._log_bytes + size > 4 * 1024 * 1024:
                    if not self._log_truncated:
                        self._event_queue.put(
                            {
                                **event,
                                "message": "[activity truncated: worker log budget exhausted]",
                            }
                        )
                        self._log_truncated = True
                    return
                self._log_records += 1
                self._log_bytes += size
            self._event_queue.put(event)

    def put_terminal(self, event: dict[str, Any]) -> None:
        with self._lock:
            if self._sealed:
                raise RuntimeError("coordinator event queue is already terminal")
            self._event_queue.put(event)
            self._sealed = True


def _install_log_capture(event_queue: Any) -> None:
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(_QueueLogHandler(event_queue))
    root.setLevel(logging.INFO)


class _QueueLogHandler(logging.Handler):
    def __init__(self, event_queue: Any, node_id: str | None = None) -> None:
        super().__init__(logging.INFO)
        self._queue = event_queue
        self._node_id = node_id

    def emit(self, record: logging.LogRecord) -> None:
        name = record.name
        node_id = (
            current_agent_log_node_id()
            or _log_node.get()
            or self._node_id
            or (name.split(".")[-1] if name.startswith("avalanche.node.") else name)
        )
        _put_run_event(
            self._queue,
            {
                "type": "log",
                "timestamp": record.created,
                "level": record.levelno,
                "node_id": _bounded_event_text(node_id, 4096),
                "message": _bounded_log_text(record.getMessage()),
                "channel": "log",
                "attempt": _log_attempt.get(),
            },
        )


class _QueueStream:
    def __init__(self, event_queue: Any, node_id: str, level: int) -> None:
        self._queue = event_queue
        self._default_node_id = node_id
        self._level = level
        self._node: ContextVar[str] = ContextVar("operator_stream_node", default=node_id)
        self._buffer: ContextVar[str] = ContextVar("operator_stream_buffer", default="")

    def bind_node(self, node_id: str) -> Token[str]:
        """Bind writes to the current task/thread, including concurrent async nodes."""
        return self._node.set(node_id)

    def reset_node(self, binding: Token[str]) -> None:
        self._node.reset(binding)

    def write(self, value: str) -> int:
        buffer = self._buffer.get() + value
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            if line.strip():
                self._emit(line.rstrip())
        if len(buffer.encode()) > 8192:
            self._emit(buffer)
            buffer = ""
        self._buffer.set(buffer)
        return len(value)

    def flush(self) -> None:
        buffer = self._buffer.get()
        if buffer.strip():
            self._emit(buffer.rstrip())
        self._buffer.set("")

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        """Expose the underlying standard file descriptor."""
        stream = sys.__stderr__ if self._level >= logging.ERROR else sys.__stdout__
        if stream is None:
            raise OSError("standard stream is unavailable")
        return stream.fileno()

    def _emit(self, message: str) -> None:
        _put_run_event(
            self._queue,
            {
                "type": "log",
                "timestamp": time.time(),
                "level": self._level,
                "node_id": current_agent_log_node_id() or _log_node.get() or self._node.get(),
                "message": _bounded_log_text(message),
                "channel": "stderr" if self._level >= logging.ERROR else "stdout",
                "attempt": _log_attempt.get(),
            },
        )


def _with_local_node_observers(
    node_id: str,
    task_id: str,
    fn: Callable[..., Any],
    stdout: _QueueStream,
    stderr: _QueueStream,
    event_queue: Any,
    step_outputs: StepOutputWriter | None,
) -> Callable[..., Any]:
    if getattr(fn, "__agent_step__", None) is not None:
        fn = _with_agent_evidence(node_id, fn, event_queue)
        fn = _with_evaluations(node_id, fn, event_queue)
    if getattr(fn, "__classifier_step__", None) is not None:
        fn = _with_classifier_evidence(node_id, fn, event_queue)
    fn = _with_step_io(node_id, fn, event_queue)
    if step_outputs is not None:
        fn = _with_step_output(task_id, fn, step_outputs)
    return _with_node_streams(node_id, fn, stdout, stderr)


def _with_node_streams(
    node_id: str,
    fn: Callable[..., Any],
    stdout: _QueueStream,
    stderr: _QueueStream,
) -> Callable[..., Any]:
    name = node_id

    if inspect.iscoroutinefunction(fn):

        @wraps(fn)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            attempt_token = _log_attempt.set(uuid4().hex)
            node_token = _log_node.set(name)
            stdout_binding = stdout.bind_node(name)
            stderr_binding = stderr.bind_node(name)
            try:
                return await fn(*args, **kwargs)
            finally:
                stdout.flush()
                stderr.flush()
                stdout.reset_node(stdout_binding)
                stderr.reset_node(stderr_binding)
                _log_attempt.reset(attempt_token)
                _log_node.reset(node_token)

        return async_wrapper

    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        attempt_token = _log_attempt.set(uuid4().hex)
        node_token = _log_node.set(name)
        stdout_binding = stdout.bind_node(name)
        stderr_binding = stderr.bind_node(name)
        try:
            return fn(*args, **kwargs)
        finally:
            stdout.flush()
            stderr.flush()
            stdout.reset_node(stdout_binding)
            stderr.reset_node(stderr_binding)
            _log_attempt.reset(attempt_token)
            _log_node.reset(node_token)

    return wrapper


def _with_agent_evidence(
    node_id: str,
    fn: Callable[..., Any],
    event_queue: Any,
) -> Callable[..., Any]:
    """Forward agent evidence through the coordinator's event protocol."""

    def emit(event: AgentEvidenceObserverEvent) -> None:
        # Sent as JSON: the operator validates each body once, in strict JSON mode.
        event_queue.put(
            {
                "type": "agent_evidence",
                "node_id": node_id,
                "event": event.model_dump_json(),
            }
        )

    if inspect.iscoroutinefunction(fn):

        @wraps(fn)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            with capture_agent_evidence(emit, errors="raise"), capture_agent_log_node(node_id):
                return await fn(*args, **kwargs)

        return async_wrapper

    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with capture_agent_evidence(emit, errors="raise"), capture_agent_log_node(node_id):
            return fn(*args, **kwargs)

    return wrapper


class _RunEventQueue(Protocol):
    def put(self, event: dict[str, object]) -> None: ...


def _with_classifier_evidence(
    node_id: str,
    fn: Callable[..., object],
    event_queue: _RunEventQueue,
) -> Callable[..., object]:
    """Publish owned, typed invocation snapshots before returning to user code."""

    def emit(invocation: ClassifierInvocation) -> None:
        event: dict[str, object] = {
            "type": "classifier_evidence",
            "node_id": node_id,
            "event": invocation.model_dump(mode="json"),
        }
        event_queue.put(event)

    if inspect.iscoroutinefunction(fn):

        @wraps(fn)
        async def async_wrapper(*args: object, **kwargs: object) -> object:
            with capture_classifier_evidence(emit):
                return await fn(*args, **kwargs)

        return async_wrapper

    @wraps(fn)
    def wrapper(*args: object, **kwargs: object) -> object:
        with capture_classifier_evidence(emit):
            return fn(*args, **kwargs)

    return wrapper


def _with_evaluations(
    node_id: str,
    fn: Callable[..., object],
    event_queue: _RunEventQueue,
) -> Callable[..., object]:
    """Snapshot at the successful agent return; never evaluate on the scheduler."""

    def publish(request: EvaluationRequest) -> None:
        event_queue.put(
            {
                "type": "evaluation_submitted",
                "node_id": node_id,
                "submission": request.model_dump(),
            }
        )

    def report_errors(errors: list[str]) -> None:
        for error in errors:
            try:
                publish(
                    EvaluationRequest(
                        evaluation_id=uuid4().hex,
                        created_at=time.time(),
                        error=f"Evaluation submission failed: {error}",
                    )
                )
            except BaseException:
                # A broken coordinator transport cannot report its own failure.
                # Capture already logged the handoff failure; do not recursively
                # write to that same transport or affect the step's return.
                pass

    if inspect.iscoroutinefunction(fn):

        @wraps(fn)
        async def async_wrapper(*args: object, **kwargs: object) -> object:
            with capture_evaluations(
                lambda value: publish(snapshot_evaluation(value))
            ) as errors:
                try:
                    return await fn(*args, **kwargs)
                finally:
                    report_errors([error.error for error in errors])

        return async_wrapper

    @wraps(fn)
    def wrapper(*args: object, **kwargs: object) -> object:
        with capture_evaluations(lambda value: publish(snapshot_evaluation(value))) as errors:
            try:
                return fn(*args, **kwargs)
            finally:
                report_errors([error.error for error in errors])

    return wrapper


def _with_step_io(
    node_id: str,
    fn: Callable[..., object],
    event_queue: _RunEventQueue,
) -> Callable[..., object]:
    """Publish bounded previews of a standard step's arguments and return value.

    Agent and classifier steps already retain their own typed inputs and outputs.
    The previews are built where the call runs, from values the call already holds.
    """
    if (
        getattr(fn, "__agent_step__", None) is not None
        or getattr(fn, "__classifier_step__", None) is not None
    ):
        return fn
    signatures = step_signatures(fn)

    def publish_inputs(args: tuple[object, ...], kwargs: dict[str, object]) -> None:
        inputs = preview_step_inputs(signatures, args, kwargs)
        event_queue.put(
            {"type": "step_inputs", "node_id": node_id, "inputs": inputs.model_dump_json()}
        )

    def publish_output(value: object) -> None:
        output = preview_value(value)
        event_queue.put(
            {"type": "step_output", "node_id": node_id, "output": output.model_dump_json()}
        )

    if inspect.iscoroutinefunction(fn):

        @wraps(fn)
        async def async_wrapper(*args: object, **kwargs: object) -> object:
            publish_inputs(args, kwargs)
            result = await fn(*args, **kwargs)
            publish_output(result)
            return result

        return async_wrapper

    @wraps(fn)
    def wrapper(*args: object, **kwargs: object) -> object:
        publish_inputs(args, kwargs)
        result = fn(*args, **kwargs)
        publish_output(result)
        return result

    return wrapper


def _with_step_output(
    node_id: str,
    fn: Callable[..., object],
    step_outputs: StepOutputWriter,
) -> Callable[..., object]:
    """Save a step's return value in the task that ran it, while its files still exist."""
    if inspect.iscoroutinefunction(fn):

        @wraps(fn)
        async def async_wrapper(*args: object, **kwargs: object) -> object:
            result = await fn(*args, **kwargs)
            # Copying file content must not hold up other steps on this event loop.
            await asyncio.to_thread(step_outputs.save, node_id, result)
            return result

        return async_wrapper

    @wraps(fn)
    def wrapper(*args: object, **kwargs: object) -> object:
        result = fn(*args, **kwargs)
        step_outputs.save(node_id, result)
        return result

    return wrapper


def _bounded_refusal(refusal: RerunRefusal) -> RerunRefusal:
    """Keep every problem, with each detail short enough to travel in a gRPC status."""
    return refusal.model_copy(
        update={
            "problems": tuple(
                problem.model_copy(
                    update={"detail": _bounded_event_text(problem.detail, _MAX_PROBLEM_DETAIL)}
                )
                for problem in refusal.problems
            )
        }
    )


def _put_preparation_event(event_queue: Any, event: dict[str, Any]) -> None:
    from .operator import _validate_preparation_event

    _validate_preparation_event(event)
    event_queue.put(event)


def _put_run_event(event_queue: Any, event: dict[str, Any]) -> None:
    from .operator import _validate_run_event

    _validate_run_event(event)
    event_queue.put(event)


def _put_terminal_run_event(
    event_queue: _SealableEventQueue,
    event: dict[str, Any],
) -> None:
    from .operator import _validate_run_event

    _validate_run_event(event)
    event_queue.put_terminal(event)


def _bounded_log_text(value: str) -> str:
    raw = value.encode("utf-8")
    if len(raw) <= 8192:
        return value
    return raw[:8100].decode("utf-8", "ignore") + " … [record truncated]"


def _bounded_event_text(value: object, maximum_length: int) -> str:
    rendered = value if type(value) is str else str(value)
    return rendered[:maximum_length]
