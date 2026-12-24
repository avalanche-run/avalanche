# Runs

```python
import avalanche as ava
```

## Workflow run

Author-facing call form (selected parameters, shown by keyword):

```python
handle = workflow.run(
    executor=None,
    input=None,
    context=None,
    run_id=None,
)
```

Starts execution and returns a process-local `RunHandle` without waiting for completion. Obtain the workflow from a [workflow builder](workflows.md#workflow-declaration). Repeated/concurrent calls create independent executions.

| Parameter | Contract |
| --- | --- |
| `executor=None` | Defaults to `ava.LocalExecutor()` for concurrent in-process execution. Pass `ava.LocalExecutor(max_workers=1)` for serial execution. |
| `input: Any = None` | Validated against the declared `BaseInput` subclass. An existing instance is retained; other values are validated; omission constructs the declared model with no arguments. Without an input declaration, retained as supplied. |
| `context: Any = None` | Caller context validated against the declared `BaseContext` subclass, or `RunContext` when undeclared. Runtime-owned identifiers cannot be overridden. See [injection and context fields](inputs-context.md). |
| `run_id: str \| None = None` | Caller identity or generated ULID string; available as `handle.run_id` and in injected context. Does not deduplicate runs or provide persistent lookup. |

Executor setup can raise before a handle is returned. Input/context validation, argument binding, provider preparation, and node errors ordinarily surface when waiting on the handle. The driver runs in a non-daemon background thread; returning a handle does not imply the process can exit before execution finishes.

## Run handle

Obtain this object from `workflow.run()`, not by manual construction. Its public `run_id: str` identifies this run. Successful output follows the [workflow return contract](workflows.md#return-contract).

| Call | Return and behavior |
| --- | --- |
| `handle.result(timeout: float \| None = None)` | Waits for and returns the cached output, or re-raises the execution failure. Timeout is seconds; `None` waits indefinitely. |
| `handle.exception(timeout: float \| None = None) -> BaseException \| None` | Waits and returns the cached failure, or `None` on success. |
| `await handle` | Asynchronously waits for the same output/failure without blocking the event loop. |
| `handle.running() -> bool` | Execution started and has no terminal outcome. |
| `handle.done() -> bool` | Success, failure, or cancellation is terminal. |
| `handle.cancel() -> bool` | Requests cooperative cancellation; `True` for a new request, `False` if already requested or terminal. |
| `handle.cancel_requested() -> bool` | A cancellation request has been made/observed. |
| `handle.cancelled() -> bool` | Cancellation became the terminal outcome, not merely requested. |

Timed waits raise `concurrent.futures.TimeoutError`; `result()` and `exception()` raise `concurrent.futures.CancelledError` for a cancelled run. Timeouts do not cancel work. Repeated waits reuse the outcome.

Cancellation stops future admissions when observed and drains already-submitted work; it does not kill an active function. A last node may finish before cancellation is observed, so a requested run may still succeed. Cancelling an asyncio task awaiting the handle cancels that waiter, not the run: call `handle.cancel()` explicitly. Cancelling one run does not cancel another run of the same workflow.

## Local executor

```python
ava.LocalExecutor(*, max_workers: int | None = None)
```

Returns an in-process executor for `workflow.run(executor=...)`. `max_workers=None` uses the scheduler's default thread-pool size; a positive integer bounds concurrent dependency-ready nodes. `1` completes one node before admitting the next and checks cancellation between nodes. Non-integers (including `bool`) raise `TypeError`; zero/negative values raise `ValueError`.

Both synchronous and asynchronous node bodies complete before their outputs are available to dependents. Independent branches can overlap unless `max_workers=1`; completion order is unspecified. Already-running concurrent work may finish after cancellation/failure. Synchronize shared mutable application state yourself. [Directory](files-directories.md#directory) inputs and outputs retain their per-invocation isolation and snapshot semantics.

## Run lists

A run list holds every run, newest first, unless the answer carries a cutoff
(`floor`). The rule is the same on the local operator and on Delta.

The local operator never sends a `floor`: its list holds every run in its state
database, also after a restart, until you delete runs with `ava state`. Read it
with `ava run list`, `GET /api/v1/runs` or the gRPC call `ListRunSummaries`.
Each can keep only the runs of one flow, one project or one status, for example
`ava run list --status failed`. Local runs have no deployment, so there is no
deployment filter.

`ava run list` prints the whole list. `GET /api/v1/runs` returns pages: pass
`next_page` back unchanged as `continuation`, with the same filters. It means
"older than this run", so it keeps working however long you wait, also after an
operator restart. Runs started since the first page are not added to later pages,
and older runs neither repeat nor go missing. Each page shows its runs as they are
when it is read, so with a `status` filter, a run whose status changes while you
read can be missed or included.

A `continuation` belongs to one state database and one set of filters; with others
it is refused with `400`. One from an operator older than this rule is refused with `409`: start again
from the first page.

`ListRunSummaries` pages the same way with `resumable` set. Without it, all pages
come from one snapshot, for a client that then follows live updates. Its
continuation is temporary: `FAILED_PRECONDITION` after a restart, or once enough has
happened since, for example 8 newer list snapshots or 1,024 newer updates.
