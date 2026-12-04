"""Run-local map expansion shared by the ordinary retry/wait scheduler."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from avalanche.dag import MapFuture, NodeFuture
from avalanche.input_ref import InputRef
from avalanche.mapping import (
    AcceptedItemError,
    MapItemFailure,
    MapItemsFailed,
    NodesExpanded,
)
from avalanche.skips import upstream_skip_reason

from .hooks import RunHooks


@dataclass
class _Group[T]:
    future: MapFuture
    n: int | None = None
    created: set[int] = field(default_factory=set)
    failures: list[MapItemFailure] = field(default_factory=list)
    finished: bool = False
    plain: dict[int, list[T]] = field(default_factory=dict)


class DynamicMaps[T]:
    def __init__(
        self,
        *,
        run_id: str,
        nodes: dict[str, NodeFuture],
        node_slugs: dict[str, str],
        dependencies: dict[str, list[str]],
        ready: list[str],
        completed: set[str],
        failed: set[str],
        resolve_list: Callable[[list[T] | NodeFuture | InputRef], list[T]],
        gather: Callable[[str, tuple[str, ...]], None],
        hooks: RunHooks | None,
        skipped: set[str],
        skip: Callable[[str, str], None],
    ) -> None:
        self.run_id = run_id
        self.nodes = nodes
        self.node_slugs = node_slugs
        self.dependencies = dependencies
        self.ready = ready
        self.completed = completed
        self.failed = failed
        self.resolve_list = resolve_list
        self.gather = gather
        self.hooks = hooks
        self.skipped = skipped
        self.skip = skip
        self.groups: dict[str, _Group[T]] = {}
        self.expected_counts: dict[str, int] = {}
        self.children: dict[str, tuple[str, int]] = {}
        for future in tuple(nodes.values()):
            # A rerun leaves skipped maps out of the schedule; they must not expand.
            if isinstance(future, MapFuture) and future.future_id in ready:
                self.add(future)

    def add(self, future: MapFuture) -> None:
        self.groups[future.future_id] = _Group(future)
        if future.future_id in self.ready:
            self.ready.remove(future.future_id)

    def is_mapped(self, arg: list[T] | NodeFuture | InputRef) -> bool:
        """A map in this schedule feeds items; a reused one is already a plain list."""
        return isinstance(arg, MapFuture) and arg.future_id in self.groups

    def emit_failure(self, node_id: str, error: Exception) -> None:
        self.failed.add(node_id)
        if self.hooks and self.hooks.on_node_failure:
            self.hooks.on_node_failure(node_id, error)

    def publish(self, parent: str, ids: tuple[str, ...], n: int) -> None:
        chain = {}
        frontier = [parent]
        while frontier:
            source = frontier.pop()
            for target, group in self.groups.items():
                if target not in chain and any(
                    isinstance(arg, MapFuture) and arg.future_id == source
                    for arg in group.future.args
                ):
                    chain[target] = n
                    frontier.append(target)
        for target, count in {parent: n, **chain}.items():
            if target in self.expected_counts and self.expected_counts[target] != count:
                error = ValueError(
                    f"{self.groups[target].future.node.name}: map_length_mismatch "
                    f"lengths {[self.expected_counts[target], count]}"
                )
                self.emit_failure(target, error)
                raise error
        self.expected_counts.update({parent: n, **chain})
        if self.hooks and self.hooks.on_nodes_expanded:
            self.hooks.on_nodes_expanded(
                NodesExpanded(
                    run_id=self.run_id, parent=parent, children=ids, n_expected=n, chain=chain
                )
            )

    def expand(self) -> bool:
        changed = False
        for parent, group in self.groups.items():
            if group.finished:
                continue
            future = group.future
            mapped_sources = {arg.future_id for arg in future.args if self.is_mapped(arg)}
            plain_dependencies = set(self.dependencies.get(parent, ())) - mapped_sources
            # The input lists are the positional arguments. When one comes from a
            # skipped step there is nothing to map over: the whole map is skipped.
            # A broadcast keyword input is bound per item, like any other input.
            skipped_source = next(
                (
                    arg.future_id
                    for arg in future.args
                    if isinstance(arg, NodeFuture) and arg.future_id in self.skipped
                ),
                None,
            )
            if skipped_source is not None and group.n is None:
                group.finished = True
                self.skip(parent, upstream_skip_reason(self.nodes[skipped_source].node_slug))
                changed = True
                continue
            if not plain_dependencies <= self.completed | self.skipped:
                continue
            if any(self.groups[source].n is None for source in mapped_sources):
                continue
            if group.n is None:
                lengths = []
                for position, arg in enumerate(future.args):
                    if self.is_mapped(arg):
                        lengths.append(self.groups[arg.future_id].n)
                    else:
                        group.plain[position] = self.resolve_list(arg)
                        lengths.append(len(group.plain[position]))
                if len(set(lengths)) != 1:
                    error = ValueError(
                        f"{future.node.name}: map_length_mismatch lengths {lengths}"
                    )
                    self.emit_failure(parent, error)
                    raise error
                n = lengths[0]
                assert n is not None
                if n > future.map_spec.max_items:
                    error = ValueError(
                        f"{future.node.name}: map_overflow input length {n} exceeds max_items "
                        f"{future.map_spec.max_items} (raise with max_items=, hard cap 64)"
                    )
                    self.emit_failure(parent, error)
                    raise error
                labels = future.map_spec.item_labels
                if labels is not None and len(labels) != n:
                    error = ValueError(
                        f"{future.node.name}: map_label_mismatch {len(labels)} labels "
                        f"for {n} items"
                    )
                    self.emit_failure(parent, error)
                    raise error
                group.n = n
                self.publish(parent, (), n)
                if self.hooks and self.hooks.on_node_start:
                    self.hooks.on_node_start(parent)
                changed = True
            n = group.n
            assert n is not None
            ids = []
            # A limited map releases a child only while fewer than max_parallel of
            # its created children are unfinished.
            finished = self.completed | self.failed | self.skipped
            room = future.map_spec.max_parallel
            if room is not None:
                room -= sum(f"{parent}[{index}]" not in finished for index in group.created)
            for index in range(n):
                if index in group.created:
                    continue
                if room is not None and room <= 0:
                    break
                upstream_items = {f"{source}[{index}]" for source in mapped_sources}
                # An item whose upstream item was skipped is created; the scheduler
                # then skips it in turn.
                if not upstream_items <= self.completed | self.skipped:
                    continue
                child_id = f"{parent}[{index}]"
                args = tuple(
                    self.nodes[f"{arg.future_id}[{index}]"]
                    if self.is_mapped(arg)
                    else group.plain[position][index]
                    for position, arg in enumerate(future.args)
                )
                child = NodeFuture(
                    node=future.node,
                    future_id=child_id,
                    graph_ref=future.graph_ref,
                    node_slug=f"{future.node_slug}[{index}]",
                    args=args,
                    kwargs=future.kwargs,
                )
                self.nodes[child_id] = child
                self.node_slugs[child_id] = child.node_slug
                self.dependencies[child_id] = [*plain_dependencies, *sorted(upstream_items)]
                group.created.add(index)
                self.children[child_id] = (parent, index)
                ids.append(child_id)
                if room is not None:
                    room -= 1
            if ids:
                if mapped_sources:
                    self.ready[0:0] = ids
                else:
                    self.ready.extend(ids)
                self.publish(parent, tuple(ids), n)
                changed = True
            item_ids = tuple(f"{parent}[{index}]" for index in range(n))
            accepted = (
                {c for c in item_ids if c in self.failed} if not group.failures else set()
            )
            if all(
                child_id in self.completed or child_id in self.skipped or child_id in accepted
                for child_id in item_ids
            ):
                # Skipped items are left out of the collected list.
                self.gather(
                    parent,
                    tuple(c for c in item_ids if c not in self.skipped and c not in accepted),
                )
                group.finished = True
                self.completed.add(parent)
                if self.hooks and self.hooks.on_node_success:
                    self.hooks.on_node_success(parent)
                changed = True
            elif all(
                child_id in self.completed
                or child_id in self.failed
                or child_id in self.skipped
                for child_id in item_ids
            ):
                self.emit_failure(
                    parent, MapItemsFailed(future.node.name, tuple(group.failures))
                )
                group.finished = True
                changed = True
        return changed

    def item_failed(self, node_id: str, error: Exception) -> bool:
        if node_id not in self.children:
            return False
        self.failed.add(node_id)
        parent, index = self.children[node_id]
        group = self.groups[parent]
        if isinstance(error, AcceptedItemError):
            return True  # drawn failed; its map does not fail for it
        group.failures.append(MapItemFailure(index, node_id, error))
        if group.future.map_spec.fail_fast:
            failure = MapItemsFailed(group.future.node.name, tuple(group.failures))
            self.emit_failure(parent, failure)
            raise failure from error
        return True

    def raise_failures(self) -> None:
        failures = tuple(item for group in self.groups.values() for item in group.failures)
        if failures:
            raise MapItemsFailed("workflow", failures)
