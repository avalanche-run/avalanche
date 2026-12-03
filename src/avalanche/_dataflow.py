"""Data flows: tables recomputed from other tables, declared with ``@table`` and ``@dataflow``.

Each ``@table`` function computes one named table from its inputs: other tables of
the same data flow (positional calls in the ``@dataflow`` body) and tables outside it
(``<Table>.read()`` parameter defaults). A data flow is discovered like a workflow;
its descriptor carries a ``DataflowSpec``; the operator runs each refresh.
"""

from __future__ import annotations

import hashlib
import inspect
import sys
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import update_wrapper, wraps
from typing import Literal, overload

from pydantic import BaseModel, ConfigDict, Field

from ._tables._errors import TableNotFoundError, TableSchemaError, TableScopeError
from ._tables._models import (
    TABLE_NAME_PATTERN,
    CommitFile,
    CommitWriter,
    TableLayout,
    check_table_name,
    data_key,
)
from ._tables._schema import (
    TableSchema,
    arrow_schema_of,
    columns_of,
    conform,
    delta_layout,
    encode_schema,
)
from ._tables._scope import require_table_scope
from ._tables._table import TableRead, TableRef, check_read_version
from .dag import Node, NodeFuture, NodeType, Workflow, WorkflowContext, _workflow_context
from .machine_spec import _valid_reaction_cron
from .skips import SkippedValue
from .step_interface import (
    decoration_namespace,
    resolve_step_signature,
    step_interface_for_function,
)

type TableKind = Literal["table", "streaming_table"]


class DataflowDefinitionError(ValueError):
    """A data flow or one of its tables is declared in a way that cannot run."""


class DataflowNotFoundError(LookupError):
    """No data flow has the given name."""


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
        self.inputs: tuple[str, ...] = ()  # tables of the same data flow; set by _build
        self.table_reads = tuple(
            parameter.default
            for parameter in signature.parameters.values()
            if isinstance(parameter.default, TableRead)
        )
        self.reads = tuple(read.table.name for read in self.table_reads)

        annotations = {name: p.annotation for name, p in signature.parameters.items()}
        positional = [
            parameter.annotation
            for parameter in signature.parameters.values()
            if parameter.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]

        @wraps(fn)
        def refresh_step(*args: object, **kwargs: object) -> object:
            # An unchanged input table of this data flow arrives as a read of the
            # version it kept (DataflowWorkflow.stand_in_skipped); read it here.
            args = tuple(
                value.load(positional[index]) if isinstance(value, TableRead) else value
                for index, value in enumerate(args)
            )
            kwargs = {
                name: value.load(annotations[name]) if isinstance(value, TableRead) else value
                for name, value in kwargs.items()
            }
            output = fn(*args, **kwargs)
            commit_output(self, output)
            return output

        self.node = Node(
            refresh_step,
            NodeType.STEP,
            step_interface=step_interface_for_function(fn, namespace),
        )

    def read(self, *, version: int | None = None) -> TableRead:
        """This table as a step parameter default, as ``Table.read()`` (M2 holds)."""
        check_read_version(version)
        return TableRead(TableRef(self.name), version)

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


class RefreshInput(BaseModel):
    """What the host passes to one refresh run as its input."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    full: bool = False
    """Recompute every table, even those whose inputs did not change."""


def unchanged_reason(version: int) -> str:
    """Why a step shows "unchanged": its table keeps ``version``, read from the same inputs."""
    return f"unchanged: keeps version {version}, computed from the same input versions"


def failed_upstream_reason(table: str) -> str:
    """Why a table is skipped when ``table``, which it depends on, failed in this refresh."""
    return f"upstream table {table!r} failed; this table keeps its last version"


def plan_refresh(
    spec: DataflowSpec,
    latest: Mapping[str, int],
    recorded: Mapping[str, Mapping[str, int]],
    reads: Mapping[str, Mapping[str, int]],
    *,
    full: bool,
) -> dict[str, int]:
    """The tables a refresh leaves unchanged, each with the version it keeps.

    ``latest`` is each table's latest version (absent or 0 before its first commit),
    ``recorded`` the ``consumes`` of that version, ``reads`` the versions of tables
    outside the data flow each table reads in this refresh (its pins). A table is
    unchanged when every input table of the data flow is unchanged and its pins
    equal what its latest version consumed. A full refresh recomputes every table.
    """
    if full:
        return {}
    unchanged: dict[str, int] = {}
    for entry in spec.tables:  # dependency order: inputs are decided first
        version = latest.get(entry.name, 0)
        if version == 0 or any(name not in unchanged for name in entry.inputs):
            continue
        wanted = {**reads[entry.name], **{name: unchanged[name] for name in entry.inputs}}
        if dict(recorded[entry.name]) == wanted:
            unchanged[entry.name] = version
    return unchanged


class DataflowWorkflow(Workflow):
    """The graph of a data flow: one step per table. Only a refresh runs it.

    A step that fails leaves its table at its last version and skips the tables
    downstream of it; the other tables still refresh and the run ends failed.
    """

    dataflow_spec: DataflowSpec
    table_functions: tuple[TableFunction, ...]
    contains_failures = True

    def run(self, *args: object, **kwargs: object):  # type: ignore[override]
        """Run one refresh; only the host calls it, inside the refresh run's scope.

        Before the first step, it pins the version of every external input for the
        refresh run, so every step reads the same versions, then decides which
        tables are unchanged (``plan_refresh``). Its input is a ``RefreshInput``.
        Cost before the first step, per table: one catalog lookup and, unless the
        refresh is full, one read of its latest commit record; no data file is read.
        """
        refresh = RefreshInput.model_validate(kwargs.pop("input", None) or {})
        scope = require_table_scope()
        catalog = scope.catalog
        reads = {
            function.name: {
                read.table.name: catalog.hold(
                    scope.holder, scope.registered(read.table).id, scope.run_id, read.version
                )
                for read in function.table_reads
                if read.table.name not in function.inputs
            }
            for function in self.table_functions
        }
        latest: dict[str, int] = {}
        recorded: dict[str, dict[str, int]] = {}
        if not refresh.full:
            for entry in self.dataflow_spec.tables:
                try:
                    info = catalog.table(entry.name)
                except TableNotFoundError:
                    continue
                latest[entry.name] = info.latest_version
                if info.latest_version:
                    recorded[entry.name] = catalog.consumes_of(
                        info.table_id, info.latest_version
                    )
        unchanged = plan_refresh(self.dataflow_spec, latest, recorded, reads, full=refresh.full)
        by_name = {entry.name: entry.node_id for entry in self.dataflow_spec.tables}
        self._planned = {by_name[name]: unchanged_reason(v) for name, v in unchanged.items()}
        self._kept = {
            self.node_slugs[by_name[name]]: TableRead(TableRef(name), version)
            for name, version in unchanged.items()
        }
        self._table_of_slug = {
            self.node_slugs[entry.node_id]: entry.name for entry in self.dataflow_spec.tables
        }
        return super().run(*args, **kwargs)

    def planned_skips(self) -> Mapping[str, str]:
        return self._planned

    def failure_skip_reason(self, failed_slug: str) -> str:
        return failed_upstream_reason(self._table_of_slug[failed_slug])

    def stand_in_skipped(
        self, args: list[object], kwargs: dict[str, object]
    ) -> tuple[list[object], dict[str, object]]:
        def kept(value: object) -> object:
            return self._kept[value.upstream_slug] if isinstance(value, SkippedValue) else value

        return [kept(value) for value in args], {k: kept(v) for k, v in kwargs.items()}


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
            cron=self.schedule,  # the operator's scheduler triggers a refresh on it
        )
        workflow.dataflow_spec = _spec(self, capture.tables, context.graph)
        workflow.table_functions = tuple(capture.tables.values())
        for entry in workflow.dataflow_spec.tables:
            capture.tables[entry.node_id].inputs = entry.inputs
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


def commit_output(function: TableFunction, output: object) -> None:
    """Commit a refresh step's output as the next version of ``function``'s table.

    One ``replace`` commit: it retires every file of the latest version and records
    in ``consumes`` the version of each input it read (external inputs at the
    refresh's pins, tables of the data flow at their version from this refresh).
    """
    import pyarrow as pa

    from avalanche._frames import parquet_bytes, schema_digest, split_table
    from avalanche.runtime.context import get_current_run_context

    scope = require_table_scope()
    context = get_current_run_context()
    if context is None or context.node_id is None:
        raise TableScopeError("a data-flow table is committed from inside its refresh step")
    polars = sys.modules.get("polars")
    if function.schema is not None:
        schema = arrow_schema_of(function.schema)
    elif isinstance(output, (pa.Table, pa.RecordBatch)):
        schema = output.schema
    elif polars is not None and isinstance(output, polars.DataFrame):
        schema = output.to_arrow().schema
    elif isinstance(output, (list, tuple)) and output and isinstance(output[0], BaseModel):
        schema = arrow_schema_of(type(output[0]))
    else:
        raise TableSchemaError(
            f"table {function.name!r}: return a pl.DataFrame, pa.Table, pa.RecordBatch or "
            f"a non-empty list of models (or give a schema), not {type(output).__name__}"
        )
    data = conform(output, schema, function.name)
    delta_schema, storage = delta_layout(schema, function.name)
    layout = TableLayout(
        schema_digest(schema), columns_of(schema), encode_schema(schema), delta_schema
    )
    catalog = scope.catalog
    try:
        info = catalog.table(function.name)
        table_id, parent = info.table_id, info.latest_version
    except TableNotFoundError:
        registered = catalog.register(
            function.name,
            layout.schema_sha256,
            layout.columns,
            layout.arrow_schema,
            layout.delta_schema,
            append_only=False,
        )
        table_id, parent = registered.id, 0
    consumes = {
        read.table.name: catalog.hold(
            scope.holder, scope.registered(read.table).id, scope.run_id, read.version
        )
        for read in function.table_reads
        if read.table.name not in function.inputs
    }
    consumes.update({name: catalog.table(name).latest_version for name in function.inputs})
    identity = "\0".join((scope.run_id, context.node_id, table_id))
    writer_id = "w_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
    if catalog.writer_commits(table_id, writer_id):
        return  # this step's commit landed in an attempt whose reply was lost
    if not data.schema.equals(storage):
        data = data.cast(storage)
    files = []
    for part, piece in enumerate(split_table(data) if data.num_rows else ()):
        key = data_key(writer_id, 0, part)
        content = parquet_bytes(piece)
        catalog.put_data(table_id, key, content)
        files.append(
            CommitFile(
                key=key,
                bytes=len(content),
                rows=piece.num_rows,
                sha256=hashlib.sha256(content).hexdigest(),
            )
        )
    catalog.commit_replace(
        table_id,
        parent,
        files,
        consumes,
        CommitWriter(id=writer_id, run=scope.run_id, step=context.node_id, seq=0),
        layout,
    )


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
