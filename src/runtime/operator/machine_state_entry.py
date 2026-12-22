"""Qualify a freshly imported state entry graph before preparation or execution."""

from __future__ import annotations

from collections import defaultdict
from copy import copy

from avalanche.dag import NodeFuture, ParallelTasks, Workflow
from avalanche.waits import WaitNode


def qualify_state_entry(workflow: Workflow, entry: int, run: str | None = None) -> Workflow:
    """Prefix the node ids with the state entry, then with the hook run when given.

    ``run`` is ``r{M}`` for reaction run M and ``x`` for the exit hook run.

    The machine keeps the work it was built with, under its own node ids. Only what
    carries a node id is copied: the graph, its references and its wait nodes. The
    steps are shared with everything they hold, such as an agent step's runtime, which
    may own locks, queues or processes that cannot be copied.
    """
    prefix = f"e{entry}." if run is None else f"e{entry}.{run}."
    identities = {node_id: prefix + node_id for node_id in workflow.nodes}
    edges = defaultdict(
        list,
        {
            identities[parent]: [identities[child] for child in children]
            for parent, children in workflow.graph.items()
        },
    )
    # Each value seen, with its copy, or itself while its contents are visited.
    copies: dict[int, tuple[object, object]] = {}

    def qualified(value: object) -> object:
        if id(value) in copies:
            return copies[id(value)][1]
        if isinstance(value, NodeFuture):
            ref = copy(value)
            copies[id(value)] = (value, ref)
            ref.future_id = identities[value.future_id]
            ref.graph_ref = edges
            if isinstance(value.node, WaitNode):
                ref.node = wait_node(value.node)
            ref.args = tuple(qualified(item) for item in value.args)
            ref.kwargs = {key: qualified(item) for key, item in value.kwargs.items()}
            ref._incoming_refs = [qualified(item) for item in value._incoming_refs]
            ref.chain_start = qualified(value.chain_start)
            ref.chain_end = qualified(value.chain_end)
            return ref
        if isinstance(value, ParallelTasks):
            group = copy(value)
            copies[id(value)] = (value, group)
            group.graph_ref = edges
            group.branches = [qualified(item) for item in value.branches]
            group.chain_start = qualified(value.chain_start)
            return group
        copies[id(value)] = (value, value)
        result = value
        if isinstance(value, dict):
            items = {key: qualified(item) for key, item in value.items()}
            if any(items[key] is not item for key, item in value.items()):
                result = items
        elif isinstance(value, (list, tuple)):
            members = [qualified(item) for item in value]
            if any(new is not old for new, old in zip(members, value, strict=True)):
                result = (
                    type(value)(*members) if hasattr(value, "_fields") else type(value)(members)
                )
        copies[id(value)] = (value, result)
        return result

    def wait_node(node: WaitNode) -> WaitNode:
        if id(node) not in copies:
            copies[id(node)] = (node, copy(node))
        return copies[id(node)][1]

    graph = copy(workflow)
    graph.graph = edges
    graph.nodes = {
        identities[node_id]: qualified(ref) for node_id, ref in workflow.nodes.items()
    }
    graph.returns = qualified(workflow.returns)
    graph.node_slugs = {identities[node_id]: slug for node_id, slug in graph.node_slugs.items()}
    graph.node_waits = {
        identities[node_id]: spec.model_copy(
            update={
                "run_start_node_id": None
                if spec.run_start_node_id is None
                else identities[spec.run_start_node_id],
                "show_node_id": None
                if spec.show_node_id is None
                else identities[spec.show_node_id],
                "map_source_node_id": None
                if spec.map_source_node_id is None
                else identities[spec.map_source_node_id],
            }
        )
        for node_id, spec in graph.node_waits.items()
    }
    for node_id, spec in graph.node_waits.items():
        node = graph.nodes[node_id].node
        if not isinstance(node, WaitNode):
            raise TypeError("Wait declaration belongs to a non-wait node")
        node.spec = spec
    graph.node_runs = {identities[node_id]: spec for node_id, spec in graph.node_runs.items()}
    graph.node_machines = {
        identities[node_id]: spec for node_id, spec in graph.node_machines.items()
    }
    return graph
