"""Embedded dependency scheduler: only executable nodes enter the worker pool."""

from __future__ import annotations

import inspect
import logging
import os
from collections.abc import Callable
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from contextvars import copy_context
from typing import TYPE_CHECKING, TypeVar

from pydantic import BaseModel, JsonValue, TypeAdapter

from .input_ref import InputRef
from .local_waits import LocalWaits, Reconcile
from .policies import MAX_GENERATION, NonRetryableError, OutcomeUnknownError
from .run_steps import RunWaitNode
from .skips import StepSkipped, upstream_skip_reason
from .waits import WaitNode

if TYPE_CHECKING:
    from runtime.operator.hooks import RunHooks

    from .dag import NodeFuture, Workflow

T = TypeVar("T")


def run_local_schedule(
    workflow: Workflow,
    order: list[str],
    dependencies: dict[str, list[str]],
    results: dict[str, T],
    max_workers: int | None,
    waits: LocalWaits,
    submit: Callable[..., tuple[NodeFuture, T]],
    complete: Callable[[str, NodeFuture, T], None],
    hooks: RunHooks | None,
    cancel_requested: Callable[[], bool] | None,
    resolve_list: Callable[[list[T] | NodeFuture | InputRef], list[T]],
    gather: Callable[[str, tuple[str, ...]], None],
    submit_machine: Callable[[str], Future[tuple[NodeFuture, T]]],
    skipped: set[str],
    skip: Callable[[str, str], None],
) -> None:
    capacity = max_workers if max_workers is not None else min(32, (os.cpu_count() or 1) + 4)
    remaining = list(order)
    completed: set[str] = set()
    failed: set[str] = set()
    pending: dict[Future[tuple[NodeFuture, T]], str] = {}
    parked: set[str] = set()
    holds: set[str] = set()
    map_groups: dict[str, tuple[str, ...]] = {}
    show_decisions: dict[str, str] = {}
    attempts: dict[str, int] = dict.fromkeys(order, 0)
    failure: Exception | None = None
    cancelled = False
    planned = dict(workflow.planned_skips())
    # Contained failures: each failed step, and each step skipped because of one,
    # maps to the slug of the failed step; the first failure ends the run at the end.
    blocked: dict[str, str] = {}
    contained: Exception | None = None
    last_idle_counts: tuple[int, int, int] | None = None

    def executor_slots() -> int:
        # Host-operation futures are resolved by the operator, not by the pool.
        return sum(
            workflow.nodes[item].node.node_type.value not in {"machine", "run"}
            and not isinstance(workflow.nodes[item].node, RunWaitNode)
            for item in pending.values()
        )

    def show_decision(show_id: str, child: str) -> None:
        """Open the decision whose show step completed."""
        from .dag import _unwrap_lineaged_tree

        shown = _unwrap_lineaged_tree(results[show_id])
        if not isinstance(shown, BaseModel):
            raise TypeError("decision.map show must return a Pydantic model")
        if hooks and hooks.on_node_start:
            hooks.on_node_start(child)
        waits.arm_shown_decision(child, shown.model_dump(mode="json"))

    def drop_decision(child: str) -> None:
        """An item whose show step is skipped gets no decision."""
        waits.drop_decision(child)
        for group, children in map_groups.items():
            if child in children:
                map_groups[group] = tuple(other for other in children if other != child)

    if hooks is not None and hooks.resume_results is not None:
        from ._frames import annotation_has_frames, restore_step_value
        from .results import EncodedWorkflowResult, decode_workflow_result
        for node_id, document in hooks.resume_results.items():
            if node_id not in workflow.nodes:
                continue
            ref = workflow.nodes[node_id]
            value = decode_workflow_result(EncodedWorkflowResult(value_json=document))
            if isinstance(ref.node, RunWaitNode):
                # The stored output is already decoded; use the declared target model.
                from .results import RunResult, encode_workflow_result
                value = ref.node.decode(RunResult.from_payload(
                    waits.run_id, encode_workflow_result(value)))
            else:
                annotation = inspect.signature(ref.node.fn, eval_str=True).return_annotation
                if annotation_has_frames(annotation):
                    # A frame returned alone stays a reference its consumer reads.
                    value = restore_step_value(annotation, value)
                elif annotation is not inspect.Signature.empty:
                    value = TypeAdapter(annotation).validate_python(value)
            complete(node_id, ref, value)
            completed.add(node_id)
            remaining.remove(node_id)

    from runtime.operator.map_driver import DynamicMaps

    maps = DynamicMaps(
        run_id=waits.run_id,
        nodes=workflow.nodes,
        node_slugs=workflow.node_slugs,
        dependencies=dependencies,
        ready=remaining,
        completed=completed,
        failed=failed,
        resolve_list=resolve_list,
        gather=gather,
        hooks=hooks,
        skipped=skipped,
        skip=skip,
    )

    def notify(_future: Future[tuple[NodeFuture, T]]) -> None:
        waits.notify()

    def reviewed(node_id: str) -> JsonValue:
        from .dag import _unwrap_lineaged_tree

        spec = workflow.node_waits[node_id]
        if spec.show_node_id is None:
            return spec.show
        value = _unwrap_lineaged_tree(results[spec.show_node_id])
        if spec.show_index is not None:
            value = value[spec.show_index]
        if isinstance(value, BaseModel):
            return value.model_dump(mode="json")
        return TypeAdapter(JsonValue).validate_python(value)

    with ThreadPoolExecutor(
        max_workers=capacity, thread_name_prefix=f"avalanche-local-{waits.run_id}"
    ) as pool:
        while (
            remaining
            or pending
            or parked
            or map_groups
            or any(not group.finished for group in maps.groups.values())
        ):
            with waits.condition:
                if (
                    (remaining or parked or map_groups)
                    # Closed waits never resolve: a due timer would be polled forever.
                    and (waits.closed or (cancel_requested is not None and cancel_requested()))
                ):
                    cancelled = True
                if failure is not None or cancelled:
                    break
                progressed = False
                for task in list(pending):
                    if not task.done():
                        continue
                    node_id = pending.pop(task)
                    progressed = True
                    ref = workflow.nodes[node_id]
                    try:
                        node_ref, value = task.result()
                    except StepSkipped as exc:
                        # A skip is the step's own outcome: never retried, never a failure.
                        skip(node_id, exc.reason)
                        if node_id in show_decisions:
                            drop_decision(show_decisions[node_id])
                    except Exception as exc:
                        policy = ref.node.policy
                        if (
                            isinstance(exc, OutcomeUnknownError)
                            and policy.on_uncertain == "hold"
                        ):
                            annotation = inspect.signature(ref.node.fn).return_annotation
                            if annotation is inspect.Signature.empty:
                                failure = TypeError("hold steps require a return annotation")
                                break
                            waits.add_hold(node_id, TypeAdapter(annotation))
                            waits.arm(node_id)
                            holds.add(node_id)
                            parked.add(node_id)
                        elif (
                            not isinstance(exc, NonRetryableError)
                            and not (
                                isinstance(exc, OutcomeUnknownError)
                                and policy.on_uncertain == "fail"
                            )
                            and attempts[node_id] <= policy.effective_retries
                        ):
                            if hooks and hooks.on_node_retry:
                                most = policy.effective_retries + 1
                                hooks.on_node_retry(node_id, attempts[node_id], most, exc)
                            remaining.append(node_id)
                        else:
                            if hooks and hooks.on_node_failure:
                                hooks.on_node_failure(node_id, exc)
                                if node_id in show_decisions:
                                    hooks.on_node_failure(show_decisions[node_id], exc)
                            shown = node_id in show_decisions
                            if workflow.contains_failures and not shown:
                                # A mapped child's failure is its map's to contain.
                                if maps.item_failed(node_id, exc):
                                    continue
                                blocked[node_id] = ref.node_slug
                                contained = contained or exc
                            elif shown or not maps.item_failed(node_id, exc):
                                failure = exc
                                break
                    else:
                        complete(node_id, node_ref, value)
                        completed.add(node_id)
                        if node_id in show_decisions:
                            show_decision(node_id, show_decisions[node_id])

                for group, children in list(map_groups.items()):
                    if not all(waits.resolved(child) for child in children):
                        continue
                    try:
                        outputs = [waits.result(child) for child in children]
                        complete(group, workflow.nodes[group], outputs)
                    except Exception as exc:
                        failure = exc
                        if hooks and hooks.on_node_failure:
                            hooks.on_node_failure(group, exc)
                        break
                    completed.add(group)
                    del map_groups[group]
                    progressed = True

                for node_id in list(parked):
                    if not waits.resolved(node_id):
                        continue
                    progressed = True
                    try:
                        value = waits.result(node_id)
                        if node_id in holds:
                            if not isinstance(value, Reconcile):
                                raise TypeError("hold requires a reconciliation outcome")
                            if value.kind == "retry":
                                if attempts[node_id] >= MAX_GENERATION:
                                    raise OutcomeUnknownError("generation_ceiling")
                                # Human authorization is one new attempt, not a reset of
                                # the automatic ladder or of the logical step key.
                                remaining.append(node_id)
                                holds.remove(node_id)
                                parked.remove(node_id)
                                continue
                            if value.kind == "fail":
                                raise OutcomeUnknownError("operator failed uncertain step")
                            annotation = inspect.signature(
                                workflow.nodes[node_id].node.fn
                            ).return_annotation
                            value = TypeAdapter(annotation).validate_python(value.output)
                            holds.remove(node_id)
                        complete(node_id, workflow.nodes[node_id], value)
                    except Exception as exc:
                        if hooks and hooks.on_node_failure:
                            hooks.on_node_failure(node_id, exc)
                        parked.remove(node_id)
                        holds.discard(node_id)
                        if node_id in show_decisions or not maps.item_failed(node_id, exc):
                            failure = exc
                            break
                        continue
                    completed.add(node_id)
                    parked.remove(node_id)

                if failure is not None:
                    break
                while maps.expand():
                    progressed = True
                if workflow.contains_failures:
                    for parent, group in maps.groups.items():
                        if parent in failed and parent not in blocked and group.failures:
                            blocked[parent] = workflow.nodes[parent].node_slug
                            contained = contained or group.failures[0].error
                for node_id in list(remaining):
                    if cancel_requested is not None and cancel_requested():
                        cancelled = True
                        break
                    ref = workflow.nodes[node_id]
                    node = ref.node
                    mapped = isinstance(node, WaitNode) and node.spec.map_max_items is not None
                    show_group_id = node.spec.show_node_id if mapped else None
                    if not all(
                        parent in completed or parent in skipped or parent in blocked
                        for parent in dependencies.get(node_id, [])
                        if parent != show_group_id
                    ):
                        continue
                    failed_parents = [p for p in dependencies.get(node_id, []) if p in blocked]
                    if failed_parents or node_id in planned:
                        remaining.remove(node_id)
                        if failed_parents:
                            blocked[node_id] = blocked[failed_parents[0]]
                            skip(node_id, workflow.failure_skip_reason(blocked[node_id]))
                        else:
                            skip(node_id, planned[node_id])
                        progressed = True
                        continue
                    skipped_parents = [p for p in dependencies.get(node_id, []) if p in skipped]
                    if skipped_parents and (
                        isinstance(node, WaitNode) or node.node_type.value in {"machine", "run"}
                    ):
                        # Waits and host operations take no nullable inputs: they are
                        # skipped with any step they depend on. A plain step decides
                        # when it is bound (bind_skipped_inputs).
                        remaining.remove(node_id)
                        upstream = workflow.nodes[skipped_parents[0]].node_slug
                        skip(node_id, upstream_skip_reason(upstream))
                        progressed = True
                        continue
                    if isinstance(ref.node, WaitNode) and not isinstance(node, RunWaitNode):
                        if hooks and hooks.on_node_start:
                            hooks.on_node_start(node_id)
                        spec = ref.node.spec
                        if spec.map_max_items is not None:
                            from .dag import _unwrap_lineaged_tree

                            indexes = None
                            if spec.map_source_node_id is not None:
                                source = ref.kwargs["items"]
                                items = _unwrap_lineaged_tree(results[source.future_id])
                                if source.tuple_index is not None:
                                    items = items[source.tuple_index]
                                elif maps.is_mapped(source):
                                    n = maps.groups[source.future_id].n
                                    assert n is not None
                                    indexes = [
                                        index for index in range(n)
                                        if f"{source.future_id}[{index}]" in completed
                                    ]
                                if not isinstance(items, list):
                                    raise TypeError("decision.map input must resolve to a list")
                                wire = [
                                    item.model_dump(mode="json")
                                    if isinstance(item, BaseModel)
                                    else item
                                    for item in items
                                ]
                            else:
                                assert spec.map_items is not None
                                wire = spec.map_items
                                items = ref.node.map_values
                            validated = TypeAdapter(list[JsonValue]).validate_python(wire)
                            children = waits.expand_decisions(
                                node_id,
                                validated,
                                arm=show_group_id is None,
                                indexes=indexes,
                            )
                            map_groups[node_id] = children
                            if show_group_id is not None:
                                show_of = {
                                    f"{show_group_id}{child.removeprefix(node_id)}": child
                                    for child in children
                                }
                                dependencies[node_id] = list(show_of)
                                # Over a mapped step's results, an item's show step runs as
                                # soon as that item is done: it can be ahead of this.
                                for show_id, child in show_of.items():
                                    if show_id in completed:
                                        show_decision(show_id, child)
                                    elif show_id in skipped:
                                        drop_decision(child)
                                    else:
                                        show_decisions[show_id] = child
                        else:
                            waits.arm(node_id, reviewed(node_id))
                            parked.add(node_id)
                    elif (
                        node.node_type.value in {"machine", "run"}
                        or isinstance(node, RunWaitNode)
                    ):
                        if hooks and hooks.on_node_start:
                            hooks.on_node_start(node_id)
                        attempts[node_id] = attempts.get(node_id, 0) + 1
                        task = submit_machine(node_id)
                        pending[task] = node_id
                        task.add_done_callback(notify)
                    else:
                        if executor_slots() >= capacity:
                            continue
                        if hooks and hooks.on_node_start:
                            hooks.on_node_start(node_id)
                        attempts[node_id] = attempts.get(node_id, 0) + 1
                        task = pool.submit(
                            copy_context().run, submit, node_id, emit_hooks=False
                        )
                        pending[task] = node_id
                        task.add_done_callback(notify)
                    remaining.remove(node_id)
                    progressed = True
                if cancelled:
                    break
                if not progressed and not pending and not parked and not map_groups:
                    maps.raise_failures()
                    if remaining or any(not group.finished for group in maps.groups.values()):
                        raise RuntimeError("Local workflow scheduler has no runnable nodes")
                if not progressed and (remaining or pending or parked or map_groups):
                    active = executor_slots()
                    counts = (active, len(pending) - active, len(parked) + len(map_groups))
                    if counts != last_idle_counts:
                        logging.getLogger(__name__).debug(
                            "Scheduler idle run_id=%s active_executor_slots=%d capacity=%d "
                            "pending_host_operations=%d parked_waits=%d coordinator_pid=%d",
                            waits.run_id, active, capacity, counts[1], counts[2], os.getpid(),
                        )
                        last_idle_counts = counts
                    waits.condition.wait(timeout=waits.next_deadline())

    if failure is not None:
        raise failure
    if cancelled:
        raise CancelledError()
    maps.raise_failures()
    if contained is not None:
        raise contained
