"""Data flows: tables recomputed from other tables, declared with ``@table`` and ``@dataflow``.

Each ``@table`` function computes one named table from its inputs: other tables of
the same data flow (positional calls in the ``@dataflow`` body) and tables outside it
(``<Table>.read()`` parameter defaults). A data flow is discovered like a workflow;
its descriptor carries a ``DataflowSpec``. Refreshing a data flow is not built yet.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import update_wrapper
from typing import Literal, overload

from pydantic import BaseModel, ConfigDict, Field

from ._tables._models import TABLE_NAME_PATTERN, check_table_name
from ._tables._schema import TableSchema
from ._tables._table import TableRead
from .dag import Node, NodeFuture, NodeType, Workflow, WorkflowContext, _workflow_context
from .machine_spec import _valid_reaction_cron
from .step_interface import (
    decoration_namespace,
    resolve_step_signature,
    step_interface_for_function,
)

type TableKind = Literal["table", "streaming_table"]


class DataflowDefinitionError(ValueError):
    """A data flow or one of its tables is declared in a way that cannot run."""


class DataflowTableSpec(BaseModel):
    """One table a data flow writes, and the tables it reads."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(pattern=TABLE_NAME_PATTERN)
    kind: TableKind = "table"
    node_id: str
    inputs: tuple[str, ...] = ()
    external_inputs: tuple[str, ...] = ()


class DataflowSpec(BaseModel):
    """What discovery publishes for one data flow; tables in dependency order."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    schedule: str | None = None
    on_commit: bool = False
    tables: tuple[DataflowTableSpec, ...]
    edges: tuple[tuple[str, str], ...] = ()
    external_inputs: tuple[str, ...] = ()


@dataclass
class _Capture:
    tables: dict[str, TableFunction] = field(default_factory=dict)  # node id -> table


_capture: ContextVar[_Capture | None] = ContextVar("_dataflow_capture", default=None)


class TableFunction:
    """A table recomputed by its data flow; call it only inside an ``@dataflow`` body."""

    def __init__(
        self,
        fn: Callable[..., object],
        *,
        name: str | None = None,
        schema: TableSchema | None = None,
        kind: TableKind = "table",
        namespace: dict[str, object] | None = None,
    ) -> None:
        label = getattr(fn, "__name__", repr(fn))
        if isinstance(fn, Node) or hasattr(fn, "__agent_step__"):
            raise DataflowDefinitionError(
                f"@table {label!r}: a table is a plain function; agent, integration "
                "and other step nodes cannot compute a table"
            )
        if inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn):
            raise DataflowDefinitionError(f"@table {label!r}: a table cannot be a generator")
        signature = resolve_step_signature(fn, namespace)
        returned = signature.return_annotation
        if getattr(returned, "__name__", None) == "LazyFrame" and str(
            getattr(returned, "__module__", "")
        ).startswith("polars"):
            raise DataflowDefinitionError(
                f"@table {label!r}: return a collected frame, not a pl.LazyFrame"
            )
        update_wrapper(self, fn)
        self.name = check_table_name(name if name is not None else label)
        self.schema = schema
        self.kind: TableKind = kind
        fn.__signature__ = signature  # type: ignore[attr-defined]
        self.node = Node(
            fn,
            NodeType.STEP,
            step_interface=step_interface_for_function(fn, namespace),
        )
        self.reads = tuple(
            parameter.default.table.name
            for parameter in signature.parameters.values()
            if isinstance(parameter.default, TableRead)
        )

    def __call__(self, *upstream: NodeFuture) -> NodeFuture:
        capture = _capture.get()
        if capture is None:
            raise DataflowDefinitionError(
                f"table {self.name!r} can only be called inside an @dataflow body"
            )
        if any(table.name == self.name for table in capture.tables.values()):
            raise DataflowDefinitionError(f"table {self.name!r} is computed twice")
        for value in upstream:
            if not isinstance(value, NodeFuture) or value.future_id not in capture.tables:
                raise DataflowDefinitionError(
                    f"table {self.name!r}: positional inputs must be other tables of "
                    "this data flow"
                )
        future = self.node(*upstream)
        capture.tables[future.future_id] = self
        return future


@overload
def table(fn: Callable[..., object], /) -> TableFunction: ...
@overload
def table(
    *, name: str | None = None, schema: TableSchema | None = None
) -> Callable[[Callable[..., object]], TableFunction]: ...
def table(
    fn: Callable[..., object] | None = None,
    /,
    *,
    name: str | None = None,
    schema: TableSchema | None = None,
) -> TableFunction | Callable[[Callable[..., object]], TableFunction]:
    """Declare a table recomputed by the data flow whose body calls it."""
    namespace = decoration_namespace()

    def decorator(f: Callable[..., object]) -> TableFunction:
        return TableFunction(f, name=name, schema=schema, namespace=namespace)

    return decorator(fn) if fn is not None else decorator


class DataflowWorkflow(Workflow):
    """The graph of a data flow: one step per table. Only a refresh runs it."""

    dataflow_spec: DataflowSpec

    def run(self, *args: object, **kwargs: object):  # type: ignore[override]
        raise DataflowDefinitionError("refreshing a data flow is not available yet")


class Dataflow:
    """Discovery builder of one data flow, marked like a workflow builder."""

    __avalanche_workflow__ = True
    __avalanche_dataflow__ = True

    def __init__(
        self,
        builder: Callable[[], None],
        *,
        schedule: str | None,
        on_commit: bool,
        name: str | None,
    ) -> None:
        update_wrapper(self, builder)
        self.builder = builder
        self.name = name if name is not None else builder.__name__
        if schedule is not None and not _valid_reaction_cron(schedule):
            raise DataflowDefinitionError(
                f"data flow {self.name!r}: schedule {schedule!r} is not a valid "
                "five-field UTC cron expression"
            )
        self.schedule = schedule
        self.on_commit = on_commit
        self._definition: DataflowWorkflow | None = None

    def __call__(self) -> DataflowWorkflow:
        if self._definition is None:
            self._definition = self._build()
        return self._definition

    def _build(self) -> DataflowWorkflow:
        capture = _Capture()
        context = WorkflowContext()
        capture_token = _capture.set(capture)
        context_token = _workflow_context.set(context)
        try:
            returned = self.builder()
        finally:
            _workflow_context.reset(context_token)
            _capture.reset(capture_token)
        if returned is not None:
            raise DataflowDefinitionError(f"data flow {self.name!r}: the body returns nothing")
        others = sorted(set(context.node_instances) - set(capture.tables))
        if others:
            raise DataflowDefinitionError(
                f"data flow {self.name!r}: its body may only call @table functions, "
                f"not {others}"
            )
        if not capture.tables:
            raise DataflowDefinitionError(f"data flow {self.name!r} computes no table")
        workflow = DataflowWorkflow(
            graph=context.graph,
            nodes=context.node_instances.copy(),
            node_slugs=context.node_slugs.copy(),
            name=self.name,
        )
        workflow.dataflow_spec = _spec(self, capture.tables, context.graph)
        return workflow


def _spec(
    flow: Dataflow,
    tables: dict[str, TableFunction],
    graph: dict[str, list[str]],
) -> DataflowSpec:
    streaming = sorted(t.name for t in tables.values() if t.kind == "streaming_table")
    if streaming:
        raise DataflowDefinitionError(
            f"data flow {flow.name!r}: streaming tables are not supported yet: {streaming}"
        )
    written = {t.name for t in tables.values()}
    inputs: dict[str, list[str]] = {t.name: [] for t in tables.values()}
    for parent, children in graph.items():
        for child in children:
            inputs[tables[child].name].append(tables[parent].name)
    for t in tables.values():
        # A read of a table this data flow writes is an edge inside it, not an input.
        inputs[t.name].extend(name for name in t.reads if name in written)
    order = _dependency_order(flow.name, inputs)
    by_name = {t.name: (node_id, t) for node_id, t in tables.items()}
    entries = tuple(
        DataflowTableSpec(
            name=name,
            kind=by_name[name][1].kind,
            node_id=by_name[name][0],
            inputs=tuple(sorted(set(inputs[name]))),
            external_inputs=tuple(
                sorted({r for r in by_name[name][1].reads if r not in written})
            ),
        )
        for name in order
    )
    return DataflowSpec(
        name=flow.name,
        schedule=flow.schedule,
        on_commit=flow.on_commit,
        tables=entries,
        edges=tuple((source, entry.name) for entry in entries for source in entry.inputs),
        external_inputs=tuple(sorted({r for e in entries for r in e.external_inputs})),
    )


def _dependency_order(flow: str, inputs: dict[str, list[str]]) -> tuple[str, ...]:
    remaining = {name: set(sources) for name, sources in inputs.items()}
    order: list[str] = []
    while remaining:
        ready = sorted(name for name, sources in remaining.items() if not sources)
        if not ready:
            raise DataflowDefinitionError(
                f"data flow {flow!r} has a cycle between tables {sorted(remaining)}"
            )
        order.extend(ready)
        for name in ready:
            del remaining[name]
        for sources in remaining.values():
            sources.difference_update(ready)
    return tuple(order)


def check_table_owners(specs: Iterable[DataflowSpec]) -> None:
    """Raise when one table is computed by two data flows."""
    owners: dict[str, str] = {}
    for spec in specs:
        for entry in spec.tables:
            owner = owners.setdefault(entry.name, spec.name)
            if owner != spec.name:
                raise DataflowDefinitionError(
                    f"table {entry.name!r} is computed by two data flows: "
                    f"{owner!r} and {spec.name!r}"
                )


def dataflow(
    fn: Callable[[], None] | None = None,
    /,
    *,
    schedule: str | None = None,
    on_commit: bool = False,
    name: str | None = None,
) -> Dataflow | Callable[[Callable[[], None]], Dataflow]:
    """Declare a data flow whose body wires ``@table`` calls.

    ``schedule`` is a five-field UTC cron expression; ``on_commit=True`` refreshes
    when a table read through ``.read()`` that this data flow does not write commits.
    """

    def decorator(f: Callable[[], None]) -> Dataflow:
        return Dataflow(f, schedule=schedule, on_commit=on_commit, name=name)

    return decorator(fn) if fn is not None else decorator
