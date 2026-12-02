# Data frames between steps

```python
import avalanche as ava
import polars as pl
```

A step can return a data frame of any size. The local operator stores it and
the next step receives it by reference, read the way its parameter asks.
Install the `dataframes` extra (`uv add 'avalanche-ai[dataframes]'`).

```python
@ava.step
def load(day: str) -> pl.DataFrame:
    return pl.read_parquet(f"exports/{day}.parquet")  # any size


@ava.step
def score(rows: pl.DataFrame) -> pl.DataFrame:  # the whole frame
    return rows.with_columns(score=pl.col("x") * 2)


@ava.step
def total(rows: ava.Chunks[pl.DataFrame]) -> float:  # one chunk at a time
    return sum(chunk["score"].sum() for chunk in rows)


@ava.step
def count(rows: pl.LazyFrame) -> int:  # a lazy scan over every chunk
    return rows.select(pl.len()).collect().item()


@ava.workflow
def daily(day: str):
    scored = score(load(day))
    return total(scored), count(scored)
```

## What a step can return

- `pl.DataFrame`, `pa.Table`, `pa.RecordBatch`, or a dataframely frame
  (a validated `dy.DataFrame[Schema]`).
- A frame inside a Pydantic model, a dataclass, a list, a tuple or a dict.
  A model holding a frame needs `model_config = ConfigDict(arbitrary_types_allowed=True)`.
- Not a `pl.LazyFrame`: a lazy frame is a query plan, not data. A step that
  declares `-> pl.LazyFrame` is refused when it is defined, and one that
  returns a lazy frame fails with `ava.LazyFrameReturnError`. Call `.collect()`.

## How a step receives a frame

The parameter's annotation picks the shape:

| Annotation | The step gets |
| --- | --- |
| `pl.DataFrame`, `pa.Table`, `pa.RecordBatch` | the whole frame, converted if needed |
| `dy.DataFrame[Schema]` | the whole frame, validated against `Schema` |
| `ava.Chunks[T]`, `T` one of the above | an iterable, one stored chunk per item |
| `pl.LazyFrame` | a lazy scan over every stored chunk |
| no annotation | the whole frame, as the type it was returned as |

`ava.Chunks[T]` reads each chunk only when the loop reaches it, and can be
iterated more than once; `len(rows)` is the number of chunks and `rows.rows`
the number of rows. A loop holds the chunk it is on while the next one is
read, so plan for about two chunks of memory (about 128 MiB of data each),
whatever the frame's size. A chunk is decoded one column of one row group at
a time, so decoding itself adds only a few MiB. Measured on the local
operator, a loop over a 300 MiB frame grows the step's process by about
300 MiB, and over a 1 GiB frame by about 325 MiB; that includes about 30 MiB
spent once, the first time a process reads a frame, to load the Parquet
library. A whole-frame parameter holds the whole frame.

## Agent steps and machine states

An agent step returns and receives frames like any step: annotate its
parameters and return as above.

A machine state hands a frame to the next state through a returned event. The
next state's steps receive it as their parameter asks, and its reactions and
exit hook receive it too while the machine stays in that state:

```python
class Order(ava.BaseInput):
    order: int


@ava.step(emits=("loaded",))
def load(order: Order) -> ava.Event[pl.DataFrame]:
    return ava.event("loaded", pl.read_parquet(f"orders/{order.order}.parquet"))


@ava.step
def total(rows: ava.Chunks[pl.DataFrame]) -> float:  # the frame from load
    return sum(chunk["amount"].sum() for chunk in rows)


@ava.machine(input=Order, key=("order",))
def orders():
    loading = ava.state(load, initial=True)
    review = ava.state(total)
    loading.on("loaded") >> review
```

A frame written in a machine belongs to the state entry that wrote it: its
entry hook, its reactions and its exit hook alike. Only the reference travels
as the state's data.

## Previewing a frame

In the web UI, a finished step that returned a frame (alone or inside its
result) shows the frame's rows, chunks and stored size, and a table of its
columns with their types and its first 50 rows. A machine state entry's steps
show it the same way.

The local operator serves the preview with the `PreviewFrame` call of its API,
which takes the frame reference from the step's result. It reads only the
manifest and the first row group (about 16 MiB of data) of the first chunk, so a
preview costs the same for a frame of any size. It returns at most 50 rows, 100
columns, 256 characters per cell and 256 KiB of rows; anything cut is marked
"Truncated preview". A frame whose run was deleted is not found.

## Storage

A returned frame is split into chunks of about 128 MiB of in-memory Arrow
data. Each chunk is one Parquet file named by the SHA-256 of its bytes, and a
manifest lists the chunks. Both are written once and never changed, so a
retried step that returns the same frame lands on the same files. The step's
result holds only a reference (rows, chunks, sizes, schema digest), never the
rows.

The local operator keeps frames in a `lake/` folder beside its state database:

```text
lake/runs/{run}/frames/sha256/{aa}/{rest}.frame.parquet   chunk
lake/runs/{run}/frames/sha256/{aa}/{rest}.frame.json      manifest
lake/runs/{run}/entries/{n}/frames/...                    machine state entry n
lake/runs/_frames.db                                      frame index
```

The frame index lists every stored frame with its run and size, so
`ava storage usage` counts frames without listing folders (see
[the CLI reference](cli.md#ava-storage-usage---json---state-db-path)).

Frames survive an operator restart. A rerun that reuses a step reuses its
stored frame instead of returning it again, so a rerun of a rerun still reads
the frame the original run stored. The local operator keeps frames until their
run is deleted: `ava state delete`, `prune` and `clear` delete them with the
run, even when later reruns reused them. A rerun that would then reuse a
deleted frame is refused before it starts with the reason `frame_missing`,
naming the frame; rerun from the step that returned it instead.

A run whose id holds characters other than letters, digits, `_` and `-` gets no
frame store; returning a frame there fails with a `FrameScopeError`.

On Delta, steps pass frames between workers: a frame of up to 8 MiB travels
through the broker's spill store and is copied to object storage with the
step's output, a larger one goes through object storage under the run's
folder (`entries/{n}/` for a machine state entry). Workflow steps, agent steps
and machine states work the same as on the local operator. A rerun reads the
frames it reuses from the run that stored them. Delta deletes frames 30 days
after they are written; a rerun that would reuse an older frame is refused with
`frame_missing`, as on the local operator. See Delta's runtime limits.
