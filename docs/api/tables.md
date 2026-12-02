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

A table is Parquet data files plus one commit record per version. The local
operator keeps them in `lake/tables/` beside its state database, with a SQLite
catalog:

```text
lake/tables/catalog.db                                    catalog
lake/tables/{table id}/table.json                         definition
lake/tables/{table id}/data/{writer}/{seq}-{part}.parquet data file
lake/tables/{table id}/commits/{version}.json             commit record
```

Tables, versions and holds survive an operator restart. Nothing is deleted on a
timer: a run's holds are released when the run that took them (the first run of
a rerun chain) is deleted with `ava state delete`, `prune` or `clear`.

`ava table ls`, `ava table show NAME` and `ava table drop NAME` list tables,
show one table's columns, holds, versions, commit records and first rows, and
delete a table no run holds; see [the CLI reference](cli.md#ava-table-command-options---state-db-path).

Tables are read and written by runs on the local operator; elsewhere a table
use raises `TableScopeError`. Delta support comes in a later release.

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
  installed get theirs at the table's next commit.
- A table whose schema Iceberg cannot express (for example a duration column)
  is refused when it is first used, with `TableSchemaError`.
- Files are named by absolute path: moving the `lake/` folder breaks the Iceberg
  metadata, not the table.
- The catalog stays the source of truth; Iceberg readers only read. It costs
  about 10 ms per commit (one manifest, one manifest list and one metadata file).
- Local operator only, like tables.

## Errors

All are `ava.TableError` subclasses, importable from `avalanche`.

| Error | When |
| --- | --- |
| `TableNameError` (`ValueError`) | an invalid table name |
| `TableSchemaError` (`TypeError`) | rows or a declaration that do not match the table's schema |
| `TableNotFoundError` (`LookupError`) | the table does not exist (or was dropped) |
| `TableVersionNotFoundError` (`LookupError`) | a version above the table's latest |
| `TableWriterResumeError` | a resumed writer whose earlier commits used another `commit_every` |
| `TableScopeError` (`RuntimeError`) | a table used outside a run on the local operator |
