# Data flows

```python
import avalanche as ava
import polars as pl
```

A data flow recomputes named tables from other tables. Each `@ava.table`
function computes one table; the `@ava.dataflow` body wires them. One refresh
of the data flow is one run, with one step per table, and each step replaces
its table with a new version. Install the `dataframes` extra.

```python
events = ava.Table("exports.events", schema=Event)  # a named table


@ava.table  # table name = "weekly"
def weekly(ev: pl.LazyFrame = events.read()) -> pl.DataFrame:
    return ev.group_by("kind").len().collect()


@ava.table(name="reports.by_kind")
def by_kind(w: pl.DataFrame) -> pl.DataFrame:  # reads `weekly`
    return w.sort("len")


@ava.dataflow(schedule="*/15 * * * *", on_commit=True)
def support():
    by_kind(weekly())
```

## Tables

- A table's name is the function's name unless `name=` is given. One table
  belongs to one data flow; a second data flow defining it fails discovery
  with `DataflowDefinitionError`.
- Inputs are other tables of the same data flow (positional calls in the body)
  and outside tables (`<Table>.read()` parameter defaults). The annotation picks
  the reader, as for any table read.
- Return a `pl.DataFrame`, `pa.Table`, `pa.RecordBatch` or a list of models.
  With `schema=` the output must match it; without it, each version carries
  the schema of its own output.
- A table cannot be an agent or integration step, a generator, or return a
  `pl.LazyFrame`, and calling an agent from its body fails the step with
  `DataflowDefinitionError`. Network calls cannot be detected: keep table
  functions pure, and put agent and vendor calls in
  [streaming tables](streaming-tables.md).
- Only the refresh writes a data-flow table: `append` or `writer` on it raises
  `TableOwnedError`. Workflows read it like any table, at the version the run
  holds.

## Refreshes

- **One at a time.** A refresh requested while one runs queues exactly one
  follow-up, however many requests arrive.
- **Pinned inputs.** Before its first step, a refresh pins the latest version
  of every outside input, so every step reads the same versions.
- **Triggers.** `schedule` is a five-field UTC cron. `on_commit=True` refreshes
  when an outside input gets a commit; the data flow's own commits never
  trigger it. Both start **disabled**: turn them on with `ava dataflow enable`.
  A manual refresh always works. Table commits happen only inside runs; on the
  local operator an input commit starts its refresh when the committing run
  ends (or at the next operator start, if it stopped first), not mid-run.
- **Unchanged tables.** Each version records the input versions it was
  computed from. A refresh skips a table whose inputs are the same versions as
  its latest version's: the step shows "Unchanged" and nothing is committed.
  Deciding costs one commit record read per table and reads no data. A
  recomputed table whose input table was unchanged reads that table's version.
- **Full refresh.** `--full` (`full=True` on the refresh request) recomputes
  every table, changed inputs or not.
- **Failures.** A table whose step fails keeps its last version, and every
  table downstream of it is skipped (the step says which table failed). Other
  branches still refresh, and the run ends failed. The next trigger
  recomputes. A refresh cannot be rerun: refresh again.
- On the local operator, a refresh in flight when the operator stops fails on
  restart, and a queued follow-up then starts.

## Commands

```bash
ava dataflow ls                    # triggers, state, last refresh, follow-up
ava dataflow show support          # tables, inputs, versions, last 10 refreshes
ava dataflow refresh support       # now, or queue the follow-up
ava dataflow refresh support --full --wait
ava dataflow enable support        # schedule and on_commit on
ava dataflow disable support
ava run list --kind dataflow       # refresh runs, labelled "data flow refresh"
```

The operator UI lists refresh runs with the "data flow refresh" label and has a
**Data flows** screen with a Refresh button per data flow.
