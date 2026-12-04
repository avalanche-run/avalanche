# Streaming tables

```python
import avalanche as ava
import polars as pl
```

A streaming table is an append-only table that a [data flow](dataflows.md)
extends at each refresh, instead of recomputing it. It is where vendor and
agent calls belong: each input is processed once, and its output is kept.
Install the `dataframes` extra. Streaming tables run on the local operator.

```python
tickets = ava.Table("support.tickets", schema=Ticket)  # append-only input


class Since(ava.BaseModel):
    after: int = 0


@ava.streaming_table(integrations=[vendor_api])  # a source
def raw_events(pos: ava.Position[Since]) -> Iterator[ava.Batch[Since]]:
    rows = fetch(after=pos.value.after)
    yield ava.Batch(rows, position=Since(after=rows["id"].max()))


@ava.streaming_table(integrations=[labeler], parallel=4)  # a reader
def triaged(new: ava.NewCommit[pl.DataFrame] = tickets.read()) -> pl.DataFrame:
    return label(new.rows, key=new.commit_id)  # once per input commit


@ava.table
def weekly(t: pl.LazyFrame) -> pl.DataFrame:  # recomputed from `triaged`
    return t.group_by("label").len().collect()


@ava.dataflow(schedule="*/15 * * * *", on_commit=True)
def support():
    weekly(triaged())
```

## Readers

- A reader has exactly one parameter annotated `ava.NewCommit[T]`, whose
  default is `.read()` of an append-only table: a named table written with
  `append`, or another streaming table. A data-flow `@ava.table` is replaced
  on refresh, so reading its new commits fails discovery with
  `NotAppendOnlyError`.
- Each new input commit is one call. `new.rows` holds only the rows that commit
  added, in the shape `T` asks for (a schema model, `pl.DataFrame`,
  `pl.LazyFrame`, `ava.Chunks[...]`, as for any table read). `new.commit_id`
  (`"<input table id>/<version>"`) is stable across attempts: give it to
  vendors as the idempotency key. `new.table`, `new.version` and `new.attempt`
  say which commit it is.
- Each call's output is one `append` commit, recorded with the input commit it
  consumed. An input commit is consumed at most once: a second commit for it
  is refused.
- In a refresh, a reader is one mapped step with a child per pending input
  commit, labelled by its commit id, at most `parallel` (1 to 64, default 1)
  running at once. Past 64 pending commits, children take consecutive groups.
  One refresh processes at most 4,096 commits; a follow-up does the rest.
- A failing commit does not stop the others; its child fails and the tables
  downstream are skipped. Steps of streaming tables are not retried in the
  run: each refresh makes one attempt per pending commit.

## Retries and quarantine

- A failed commit is retried by an automatic follow-up refresh, 1 minute after
  its first failed attempt, doubling per attempt up to 1 hour. Any other
  trigger (schedule, input commit, manual refresh) starts a refresh at once.
  The follow-up time is kept across an operator restart.
- `new.attempt` counts the attempts of that commit, 1 to 5. A run killed in
  the middle of a call (after the vendor saw it) leaves no commit, so the next
  refresh calls again with the same `new.commit_id` and the next attempt:
  vendors that dedupe on the key see one request.
- When attempt 5 fails, the commit is quarantined: the table records it in its
  position and refreshes stop trying it. That refresh draws it as a failed
  child with its commit id, but the run succeeds and the tables downstream
  are recomputed without it.
- `ava table quarantine ls <table>` lists the quarantined commits with their
  last error. Once the cause is fixed, `ava table retry <table> <input-version>`
  or the Retry button on the quarantined child in the operator's run view
  releases the commit: its attempts count from 1 again and a refresh starts at
  once. Both talk to the running operator (`--connect`, default
  `localhost:7433`). A version that is not quarantined is refused with
  `NotQuarantinedError` and nothing changes.

## Full refresh and reset

A streaming table never recomputes on its own: its rows come from calls you may
not want to repeat (agents, paid vendors).

- `ava dataflow refresh NAME --full` is refused (exit code 2) when the data flow
  has streaming tables. `--full --force` resets each streaming table, which
  removes all its rows, then reprocesses every input commit: every agent and
  vendor call happens again. Outside readers (Delta Lake, Iceberg) see an empty
  table at the reset version and only the new rows after it.
- `ava table reset TABLE --input-version N` marks the input commits up to N as
  done and the ones above N as pending, so the next refresh reprocesses exactly
  N+1 onward. Rows already written from inputs above N **stay**: a streaming
  table is append-only, so those inputs' rows may appear twice. Commits
  quarantined at or below N stay quarantined; their attempt counts above N
  start again at 1.
- A reset needs the data flow idle: while a refresh runs it is refused; try
  again when the refresh ends. Triggers that arrive during a reset queue one
  follow-up refresh.

## Sources

- A source has no `ava.NewCommit` parameter. It is a generator with one
  `ava.Position[P]` parameter, `P` a pydantic model, and yields
  `ava.Batch(rows, position=P(...))`. It runs once per refresh, as one step.
- `pos.value` is the position of the table's latest commit, or `P()` before
  its first. Each batch is one `append` commit carrying its position, so a
  refresh that stops midway, or an operator restart, resumes after the last
  committed batch.
- The position is stored as JSON: keep it small (a timestamp or an id).

## Agents and vendors

- `integrations=` (`ava.Connector` instances) is accepted only on
  `@ava.streaming_table`. Their accounts are bound while the step runs, as
  for `@ava.step`.
- A recomputed `@ava.table` cannot call agents: calling an `ava.Agent` from
  its body raises `DataflowDefinitionError` and fails the step, because a
  recomputation would call the agent again for the same data.
- Other network calls cannot be detected. Keep `@ava.table` bodies pure and
  put outside calls in streaming tables.

## Outputs

- Return a `pl.DataFrame`, `pa.Table`, `pa.RecordBatch` or a list of models.
  Without `schema=`, the first commit fixes the schema.
- Only the refresh writes a streaming table; workflows and other tables read
  it like any table.
