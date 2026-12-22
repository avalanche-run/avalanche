"""Stable workflow metadata extraction for operator projections."""

from __future__ import annotations

import inspect
import textwrap

from pydantic import BaseModel, ConfigDict, JsonValue

from avalanche.agent.declaration import AgentDeclaration
from avalanche.dag import MapFuture, Node, NodeFuture, NodeType, Workflow, run_input_parameters
from avalanche.input_ref import InputRef
from avalanche.integrations import StepIntegrations, step_integration_declarations
from avalanche.machine import _MachineWorkflow
from avalanche.mapping import MapSpec
from avalanche.runtime import BaseInput


class WorkflowInputDeclaration(BaseModel):
    """The declared run input model and the steps that receive it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type_name: str
    json_schema: dict[str, JsonValue]
    consumer_node_ids: tuple[str, ...]


# Run input has no size limit of its own; larger values are run but not displayed.
MAX_PREPARED_INPUT_LENGTH = 1024 * 1024


class PreparedRunInput(BaseModel):
    """The validated values a run starts with and the fields its caller supplied."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    values_json: str
    supplied_fields: tuple[str, ...]


def _receives_run_input(future: NodeFuture, input_type: type[BaseInput]) -> bool:
    if any(isinstance(value, InputRef) for value in (*future.args, *future.kwargs.values())):
        return True
    # The same rule the runtime uses to inject the run input into a step.
    return bool(run_input_parameters(future.node.fn, future.args, future.kwargs, input_type))


def input_declaration_for_workflow(workflow: Workflow, node_ids: list[str]) -> str:
    """Describe the declared run input; empty when the workflow declares none."""
    if workflow.input_type is None:
        return ""
    return WorkflowInputDeclaration(
        type_name=workflow.input_type.__name__,
        json_schema=workflow.input_type.model_json_schema(by_alias=False),
        consumer_node_ids=tuple(
            node_id
            for node_id in node_ids
            if _receives_run_input(workflow.nodes[node_id], workflow.input_type)
        ),
    ).model_dump_json()


def agent_declarations_for_workflow(
    workflow: Workflow, node_ids: list[str]
) -> dict[str, AgentDeclaration]:
    """Describe every agent step; a step that cannot be described fails discovery."""
    declarations: dict[str, AgentDeclaration] = {}
    for node_id in node_ids:
        spec = getattr(workflow.nodes[node_id].node.fn, "__agent_step__", None)
        if spec is not None:
            declarations[node_id] = spec.declaration(workflow.agent_defaults)
    return declarations


def integration_declarations_for_workflow(
    workflow: Workflow, node_ids: list[str]
) -> dict[str, StepIntegrations]:
    """The integrations each step declares; steps that declare none are left out.

    A machine has no steps of its own, so its states' steps are read: ``<work>`` for a
    hook that is one step, ``<work>.<node ID>`` for a step of a workflow it runs.
    Reads only what the step decorators recorded: no network, no account.
    """
    steps = {node_id: workflow.nodes[node_id].node for node_id in node_ids}
    if isinstance(workflow, _MachineWorkflow):
        for name, work in workflow.works.items():
            one_step = isinstance(workflow.work_hooks[name], Node)
            for node_id, future in work.nodes.items():
                steps[name if one_step else f"{name}.{node_id}"] = future.node
    return {
        node_id: step_integration_declarations(step.integrations)
        for node_id, step in steps.items()
        if step.integrations
    }


def map_specs_for_workflow(workflow: Workflow, node_ids: list[str]) -> dict[str, MapSpec]:
    return {
        node_id: future.map_spec
        for node_id in node_ids
        if isinstance((future := workflow.nodes[node_id]), MapFuture)
    }


def step_interface_for_workflow(workflow: Workflow, node_ids: list[str]) -> dict[str, str]:
    """Snapshot each node's Python interface independently of invocation metadata."""
    return {
        node_id: workflow.nodes[node_id].node.step_interface.model_dump_json()
        for node_id in node_ids
    }


def node_docstring_lines_for_workflow(
    workflow: Workflow, node_ids: list[str]
) -> dict[str, str]:
    """Return first docstring lines for source-bearing nodes, including classifiers."""
    lines_by_node: dict[str, str] = {}
    for node_id in node_ids:
        node = workflow.nodes[node_id].node
        if node.node_type not in (NodeType.SOURCE, NodeType.STEP, NodeType.DEST):
            continue
        if getattr(node.fn, "__agent_step__", None) is not None:
            continue
        docstring = inspect.getdoc(node.fn)
        if docstring is None:
            continue
        docstring_line = next(
            (line.strip() for line in docstring.splitlines() if line.strip()), ""
        )
        if docstring_line:
            lines_by_node[node_id] = docstring_line
    return lines_by_node


def node_source_code_for_workflow(workflow: Workflow, node_ids: list[str]) -> dict[str, str]:
    """Return source blocks for ordinary and classifier nodes, excluding agents."""
    source_by_node: dict[str, str] = {}
    for node_id in node_ids:
        node = workflow.nodes[node_id].node
        if node.node_type not in (NodeType.SOURCE, NodeType.STEP, NodeType.DEST):
            continue
        if getattr(node.fn, "__agent_step__", None) is not None:
            continue
        try:
            source_code = textwrap.dedent(inspect.getsource(node.fn)).rstrip()
        except (OSError, TypeError):
            continue
        if source_code:
            source_by_node[node_id] = source_code
    return source_by_node


def machine_source_code_for_workflow(workflow: Workflow) -> dict[str, str]:
    """Return the source of each machine hook's step or workflow, as ``work:<name>``.

    A machine has no steps of its own; its states' side panel shows the code each
    hook runs. Empty for a workflow that is not a machine.
    """
    if not isinstance(workflow, _MachineWorkflow):
        return {}
    sources: dict[str, str] = {}
    for name, hook in workflow.work_hooks.items():
        try:
            source = textwrap.dedent(
                inspect.getsource(hook.fn if isinstance(hook, Node) else hook)
            ).rstrip()
        except (OSError, TypeError):
            continue
        if source:
            sources[f"work:{name}"] = source
    return sources
