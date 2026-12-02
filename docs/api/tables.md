# Named tables

```python
import avalanche as ava
import polars as pl
```

A named table keeps rows across runs. Each commit makes a new exact version,
many runs can append at once, and a run reads the version it first read, so a
rerun reads the same rows. The local operator keeps tables beside its state
database. Install the `dataframes` extra (`uv add 'avalanche-ai[dataframes]'`).

```python
class Event(BaseModel):
    user: str
    kind: str
    at: datetime


events = ava.Table("exports.events", schema=Event)


@ava.step
def export(rows: pl.DataFrame, *, dest=events) -> ava.TableVersion:
    return dest.append(rows)  # one commit: the next version


@ava.step
def backfill(*, dest=events) -> ava.TableVersion | None:
    with dest.writer(commit_every=500_000) as w:  # a long step
        for page in fetch_pages(after_row=w.resume()):
            w.write(page)  # commits every 500,000 rows
    return w.version


@ava.step
def count(ev: pl.LazyFrame = events.read()) -> int:  # the version this run holds
    return ev.select(pl.len()).collect().item()
```

## Declaring a table

`ava.Table(name, *, schema)` declares a table; nothing is stored until a run
uses it.

- `name`: up to four dot-separated lowercase words of letters, digits and `_`,
  each starting with a letter, such as `exports.events`. Anything else raises
  `TableNameError`.
- `schema`: a Pydantic model class, a dataframely `Schema` class or a
  `pyarrow.Schema`. The first run that uses the table registers it at version 0
  (no rows) with this schema. A table keeps its schema: declaring it later with
  another schema raises `TableSchemaError`.

Every table is also a Delta Lake table (see [Storage](#storage)), so its schema
must be one Delta Lake can hold. Types Delta lacks are stored one size wider
where nothing is lost, and reads through Avalanche return your declared type:

| Declared type | Stored as (what other Delta readers see) |
| --- | --- |
| `uint8`, `uint16`, `uint32` | `int16`, `int32`, `int64` |
| dictionary (polars `Categorical`, `Enum`) | its values (e.g. string) |
| `timestamp[ms]`, `timestamp[s]` | `timestamp[us]` |
| `timestamp[us]` without a time zone | Delta `timestamp_ntz` (readers need Delta reader version 3) |

`Table(...)` raises `TableSchemaError`, naming the column and what to use
instead, for `uint64`, `float16`, times of day, durations, intervals,
`date64`, `timestamp[ns]` (cast to microseconds first), decimals above 38
digits, column names with a space or any of `,;{}()=`, and two columns whose
names differ only by case.

## Writing

`table.append(rows)` commits `rows` as the table's next version and returns an
`ava.TableVersion` (`table`, `table_id`, `version`, `rows` in the table at that
version, `added_rows`). Rows can be a `pl.DataFrame`, `pa.Table`,
`pa.RecordBatch`, a dataframely frame or a list of Pydantic models. Columns are
matched by name and converted safely to the table's types; a missing or extra
column, a value that does not convert or a null in a non-nullable column raises
`TableSchemaError`.

Runs append at the same time without conflict: every commit gets the next
version number, and no rows are lost.

`table.writer(commit_every=N)` is for long steps. Use it in a `with` block;
`w.write(rows)` commits each full block of `N` rows as soon as it has one, and
leaving the block commits the rest. An exception discards rows not yet
committed. `w.version` is the last version the writer committed.

A rerun of a step whose worker was killed (for example after a crash) resumes
its writers: `w.resumed_rows` rows were already committed by the earlier
attempt and are not written again. Feed rows from the start and the writer
skips them, or call `w.resume()` before the first write, which returns the row
offset to fetch from. Resuming needs the same rows in the same order and the
same `commit_every`; another `commit_every` raises `TableWriterResumeError`.

For the same reason a rerun that replays a step that already appended returns
the committed version instead of appending again. A new run always appends.

## Reading

`table.read()` as a parameter default gives the step the table at the version
the run holds, read the way the parameter asks, as for
[data frames](frames.md): `pl.DataFrame`, `pa.Table`, `pa.RecordBatch`,
`dy.DataFrame[Schema]`, `ava.Chunks[T]` (one data file at a time) or
`pl.LazyFrame` (a lazy scan). Without an annotation the step gets a
`pl.DataFrame`.

The first read of a table in a run takes the latest version and holds it. Every
later read of that table in the run, and in its reruns (and their reruns), gets
the same version, even after other runs appended. A run's own appends do not
change the version it reads; read them with `table.read(version=v.version)`.
`table.read(version=N)` reads exactly version `N`; a version that does not exist
raises `TableVersionNotFoundError`. Inside a step, `table.read().resolve()`
returns the `ava.TableVersion` the read gets, and `table.read().load(pl.DataFrame)`
returns its rows.

A machine instance holds the versions its states read for as long as it lives.

## Storage

A table is Parquet data files plus a native Delta Lake log with one entry per
version. The local operator keeps them in `lake/tables/` beside its state
database, with a SQLite catalog:

```text
lake/tables/catalog.db                                       catalog
lake/tables/{table id}/table.json                            definition
lake/tables/{table id}/data/{writer}/{seq}-{part}.parquet    data file
lake/tables/{table id}/_delta_log/{version}.json             version (20 digits)
lake/tables/{table id}/_delta_log/{version}.checkpoint.parquet  every 100 versions
lake/tables/{table id}/_delta_log/_last_checkpoint           newest checkpoint
```

So any Delta Lake reader reads a table folder as is, at any version, for
example with `deltalake` or DuckDB's `delta` extension (`ava table show NAME`
prints the table id):

```python
from deltalake import DeltaTable

folder = "state/lake/tables/tbl_..."  # beside the operator's state database
v40 = DeltaTable(folder, version=40).to_pyarrow_table()
```

```sql
SELECT count(*) FROM delta_scan('state/lake/tables/tbl_...', version => 40);
```

- Version 0 is the empty table with its schema; each commit is one log entry
  with one `add` per data file and a `txn` naming the writer and its seq, and
  Avalanche's own fields (run, step, seq, commit time) in `commitInfo`.
- Tables are append-only (`delta.appendOnly`): other Delta writers may read but
  should not write them, and a delete through a Delta library is refused.
- A version's log entry appears once its commit is in the catalog; after a
  crash an outside reader may see the newest version one commit late.
- Every 100th version also gets a checkpoint, so reading any version reads one
  checkpoint and at most 99 log entries.

Tables, versions and holds survive an operator restart. Nothing is deleted on a
timer: a run's holds are released when the run that took them (the first run of
a rerun chain) is deleted with `ava state delete`, `prune` or `clear`.

`ava table ls`, `ava table show NAME` and `ava table drop NAME` list tables,
show one table's columns, holds, versions, commits and first rows, and
delete a table no run holds; see [the CLI reference](cli.md#ava-table-command-options---state-db-path).
`ava storage usage` reports the bytes each table uses, from its commits.

Tables are read and written by runs on the local operator and on Delta, with
the same code; outside a run's steps a table use raises `TableScopeError`. On
Delta a project's tables live in object storage as the same Delta Lake tables,
each step gets a pass for them when it starts, and an org holds at most 100
named tables (the 101st table's first use fails with a storage-limit error).

## Iceberg metadata (optional)

Install the `iceberg` extra (`uv add 'avalanche-ai[iceberg]'`) and every table
version also gets Iceberg metadata, so PyIceberg and other Iceberg readers can
read any version. The metadata points at the table's own Parquet files; nothing
is copied. Without the extra nothing is written and PyIceberg is never imported.

```text
lake/tables/{table id}/metadata/v{N}.metadata.json         version N
lake/tables/{table id}/metadata/v{N}-m0.avro                files version N added
lake/tables/{table id}/metadata/v{N}-manifest-list.avro     every file of version N
lake/tables/{table id}/metadata/version-hint.text           latest version
```

Read a version with PyIceberg, no catalog needed (`ava table show NAME` prints
the table id):

```python
from pyiceberg.table import StaticTable

folder = "state/lake/tables/tbl_..."  # beside the operator's state database
latest = StaticTable.from_metadata(folder)
v40 = StaticTable.from_metadata(f"{folder}/metadata/v40.metadata.json")
rows = v40.scan().to_arrow()
same = latest.scan(snapshot_id=40).to_arrow()  # snapshot id = table version
```

- The metadata of a version is written in the same commit as the version, so
  every committed version has it. Versions committed before the extra was
  installed get theirs at the table's next commit, from the Delta log.
- Its schema uses the stored types (for example `int16` for a `uint8`
  column), like other Delta readers.
- A table whose schema Iceberg cannot express (for example a duration column)
  is refused when it is first used, with `TableSchemaError`.
- Files are named by absolute path: moving the `lake/` folder breaks the Iceberg
  metadata, not the table.
- The catalog stays the source of truth; Iceberg readers only read. It costs
  about 10 ms per commit (one manifest, one manifest list and one metadata file).
- Local operator only: steps on Delta do not write Iceberg metadata yet.

## Errors

All are `ava.TableError` subclasses, importable from `avalanche`.

| Error | When |
| --- | --- |
| `TableNameError` (`ValueError`) | an invalid table name |
| `TableSchemaError` (`TypeError`) | rows or a declaration that do not match the table's schema |
| `TableNotFoundError` (`LookupError`) | the table does not exist (or was dropped) |
| `TableVersionNotFoundError` (`LookupError`) | a version above the table's latest |
| `TableWriterResumeError` | a resumed writer whose earlier commits used another `commit_every` |
| `TableScopeError` (`RuntimeError`) | a table used outside a run's steps |
