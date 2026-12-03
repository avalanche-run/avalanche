"""``Table``: a named table steps append to, write in blocks and read at exact versions."""

from __future__ import annotations

import hashlib
import inspect
import sys
from collections.abc import Callable
from functools import cached_property, wraps
from types import TracebackType
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from avalanche.types import ParamContext, ParameterProvider

from ._errors import (
    TableOwnedError,
    TableSchemaError,
    TableScopeError,
    TableWriterResumeError,
)
from ._host import TableCatalog
from ._models import (
    CommitFile,
    CommitWriter,
    RegisteredTable,
    TableVersion,
    WriterCommit,
    check_table_name,
    data_key,
)
from ._schema import TableRows, TableSchema, arrow_schema_of, conform, delta_layout
from ._scope import TableScope, require_table_scope

if TYPE_CHECKING:
    import pyarrow as pa


class Table:
    """A named table: Parquet data files plus a Delta Lake log, one entry per version.

    Declare it once at module level and use it from steps::

        events = ava.Table("exports.events", schema=Event)

        @ava.step
        def export(rows: pl.DataFrame, *, dest=events) -> ava.TableVersion:
            return dest.append(rows)

        @ava.step
        def count(ev: pl.LazyFrame = events.read()) -> int:
            return ev.select(pl.len()).collect().item()

    Many runs may append at once; each commit is the next version. A run (and
    its reruns) reads the version it first read.
    """

    def __init__(self, name: str, *, schema: TableSchema) -> None:
        self.name = check_table_name(name)
        if not _is_schema(schema):
            raise TableSchemaError(
                f"table {name!r}: schema must be a pydantic model class, a dataframely "
                f"Schema class or a pyarrow.Schema, not {schema!r}"
            )
        self._schema = schema
        # A schema Delta Lake tables cannot hold is refused here, at declaration.
        self.delta_schema, self.storage_schema = delta_layout(self.arrow_schema, self.name)

    @cached_property
    def arrow_schema(self) -> pa.Schema:
        """The declared schema, as Arrow: the types reads return."""
        return arrow_schema_of(self._schema)

    @cached_property
    def schema_sha256(self) -> str:
        from avalanche._frames import schema_digest

        return schema_digest(self.arrow_schema)

    def append(self, rows: TableRows) -> TableVersion:
        """Commit ``rows`` as the table's next version and return it.

        A rerun replaying a step that already appended returns that version and
        writes nothing.
        """
        writer = TableWriter(self, None)
        with writer:
            if writer.resumed_seq is None:
                writer.write(rows)
        version = writer.version
        if version is None:
            raise RuntimeError("an append always commits a version")
        return version

    def writer(self, *, commit_every: int) -> TableWriter:
        """A writer that commits every ``commit_every`` rows, for long steps."""
        if (
            isinstance(commit_every, bool)
            or not isinstance(commit_every, int)
            or commit_every < 1
        ):
            raise ValueError("commit_every must be a positive number of rows")
        return TableWriter(self, commit_every)

    def read(self, *, version: int | None = None) -> TableRead:
        """This table as a step parameter default: the held version, or exactly ``version``."""
        check_read_version(version)
        return TableRead(self, version)

    def __repr__(self) -> str:
        return f"Table({self.name!r})"


class TableWriter:
    """Commits rows in blocks of ``commit_every``: seq 0, 1, 2, ...

    Use it in a ``with`` block inside a step. A clean exit commits the remainder;
    an exception discards rows not yet committed. The same writer in a later
    attempt (a rerun after a killed worker) skips the seqs already committed:
    rows fed from the start are dropped until ``resumed_rows``, or call
    ``resume()`` first and feed from there.
    """

    def __init__(self, table: Table, commit_every: int | None) -> None:
        self.table = table
        self.commit_every = commit_every
        self.writer_id = ""
        self.resumed_seq: int | None = None
        self.resumed_rows = 0
        self._open = False
        self._version: TableVersion | None = None
        self._next_seq = 0
        self._offset = 0
        self._buffer: list[pa.Table] = []
        self._buffered = 0
        self._scope: TableScope | None = None
        self._registered: RegisteredTable | None = None
        self._step = ""

    @property
    def version(self) -> TableVersion | None:
        """The last version this writer committed (in this or an earlier attempt)."""
        return self._version

    def __enter__(self) -> TableWriter:
        from avalanche.runtime.context import get_current_run_context, next_invocation_ordinal

        scope = require_table_scope()
        context = get_current_run_context()
        if context is None or context.node_id is None:
            raise TableScopeError("tables are written from inside a step")
        owner = scope.owners.get(self.table.name)
        if owner is not None:
            raise TableOwnedError(self.table.name, owner)
        registered = scope.registered(self.table)
        ordinal = next_invocation_ordinal(f"table-writer:{registered.id}")
        self.writer_id = _writer_id(scope, context.node_id, registered.id, ordinal)
        committed = scope.catalog.writer_commits(registered.id, self.writer_id)
        _check_resume(committed, self.commit_every, self.table.name)
        if committed:
            self.resumed_seq = committed[-1].seq
            self.resumed_rows = sum(commit.rows for commit in committed)
            self._version = scope.catalog.version_of(registered.id, committed[-1].version)
        self._next_seq = len(committed)
        self._scope = scope
        self._registered = registered
        self._step = context.node_id
        self._open = True
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._open = False
        if exc_type is not None:
            self._buffer.clear()
            self._buffered = 0
            return
        single = self.commit_every is None
        if self._buffered or (single and self._next_seq == 0):
            self._commit(self._take(self._buffered))

    def resume(self) -> int:
        """Skip the rows earlier attempts committed; returns the row offset to feed from."""
        self._require_open()
        if self._offset:
            raise RuntimeError("call resume() before the first write")
        self._offset = self.resumed_rows
        return self.resumed_rows

    def write(self, rows: TableRows) -> None:
        """Add rows; each full block of ``commit_every`` rows is committed at once."""
        self._require_open()
        data = conform(rows, self.table.arrow_schema, self.table.name)
        if self._offset < self.resumed_rows:
            skipped = min(self.resumed_rows - self._offset, data.num_rows)
            data = data.slice(skipped)
            self._offset += skipped
        if data.num_rows == 0:
            return
        self._offset += data.num_rows
        self._buffer.append(data)
        self._buffered += data.num_rows
        if self.commit_every is None:
            return
        while self._buffered >= self.commit_every:
            self._commit(self._take(self.commit_every))

    def _require_open(self) -> None:
        if not self._open:
            raise RuntimeError("use the table writer in a `with` block inside a step")

    def _take(self, rows: int) -> pa.Table:
        import pyarrow as pa

        if not self._buffer:
            return self.table.arrow_schema.empty_table()
        data = pa.concat_tables(self._buffer) if len(self._buffer) > 1 else self._buffer[0]
        rest = data.slice(rows)
        self._buffer = [rest] if rest.num_rows else []
        self._buffered = rest.num_rows
        return data.slice(0, rows)

    def _commit(self, data: pa.Table) -> None:
        from avalanche._frames import split_table

        scope, registered = self._scope, self._registered
        if scope is None or registered is None:
            raise RuntimeError("the table writer was not entered")
        seq = self._next_seq
        files: list[CommitFile] = []
        if data.num_rows:
            if not data.schema.equals(self.table.storage_schema):
                # Widened losslessly to types Delta readers know (e.g. uint8 as int16).
                data = data.cast(self.table.storage_schema)
            for part, piece in enumerate(split_table(data)):
                key = data_key(self.writer_id, seq, part)
                files.append(_write_data_file(scope.catalog, registered.id, key, piece))
        self._version = scope.catalog.commit_append(
            registered.id,
            files,
            CommitWriter(id=self.writer_id, run=scope.run_id, step=self._step, seq=seq),
        )
        self._next_seq += 1


class TableRef:
    """A data-flow table read by name; each version carries its own schema.

    ``TableFunction.read()`` reads through it: the data flow, not the reader,
    decides the schema, and it may change from one ``replace`` to the next.
    """

    schema_sha256: None = None

    def __init__(self, name: str) -> None:
        self.name = check_table_name(name)

    def __repr__(self) -> str:
        return f"TableRef({self.name!r})"


def check_read_version(version: int | None) -> None:
    if version is not None and (
        isinstance(version, bool) or not isinstance(version, int) or version < 0
    ):
        raise ValueError("version must be a version number (0 or more)")


class TableRead:
    """A table read at the run's held version, or exactly ``version``.

    As a step parameter default it arrives as the parameter's annotation asks:
    ``pl.DataFrame``, ``pa.Table``, ``pa.RecordBatch``, ``dy.DataFrame[S]``,
    ``ava.Chunks[T]`` or ``pl.LazyFrame`` (unannotated: ``pl.DataFrame``).
    """

    def __init__(self, table: Table | TableRef, version: int | None) -> None:
        self.table = table
        self.version = version

    def resolve(self) -> TableVersion:
        """The version this read gets, taking the run's hold on first use."""
        scope = require_table_scope()
        registered = scope.registered(self.table)
        version = scope.catalog.hold(scope.holder, registered.id, scope.run_id, self.version)
        return scope.catalog.version_of(registered.id, version)

    def load(self, annotation: object = object) -> object:
        """The rows of the version this read gets, in the shape ``annotation`` asks."""
        scope = require_table_scope()
        registered = scope.registered(self.table)
        version = scope.catalog.hold(scope.holder, registered.id, scope.run_id, self.version)
        return scope.catalog.read_id(registered.id, version, annotation)

    def __repr__(self) -> str:
        at = "held version" if self.version is None else f"version {self.version}"
        return f"{self.table!r}.read() at {at}"


class TableReadProvider(ParameterProvider):
    """Injects a ``Table.read()`` parameter default inside the step's own call."""

    @classmethod
    def can_resolve(cls, param_value: Any) -> bool:
        return isinstance(param_value, TableRead)

    @classmethod
    def resolve(cls, param_value: Any, param_context: ParamContext) -> Any:
        # Read inside the step call (create_wrapper), where the run's scope and
        # the parameter's annotation are known, not while the step is scheduled.
        return param_value

    @classmethod
    def create_wrapper(
        cls, param_value: Any, original_fn: Callable, resolved_params: dict[str, Any]
    ) -> Callable | None:
        parameters = inspect.signature(original_fn, eval_str=True).parameters
        reads: dict[str, tuple[TableRead, object]] = {
            name: (read, parameters[name].annotation)
            for name, read in resolved_params.items()
            if isinstance(read, TableRead)
        }

        @wraps(original_fn)
        def call(*args: Any, **kwargs: Any) -> Any:
            for name, (read, annotation) in reads.items():
                if name not in kwargs:
                    kwargs[name] = read.load(annotation)
            return original_fn(*args, **kwargs)

        return call


def _write_data_file(
    catalog: TableCatalog, table_id: str, key: str, piece: pa.Table
) -> CommitFile:
    """Encode and store one data file; its bytes are freed before the next is encoded."""
    from avalanche._frames import parquet_bytes

    content = parquet_bytes(piece)
    catalog.put_data(table_id, key, content)
    return CommitFile(
        key=key,
        bytes=len(content),
        rows=piece.num_rows,
        sha256=hashlib.sha256(content).hexdigest(),
    )


def _is_schema(schema: object) -> bool:
    if isinstance(schema, type) and issubclass(schema, BaseModel):
        return True
    dataframely = sys.modules.get("dataframely")
    if dataframely is not None and isinstance(schema, type):
        if issubclass(schema, dataframely.Schema):
            return True
    pyarrow = sys.modules.get("pyarrow")
    return pyarrow is not None and isinstance(schema, pyarrow.Schema)


def _writer_id(scope: TableScope, step: str, table_id: str, ordinal: int) -> str:
    entry = "" if scope.entry is None else str(scope.entry)
    identity = "\0".join((scope.holder, entry, step, table_id, str(ordinal)))
    return "w_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]


def _check_resume(
    committed: tuple[WriterCommit, ...], commit_every: int | None, table: str
) -> None:
    if [commit.seq for commit in committed] != list(range(len(committed))):
        raise TableWriterResumeError(
            f"the writer's earlier commits to table {table!r} skip a seq; it cannot resume"
        )
    if commit_every is None:
        if len(committed) > 1:
            raise TableWriterResumeError(
                f"an append to table {table!r} matches a writer that committed "
                f"{len(committed)} seqs; it cannot replay"
            )
        return
    # Every seq but the last holds exactly one block; the last at most one.
    misfit = [
        commit.seq
        for index, commit in enumerate(committed)
        if commit.rows > commit_every
        or (index < len(committed) - 1 and commit.rows != commit_every)
    ]
    if misfit:
        raise TableWriterResumeError(
            f"the writer's earlier commits to table {table!r} do not hold blocks of "
            f"commit_every={commit_every} rows (seqs {misfit}): it ran with another "
            "commit_every and cannot resume"
        )
