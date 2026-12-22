"""Data flows: tables recomputed from other tables, declared with ``@table`` and ``@dataflow``.

Each ``@table`` function computes one named table from its inputs: other tables of
the same data flow (positional calls in the ``@dataflow`` body) and tables outside it
(``<Table>.read()`` parameter defaults). A data flow is discovered like a workflow;
its descriptor carries a ``DataflowSpec``; the operator runs each refresh.
"""

from __future__ import annotations

import hashlib
import inspect
import logging
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import update_wrapper, wraps
from typing import TYPE_CHECKING, Generic, Literal, TypeVar, get_args, get_origin, overload

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ._tables._errors import (
    AlreadyConsumedError,
    ParentMovedError,
    TableNotFoundError,
    TableSchemaError,
    TableScopeError,
)
from ._tables._models import (
    TABLE_NAME_PATTERN,
    CommitFile,
    CommitWriter,
    TableLayout,
    check_table_name,
    data_key,
)
from ._tables._position import InputDone, SourceValue, StreamPosition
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
from .integrations.core import (
    NOT_GIVEN,
    Integration,
    step_integrations,
    with_integrations,
)
from .machine_spec import _valid_reaction_cron
from .mapping import HARD_CAP, AcceptedItemError
from .policies import StepPolicy
from .skips import SkippedValue
from .step_interface import (
    decoration_namespace,
    resolve_step_signature,
    step_interface_for_function,
)

if TYPE_CHECKING:
    import pyarrow as pa

    from ._tables._host import TableCatalog

logger = logging.getLogger(__name__)

type TableKind = Literal["table", "streaming_table"]


class DataflowDefinitionError(ValueError):
    """A data flow or one of its tables is declared in a way that cannot run."""


class NotAppendOnlyError(DataflowDefinitionError):
    """A streaming table reads new commits of a table that is not append-only."""


class StreamingUnitsFailed(RuntimeError):  # noqa: N818 - names the failed input commits
    """Some input commits of one mapped child failed; the others committed."""


class UnitsQuarantined(AcceptedItemError):  # noqa: N818 - names the quarantined commits
    """Input commits of one mapped child failed their last attempt and were quarantined."""


QUARANTINE_AFTER = 5
"""An input commit whose attempt this many fails is quarantined, not retried."""


T = TypeVar("T")
P = TypeVar("P", bound=BaseModel)

_TABLE_BODY: ContextVar[str | None] = ContextVar("avalanche_table_body", default=None)
"""The ``@table`` whose body runs in this context; agent calls are refused there."""


def refuse_agent_in_table(step_name: str) -> None:
    """Raise when an agent is called from inside an ``@table`` body (ruling 16)."""
    table_name = _TABLE_BODY.get()
    if table_name is not None:
        raise DataflowDefinitionError(
            f"table {table_name!r} called agent {step_name!r}: a recomputed @table cannot "
            "call agents; put agent work in an @streaming_table, which runs it once per "
            "input commit"
        )


@dataclass(frozen=True)
class Position(Generic[P]):  # noqa: UP046 - read by get_origin at decoration
    """A source streaming table's last committed position, or ``P()`` before its first."""

    value: P


class Batch(Generic[P]):  # noqa: UP046 - mirrors Position
    """One batch a source yields: its rows commit as one append carrying ``position``."""

    def __init__(self, rows: object, *, position: P) -> None:
        if not isinstance(position, BaseModel):
            raise TypeError("ava.Batch position must be a pydantic model instance")
        self.rows = rows
        self.position = position


@dataclass(frozen=True)
class NewCommit(Generic[T]):  # noqa: UP046 - read by get_origin at decoration
    """One input commit a streaming table processes: its id, version and added rows."""

    commit_id: str
    """``<input table id>/<version>``, stable across attempts: the idempotency key."""
    table: str
    version: int
    attempt: int
    rows: T


MAX_COMMITS_PER_REFRESH = HARD_CAP * HARD_CAP
"""One refresh processes at most this many pending commits; a follow-up does the rest."""


def pending_versions(done: InputDone, latest: int) -> list[int]:
    """Input versions ``1..latest`` neither done nor quarantined, capped per refresh."""
    skip = set(done.also) | set(done.quarantined)
    pending: list[int] = []
    for version in range(done.through + 1, latest + 1):
        if version not in skip:
            pending.append(version)
            if len(pending) == MAX_COMMITS_PER_REFRESH:
                break
    return pending


def group_pending(pending: list[int]) -> list[list[int]]:
    """One commit per item up to 64; past 64, 64 consecutive groups within one in size."""
    if len(pending) <= HARD_CAP:
        return [[version] for version in pending]
    size, extra = divmod(len(pending), HARD_CAP)
    groups, start = [], 0
    for index in range(HARD_CAP):
        end = start + size + (index < extra)
        groups.append(pending[start:end])
        start = end
    return groups


def group_label(input_id: str, group: list[int]) -> str:
    first, last = group[0], group[-1]
    return f"{input_id}/{first}" if first == last else f"{input_id}/{first}..{last}"


class DataflowNotFoundError(LookupError):
    """No data flow has the given name."""


class DataflowError(RuntimeError):
    """A data-flow operation is refused in the data flow's current state."""


class FullRefreshRefusedError(DataflowError):
    """A full refresh of a data flow with streaming tables was asked without ``force``."""


class RefreshRunningError(DataflowError):
    """The operation needs the data flow idle, and a refresh is running."""


def refuse_unforced_full(spec: DataflowSpec, *, full: bool, force: bool) -> None:
    """Refuse a full refresh that would reprocess streaming tables unless forced.

    A forced one resets every streaming table and calls its code (agents, vendors)
    again for every input commit, so it must be asked for explicitly.
    """
    streaming = [e.name for e in spec.tables if e.kind == "streaming_table"]
    if full and streaming and not force:
        raise FullRefreshRefusedError(
            f"full_refresh_refused: a full refresh of {spec.name!r} resets the streaming "
            f"tables {streaming} and reprocesses every input commit (agent and vendor "
            "calls repeat); ask again with --full --force"
        )


def reset_position(
    table_name: str, current: StreamPosition | None, input_id: str | None, through: int | None
) -> StreamPosition:
    """The position a ``reset`` commits; one rule for both hosts.

    ``through=None`` (a forced full refresh): empty, so every input commit is
    pending again. ``through=N`` (a reader only): ``through=N`` on ``input_id``,
    nothing above it done, the quarantined versions up to N kept.
    """
    if through is None:
        return StreamPosition(value={})
    value = StreamPosition.of(None).value if current is None else current.value
    if input_id is None or isinstance(value, SourceValue):
        raise DataflowDefinitionError(
            f"{table_name!r} is a source: only a reader resets to an input version"
        )
    done = value.get(input_id, InputDone())
    kept = tuple(v for v in done.quarantined if v <= through)
    done = InputDone(through=through, quarantined=kept)
    return StreamPosition(value={**value, input_id: done})


def reset_streaming_table(
    catalog: TableCatalog,
    table_name: str,
    input_id: str | None,
    through: int | None,
    writer: CommitWriter,
) -> int | None:
    """Commit one ``reset`` of a streaming table; the new version, or ``None`` if empty.

    ``through=None`` (a forced full refresh): an empty position and every live file
    retired, so every input commit is pending again. ``through=N`` (reset to a
    version, a reader only): position ``through=N``, nothing above it done, the
    quarantined versions up to N kept; later output rows stay (append-only).
    Unit records above the reset point are deleted in the same commit.
    """
    try:
        info = catalog.table(table_name)
    except TableNotFoundError:
        return None
    while True:
        parent = catalog.table(table_name).latest_version
        if parent == 0:
            return None
        current = None if through is None else catalog.position_of(info.table_id, parent)
        position = reset_position(table_name, current, input_id, through)
        above = None if through is None or input_id is None else (input_id, through)
        try:
            return catalog.commit_reset(
                info.table_id,
                parent,
                position.as_record(),
                writer,
                retire_all=through is None,
                above=above,
            ).version
        except ParentMovedError:
            continue


class DataflowTableSpec(BaseModel):
    """One table a data flow writes, and the tables it reads."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(pattern=TABLE_NAME_PATTERN)
    kind: TableKind = "table"
    node_id: str
    inputs: tuple[str, ...] = ()
    external_inputs: tuple[str, ...] = ()
    reads_commits: str | None = None
    """A streaming table: the append-only table whose new commits it processes."""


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
        parallel: int = 1,
        connections: Sequence[Integration] = NOT_GIVEN,
        integrations: Sequence[Integration] = NOT_GIVEN,
        namespace: dict[str, object] | None = None,
    ) -> None:
        label = getattr(fn, "__name__", repr(fn))
        if isinstance(fn, Node) or hasattr(fn, "__agent_step__"):
            raise DataflowDefinitionError(
                f"@table {label!r}: a table is a plain function; agent, integration "
                "and other step nodes cannot compute a table"
            )
        if kind == "table" and (
            inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn)
        ):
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
        self.positional_inputs: tuple[tuple[str, TableKind], ...] = ()  # set by __call__
        self.parallel = parallel
        self.source = False
        if kind == "streaming_table":
            declared = step_integrations(
                "ava.streaming_table", integrations, agent=False, connections=connections
            )
            self._streaming(fn, signature, label, namespace, declared)
            return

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
            # A streaming input arrives as its children's outputs: read the table.
            args = tuple(
                TableRead(TableRef(self.positional_inputs[i][0]), None)
                if i < len(self.positional_inputs)
                and self.positional_inputs[i][1] == "streaming_table"
                else value
                for i, value in enumerate(args)
            )
            args = tuple(
                value.load(positional[index]) if isinstance(value, TableRead) else value
                for index, value in enumerate(args)
            )
            kwargs = {
                name: value.load(annotations[name]) if isinstance(value, TableRead) else value
                for name, value in kwargs.items()
            }
            token = _TABLE_BODY.set(self.name)
            try:
                output = fn(*args, **kwargs)
            finally:
                _TABLE_BODY.reset(token)
            commit_output(self, output)
            return output

        self.node = Node(
            refresh_step,
            NodeType.STEP,
            step_interface=step_interface_for_function(fn, namespace),
        )

    def _streaming(
        self,
        fn: Callable[..., object],
        signature: inspect.Signature,
        label: str,
        namespace: dict[str, object] | None,
        declared: tuple[Integration, ...],
    ) -> None:
        if type(self.parallel) is not int or not 1 <= self.parallel <= HARD_CAP:
            raise DataflowDefinitionError(
                f"@streaming_table {label!r}: parallel must be between 1 and {HARD_CAP}"
            )
        readers = [
            p for p in signature.parameters.values() if get_origin(p.annotation) is NewCommit
        ]
        positions = [
            p for p in signature.parameters.values() if get_origin(p.annotation) is Position
        ]
        self.other_reads = {
            p.name: (p.default, p.annotation)
            for p in signature.parameters.values()
            if isinstance(p.default, TableRead) and p not in readers
        }
        if not readers:
            self._source(fn, label, namespace, positions, declared)
            return
        if inspect.isgeneratorfunction(fn) or positions:
            raise DataflowDefinitionError(
                f"@streaming_table {label!r}: a reader returns one output per input commit; "
                "only a source (no ava.NewCommit parameter) takes ava.Position and yields"
            )
        if len(readers) != 1 or not isinstance(readers[0].default, TableRead):
            raise DataflowDefinitionError(
                f"@streaming_table {label!r}: give exactly one parameter annotated "
                "ava.NewCommit[T] whose default is a table's .read()"
            )
        (reader,) = readers
        self.commit_param = reader.name
        self.commit_read: TableRead = reader.default
        (self.commit_type,) = get_args(reader.annotation) or (object,)

        def units(group: list[int]) -> None:
            run_units(self, group)

        self._step_node(units, fn, label, namespace, declared)

    def _source(
        self,
        fn: Callable[..., object],
        label: str,
        namespace: dict[str, object] | None,
        positions: list[inspect.Parameter],
        declared: tuple[Integration, ...],
    ) -> None:
        position_types = [get_args(p.annotation) for p in positions]
        if (
            len(positions) != 1
            or len(position_types[0]) != 1
            or not (
                isinstance(position_types[0][0], type)
                and issubclass(position_types[0][0], BaseModel)
            )
            or not inspect.isgeneratorfunction(fn)
        ):
            raise DataflowDefinitionError(
                f"@streaming_table {label!r}: give one parameter annotated ava.NewCommit[T] "
                "(a reader), or make it a generator with one ava.Position[P] parameter, P a "
                "pydantic model, yielding ava.Batch (a source)"
            )
        self.source = True
        self.position_param = positions[0].name
        (self.position_type,) = position_types[0]

        def source() -> None:
            run_source(self)

        self._step_node(source, fn, label, namespace, declared)

    def _step_node(
        self,
        step: Callable[..., None],
        fn: Callable[..., object],
        label: str,
        namespace: dict[str, object] | None,
        declared: tuple[Integration, ...],
    ) -> None:
        step.__name__ = step.__qualname__ = label
        step.__module__ = fn.__module__
        step.__doc__ = fn.__doc__
        interface = step_interface_for_function(step, namespace)
        self.node = Node(
            with_integrations(step, label, declared) if declared else step,
            NodeType.STEP,
            step_interface=interface,
            policy=StepPolicy(retries=0),  # retries happen in follow-up refreshes
            integrations=declared,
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
        self.positional_inputs = tuple(
            (capture.tables[v.future_id].name, capture.tables[v.future_id].kind)
            for v in upstream
        )
        if self.kind == "streaming_table" and upstream:
            raise DataflowDefinitionError(
                f"streaming table {self.name!r} reads its input through ava.NewCommit"
            )
        if self.kind == "streaming_table" and not self.source:
            # The refresh fills the items, labels and length at its start (prepare).
            future = self.node.map([], max_items=HARD_CAP, fail_fast=False)
            future.map_spec = future.map_spec.model_copy(update={"max_parallel": self.parallel})
        else:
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


def streaming_table(
    fn: Callable[..., object] | None = None,
    /,
    *,
    name: str | None = None,
    schema: TableSchema | None = None,
    parallel: int = 1,
    connections: Sequence[Integration] = NOT_GIVEN,
    integrations: Sequence[Integration] = NOT_GIVEN,
) -> TableFunction | Callable[[Callable[..., object]], TableFunction]:
    """Declare an append-only table a data flow extends at each refresh.

    A reader (one ``ava.NewCommit[T]`` parameter) appends one commit per new commit
    of its append-only input, up to ``parallel`` at once. A source (a generator with
    one ``ava.Position[P]`` parameter) yields ``ava.Batch`` from its last position.
    ``connections=`` lists the Connectors its body calls; only streaming tables
    may declare them. ``integrations=`` is its older name.
    """
    namespace = decoration_namespace()

    def decorator(f: Callable[..., object]) -> TableFunction:
        return TableFunction(
            f,
            name=name,
            schema=schema,
            kind="streaming_table",
            parallel=parallel,
            connections=connections,
            integrations=integrations,
            namespace=namespace,
        )

    return decorator(fn) if fn is not None else decorator


class StreamItems(BaseModel):
    """One reader streaming table's mapped items in a refresh: a group per child."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    groups: tuple[tuple[int, ...], ...] = Field(max_length=HARD_CAP)
    labels: tuple[str, ...] = Field(max_length=HARD_CAP)

    @model_validator(mode="after")
    def _one_label_per_group(self) -> StreamItems:
        if len(self.labels) != len(self.groups):
            raise ValueError("a streaming table's items need one label per group")
        return self


class RefreshInput(BaseModel):
    """What the host passes to one refresh run as its input."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    full: bool = False
    """Recompute every table, even those whose inputs did not change."""
    force: bool = False
    """Allow a full refresh to reset and reprocess the streaming tables."""
    streams: dict[str, StreamItems] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    """Each reader streaming table's mapped items, planned by a host that needs them
    when it creates the refresh run (Delta); empty on the local operator, which plans
    in the run. Omitted when empty, so other refresh inputs are unchanged."""


def plan_stream(
    name: str, position: StreamPosition | None, input_id: str, pinned: int
) -> StreamItems:
    """A reader streaming table's mapped items: its pending input commits, grouped.

    ``position`` is the table's latest commit's (``None`` before its first) and
    ``pinned`` the input version the refresh holds. One rule for both hosts.
    """
    if position is not None and isinstance(position.value, SourceValue):
        raise DataflowDefinitionError(f"{name!r} holds a source position")
    done = InputDone() if position is None else position.value.get(input_id, InputDone())
    groups = group_pending(pending_versions(done, pinned))
    return StreamItems(
        groups=tuple(map(tuple, groups)),
        labels=tuple(group_label(input_id, g) for g in groups),
    )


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
    streaming: Mapping[str, bool] | None = None,
) -> dict[str, int]:
    """The tables a refresh leaves unchanged, each with the version it keeps.

    ``latest`` is each table's latest version (absent or 0 before its first commit),
    ``recorded`` the ``consumes`` of that version, ``reads`` the versions of tables
    outside the data flow each table reads in this refresh (its pins). A table is
    unchanged when every input table of the data flow is unchanged and its pins
    equal what its latest version consumed. A streaming table is unchanged when
    ``streaming`` says it has no pending input commit. A full refresh recomputes
    every table.
    """
    if full:
        return {}
    unchanged: dict[str, int] = {}
    for entry in spec.tables:  # dependency order: inputs are decided first
        version = latest.get(entry.name, 0)
        if version == 0 or any(name not in unchanged for name in entry.inputs):
            continue
        if entry.kind == "streaming_table":
            if streaming is not None and not streaming[entry.name]:
                unchanged[entry.name] = version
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

    _prepared = False

    def run(self, *args: object, **kwargs: object):  # type: ignore[override]
        """Run one refresh; only the host calls it, inside the refresh run's scope."""
        if not self._prepared:
            self.prepare(kwargs.get("input"))
        kwargs.pop("input", None)
        return super().run(*args, **kwargs)

    def prepare(self, input_value: object) -> None:
        """Plan the refresh before the run publishes its topology.

        Before the first step, it pins the version of every external input for the
        refresh run, so every step reads the same versions, then decides which
        tables are unchanged (``plan_refresh``). Its input is a ``RefreshInput``.
        Cost before the first step, per table: one catalog lookup and, unless the
        refresh is full, one read of its latest commit record; no data file is read.
        """
        refresh = RefreshInput.model_validate(input_value or {})
        refuse_unforced_full(self.dataflow_spec, full=refresh.full, force=refresh.force)
        scope = require_table_scope()
        catalog = scope.catalog
        if refresh.full:
            self._reset_streaming()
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
        streaming = self._plan_streaming()
        unchanged = plan_refresh(
            self.dataflow_spec, latest, recorded, reads, full=refresh.full, streaming=streaming
        )
        by_name = {entry.name: entry.node_id for entry in self.dataflow_spec.tables}
        self._planned = {
            by_name[name]: unchanged_reason(v)
            for name, v in unchanged.items()
            if name not in streaming  # a mapped step with no pending commit has no item
        }
        self._kept = {
            self.node_slugs[by_name[name]]: TableRead(TableRef(name), version)
            for name, version in unchanged.items()
        }
        self._table_of_slug = {
            self.node_slugs[entry.node_id]: entry.name for entry in self.dataflow_spec.tables
        }
        self._prepared = True

    def _reset_streaming(self) -> None:
        """A forced full refresh: one ``reset`` per streaming table, retiring its files.

        Committed before planning, so the plan finds every input commit pending.
        Cost per streaming table: one table lookup and one commit.
        """
        scope = require_table_scope()
        for function in self.table_functions:
            if function.kind != "streaming_table":
                continue
            writer = CommitWriter(
                id=_writer_id(scope.run_id, function.name, "full_reset"),
                run=scope.run_id,
                step="full_reset",
                seq=0,
            )
            input_id = (
                None if function.source else scope.registered(function.commit_read.table).id
            )
            reset_streaming_table(scope.catalog, function.name, input_id, None, writer)

    def _plan_streaming(self) -> dict[str, bool]:
        """Fill each streaming table's mapped step: its pending input commits, grouped.

        Cost per streaming table: one hold on its input and one read of its own
        latest commit record (the position); the pending list is computed.
        """
        scope = require_table_scope()
        catalog = scope.catalog
        has_pending: dict[str, bool] = {}
        for function in self.table_functions:
            if function.kind != "streaming_table":
                continue
            if function.source:
                has_pending[function.name] = True  # a source runs at every refresh
                continue
            input_id = scope.registered(function.commit_read.table).id
            pinned = catalog.hold(
                scope.holder, input_id, scope.run_id, function.commit_read.version
            )
            try:
                info = catalog.table(function.name)
                position = (
                    catalog.position_of(info.table_id, info.latest_version)
                    if info.latest_version
                    else None
                )
            except TableNotFoundError:
                position = None
            items = plan_stream(function.name, position, input_id, pinned)
            has_pending[function.name] = bool(items.groups)
            self.fill_stream(function.name, items)
        return has_pending

    def fill_stream(self, name: str, items: StreamItems) -> None:
        """Give streaming table ``name``'s mapped step its items: one group per child.

        The local operator fills it from its own plan; a Delta step fills it from the
        items its refresh run was created with (``RefreshInput.streams``).
        """
        (node_id,) = (e.node_id for e in self.dataflow_spec.tables if e.name == name)
        future = self.nodes[node_id]
        future.args = ([list(group) for group in items.groups],)
        future.map_spec = future.map_spec.model_copy(
            update={"max_items": len(items.groups), "item_labels": items.labels}
        )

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
    written = {t.name: t.kind for t in tables.values()}
    for t in tables.values():
        if (
            t.kind == "streaming_table"
            and not t.source
            and written.get(t.commit_read.table.name) == "table"
        ):
            raise NotAppendOnlyError(
                f"streaming table {t.name!r}: streaming tables read append-only inputs; "
                f"{t.commit_read.table.name!r} is a data-flow @table, replaced on refresh"
            )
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
            reads_commits=by_name[name][1].commit_read.table.name
            if by_name[name][1].kind == "streaming_table" and not by_name[name][1].source
            else None,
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


def _conformed(function: TableFunction, output: object) -> tuple[pa.Table, TableLayout]:
    """``output`` in the table's storage schema, and the layout it registers with."""
    import pyarrow as pa

    from avalanche._frames import schema_digest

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
    return (data if data.schema.equals(storage) else data.cast(storage)), layout


def _table_head(function: TableFunction, layout: TableLayout) -> tuple[str, int]:
    """The table's id and latest version, registering it at version 0 when new."""
    catalog = require_table_scope().catalog
    try:
        info = catalog.table(function.name)
        return info.table_id, info.latest_version
    except TableNotFoundError:
        registered = catalog.register(
            function.name,
            layout.schema_sha256,
            layout.columns,
            layout.arrow_schema,
            layout.delta_schema,
            append_only=function.kind == "streaming_table",
        )
        return registered.id, 0


def _writer_id(*identity: str) -> str:
    return "w_" + hashlib.sha256("\0".join(identity).encode("utf-8")).hexdigest()[:32]


def _store_files(table_id: str, writer_id: str, data: pa.Table) -> list[CommitFile]:
    from avalanche._frames import parquet_bytes, split_table

    catalog = require_table_scope().catalog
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
    return files


def _step_id() -> str:
    from avalanche.runtime.context import get_current_run_context

    context = get_current_run_context()
    if context is None or context.node_id is None:
        raise TableScopeError("a data-flow table is committed from inside its refresh step")
    return context.node_id


def commit_output(function: TableFunction, output: object) -> None:
    """Commit a refresh step's output as the next version of ``function``'s table.

    One ``replace`` commit: it retires every file of the latest version and records
    in ``consumes`` the version of each input it read (external inputs at the
    refresh's pins, tables of the data flow at their version from this refresh).
    """
    scope = require_table_scope()
    step = _step_id()
    data, layout = _conformed(function, output)
    catalog = scope.catalog
    table_id, parent = _table_head(function, layout)
    consumes = {
        read.table.name: catalog.hold(
            scope.holder, scope.registered(read.table).id, scope.run_id, read.version
        )
        for read in function.table_reads
        if read.table.name not in function.inputs
    }
    consumes.update({name: catalog.table(name).latest_version for name in function.inputs})
    writer_id = _writer_id(scope.run_id, step, table_id)
    if catalog.writer_commits(table_id, writer_id):
        return  # this step's commit landed in an attempt whose reply was lost
    catalog.commit_replace(
        table_id,
        parent,
        _store_files(table_id, writer_id, data),
        consumes,
        CommitWriter(id=writer_id, run=scope.run_id, step=step, seq=0),
        layout,
    )


def run_units(function: TableFunction, group: list[int]) -> None:
    """One mapped child of a streaming table: each input commit of ``group`` in order.

    Each commit is one ``append`` unit committed separately (at most once per input
    commit: a commit already in the position is done, not redone). A failing commit
    does not stop the rest of the group; the child fails at the end naming them.
    """
    scope = require_table_scope()
    catalog = scope.catalog
    step = _step_id()
    read = function.commit_read
    input_id = scope.registered(read.table).id
    others = {name: r.load(kind) for name, (r, kind) in function.other_reads.items()}
    failed: list[str] = []
    quarantined: list[str] = []
    for version in group:
        commit_id = f"{input_id}/{version}"
        attempt = catalog.unit_started(function.name, commit_id, scope.run_id)
        rows = catalog.read_added(input_id, version, function.commit_type)
        new = NewCommit(commit_id, read.table.name, version, attempt, rows)
        try:
            output = function.__wrapped__(**others, **{function.commit_param: new})
            data, layout = _conformed(function, output)
            table_id, parent = _table_head(function, layout)
            writer_id = _writer_id(scope.run_id, table_id, commit_id)
            writer = CommitWriter(
                id=writer_id, run=scope.run_id, step=step, unit=commit_id, seq=0
            )
            files = _store_files(table_id, writer_id, data)
            catalog.commit_unit(table_id, parent, files, {input_id: version}, None, writer)
        except AlreadyConsumedError:
            continue  # another unit committed this input commit first
        except Exception as exc:  # recorded per commit; the child fails after the group
            logger.warning(
                "%s %s attempt %d failed: %r", function.name, commit_id, attempt, exc
            )
            outcome = f"{commit_id}: {type(exc).__name__}: {exc}"
            if attempt >= QUARANTINE_AFTER and _quarantine(function, input_id, version, step):
                # The commit is the truth: the record follows it.
                catalog.unit_ended(function.name, commit_id, "quarantined", exc)
                quarantined.append(outcome)
            else:
                catalog.unit_ended(function.name, commit_id, "failed", exc)
                failed.append(outcome)
    if failed:
        raise StreamingUnitsFailed(f"{function.name}: {len(failed)} commit(s) failed: {failed}")
    if quarantined:
        raise UnitsQuarantined(f"{function.name}: quarantined after attempt 5: {quarantined}")


def _quarantine(function: TableFunction, input_id: str, version: int, step: str) -> bool:
    """Commit ``quarantine`` adding input ``version`` to the table's position.

    ``False`` while the table has no version yet (nothing to carry the position):
    the unit stays failed and the next refresh tries it again.
    """
    scope = require_table_scope()
    catalog = scope.catalog
    try:
        table_id = catalog.table(function.name).table_id
    except TableNotFoundError:
        return False
    commit_id = f"{input_id}/{version}"
    writer = CommitWriter(
        id=_writer_id(scope.run_id, table_id, commit_id, "quarantine"),
        run=scope.run_id,
        step=step,
        unit=commit_id,
        seq=0,
    )
    while True:
        parent = catalog.table(function.name).latest_version
        position = catalog.position_of(table_id, parent)
        if isinstance(position.value, SourceValue):
            raise DataflowDefinitionError(f"{function.name!r} holds a source position")
        done = position.value.get(input_id, InputDone())
        held = done.model_copy(
            update={"quarantined": tuple(sorted({*done.quarantined, version}))}
        )
        after = position.model_copy(update={"value": {**position.value, input_id: held}})
        try:
            catalog.commit_control(table_id, parent, "quarantine", after.as_record(), writer)
            return True
        except ParentMovedError:
            continue  # a sibling unit committed meanwhile: rebase onto it


def run_source(function: TableFunction) -> None:
    """A source streaming table's step: one ``append`` commit per yielded batch.

    The generator starts from the position of the table's latest commit (``P()``
    before its first); each batch's commit carries the batch's position, so a
    restart resumes after the last committed batch.
    """
    scope = require_table_scope()
    catalog = scope.catalog
    step = _step_id()
    value = function.position_type()
    try:
        info = catalog.table(function.name)
        if info.latest_version:
            stored = catalog.position_of(info.table_id, info.latest_version).value
            if not isinstance(stored, SourceValue):
                raise DataflowDefinitionError(f"{function.name!r} holds a reader position")
            value = function.position_type.model_validate(stored.source)
    except TableNotFoundError:
        pass
    others = {name: r.load(kind) for name, (r, kind) in function.other_reads.items()}
    batches = function.__wrapped__(**others, **{function.position_param: Position(value)})
    for index, batch in enumerate(batches):
        if not isinstance(batch, Batch) or not isinstance(
            batch.position, function.position_type
        ):
            raise TypeError(
                f"source {function.name!r}: yield ava.Batch(rows, position="
                f"{function.position_type.__name__}(...))"
            )
        data, layout = _conformed(function, batch.rows)
        table_id, parent = _table_head(function, layout)
        writer_id = _writer_id(scope.run_id, step, table_id, str(index))
        position = StreamPosition(
            value=SourceValue(source=batch.position.model_dump(mode="json"))
        )
        catalog.commit_unit(
            table_id,
            parent,
            _store_files(table_id, writer_id, data),
            {},
            position.as_record(),
            CommitWriter(id=writer_id, run=scope.run_id, step=step, seq=0),
        )


def check_table_owners(specs: Iterable[DataflowSpec]) -> None:
    """Raise when one table is computed by two data flows, or a streaming table reads
    the new commits of another data flow's ``@table`` (not append-only)."""
    specs = tuple(specs)
    owners: dict[str, str] = {}
    replaced = {e.name for spec in specs for e in spec.tables if e.kind == "table"}
    for spec in specs:
        for entry in spec.tables:
            if entry.reads_commits in replaced:
                raise NotAppendOnlyError(
                    f"streaming table {entry.name!r}: streaming tables read append-only "
                    f"inputs; {entry.reads_commits!r} is a data-flow @table"
                )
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
