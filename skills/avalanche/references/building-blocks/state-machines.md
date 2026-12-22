# State machines

A machine is a long-lived run that sits in one named state at a time and moves when an event arrives,
a timer expires, or its own work emits an event. Each state runs a step or a workflow on entry.

## When to use it

The DAG workflow ([workflows.md](workflows.md)) is always the default. Choose a machine only when all
of these hold:

- The process follows one entity (an order, a pull request, an article) identified by a key.
- Events come from outside, in an order and number you cannot fix in advance.
- The process can go back to an earlier stage, which a DAG cannot express.

Use something simpler when you can:

| Need | Use |
|---|---|
| One pause for a person | `ava.decision` in a DAG: [../orchestration/approvals.md](../orchestration/approvals.md) |
| A person's answer that can send the work back | A machine with a [decision state](#decision-states) |
| One pause for an outside signal or a delay | `ava.wait_for_event`, `ava.sleep`: [../orchestration/waits.md](../orchestration/waits.md) |
| Repeat over a list, branch, call another flow | [../orchestration/control-flow.md](../orchestration/control-flow.md) |
| Retry a failing step | [../orchestration/retries.md](../orchestration/retries.md) |

## Interface

```python
@ava.machine(*, input: type[ava.BaseInput], key: tuple[str, ...], cron=None, webhook=None)
def my_machine():                                   # takes no parameters, returns nothing
    a = ava.state(on_entry=None, *, on_exit=None, initial=False, final=False, defer=())
    a.on(name, *, payload=None) >> b                # event transition
    a.after(delay) >> b                             # timer transition
    gate = ava.decision(Answer, prompt=..., timeout=..., route=None, on_timeout=None, show=None)
    gate.on("approve") >> b                         # one transition per value of the route field
```

### `ava.machine`

| Option | Type | Default | Meaning |
|---|---|---|---|
| `input` | `type[ava.BaseInput]` | required | Input model of an instance. Injected into the steps of every state. |
| `key` | `tuple[str, ...]` | required | Input field names that identify an instance. At most one instance exists per key value, forever. |
| `cron` | `str \| None` | `None` | Scheduled start. See [../connect/triggers.md](../connect/triggers.md). |
| `webhook` | `ava.Webhook \| bool \| None` | `None` | HTTP start. See [../connect/triggers.md](../connect/triggers.md). |

The decorated name is an `ava.Machine`. It is discovered like a workflow (see [workflows.md](workflows.md)).

### `ava.state`

| Argument | Type | Default | Meaning |
|---|---|---|---|
| `on_entry` | a step, an `@ava.workflow` function, or `None` | `None` | The entry hook: runs each time the state is entered. Also accepted as the first unnamed argument (`ava.state(work)`); giving both is a `TypeError`. With none, entering the state runs nothing: the instance waits at once and the data carried into the state is unchanged. |
| `on_exit` | a step, an `@ava.workflow` function, or `None` | `None` | The exit hook: runs on the state's data once a way out is chosen, before the next state's entry hook (also when the state goes back to itself). Never for a reaction or a cancel. It cannot change the destination and declares no events; if it fails, the failure is recorded and the machine moves on. Not on a final state. |
| `initial` | `bool` | `False` | The state an instance starts in. Exactly one. |
| `final` | `bool` | `False` | Entering it runs its entry hook, then closes the instance. The hook's output is the run result (of a returned event, its `output`); with no entry hook the result is null. |
| `defer` | `list[str] \| tuple[str, ...]` | `()` | Event names to keep in the inbox while in this state, for a later state that accepts them. |

The state's name is the local variable it is assigned to.

### Transitions

| Call | Meaning |
|---|---|
| `s.on(name, payload=Model) >> target` | When event `name` arrives in `s`, go to `target`. `payload` is a Pydantic model the event data must match; without it the data must be empty. |
| `s.after(timedelta) >> target` | Go to `target` when `s` has been entered for that long. The timer is dropped when `s` is left. |

### Reactions

| Call | Meaning |
|---|---|
| `s.every(timedelta, run=work)` | While the machine stays in `s`, run `work` (a step or an `@ava.workflow` function) once per interval. The first run is one interval after `s` is entered. `s` is not left or entered again: its entry hook is not rerun and its `after` timers keep their time. |
| `s.every("0 9 * * 1-5", run=work)` | The same on a cron expression: five fields, read in UTC, no timezone option. The first run is at the expression's next matching time after `s` is entered. |

| `s.on(event, payload=Model, run=work)` | When `event` arrives, run `work` and stay in `s`. Takes no `>> target`. `work` receives the state's data, then the event's data (one declared input: only the state's data). |

The work receives the state's data. If it returns an event `s` has a transition for, the machine takes
it. A reaction to an event that fails has used up its event. A tick that falls while the state's work is running is skipped and counted on the next run; a run
that fails is recorded and the instance keeps going. Each run is "entry N, reaction M".

### Decision states

`ava.decision(...)` inside the machine function declares a decision state: a state that runs no work,
shows a card to a person and leaves by their answer. In a workflow the same call is a step
([../orchestration/approvals.md](../orchestration/approvals.md)).

```python
class PlanReview(ava.Event):
    verdict: Literal["approve", "request changes"]
    feedback: str = ""

approve_plan = ava.decision(
    PlanReview, prompt="Approve this plan?", route="verdict", timeout=timedelta(days=3),
    on_timeout=PlanReview(verdict="request changes", feedback="No answer in 3 days."),
)
plan.on("planned") >> approve_plan
approve_plan.on("approve") >> build
approve_plan.on("request changes") >> plan
```

| Argument | Type | Default | Meaning |
|---|---|---|---|
| `outcome` | subclass of `ava.Event` | required | The answer's type; its fields are the form. |
| `prompt` | `str` | required | The question on the card. |
| `timeout` | `timedelta`, seconds, or `None` | required (no default) | How long to wait. `None` waits until answered. |
| `route` | `str \| None` | `None` | The answer field that chooses the way out: a `Literal`, an `Enum` or a `bool`. May be left out when the answer has exactly one `Literal` field. |
| `on_timeout` | instance of `outcome` | `None` | The answer given when the timeout passes. Required when `timeout` is not `None`. |
| `show` | Pydantic model or JSON value | `None` | A constant shown on the card. Without it the card shows the data the state carries. |

- Each value of the route field is an event of the state: `gate.on("approve") >> build`. A `bool` field
  gives `"true"` and `"false"`. Every value needs a transition.
- The next state gets the data the decision state carried, unchanged; its first step receives that data,
  then the answer: `def write_plan(ticket: Ticket, previous: Plan | None = None, review: PlanReview |
  None = None)`. A step with one data parameter receives only the data.
- The timeout answers as the system with `on_timeout`, routed like a person's answer.
- Other events are outside events as on any state (`gate.on("withdrawn") >> dropped`); leaving by one
  withdraws the card and hands on no answer. An outside event named like a route value is ignored.
- Each entry of the state asks again, with its own card: `e<entry>.<state>`.
- Answer it by the state's name: `ava run decide RUN_ID approve_plan '{"verdict":"approve"}'
  --idempotency-key ID`, or one entry's card as `e2.approve_plan`. Refusals are those of any decision
  ([../orchestration/approvals.md](../orchestration/approvals.md#answering)).
- On the local operator the waiting card, its deadline and its answers survive an operator restart.

An event is **external** (sent by the CLI, the API or another workflow) or **internal** (returned by the
state's own work). For an internal event, the last step of the work declares `emits=(...)` and returns
`ava.event(name, output)`; its return annotation is `ava.Event[OutputModel]`.

### What happens in a state

1. The state's work runs to the end. Nothing interrupts it; events that arrive meanwhile wait in the inbox.
2. If the state is final, the instance closes.
3. Otherwise the first match wins: an expired timer, then the internal event the work returned, then a
   due tick of an `every` reaction (which runs its work and comes back to this step), then the oldest
   inbox event this state accepts.
4. If nothing matches, the instance waits (status `waiting`).
5. When a way out is chosen and the state has an exit hook, the exit hook runs on the state's data, then
   the next state is entered.

Data carried into the next state: the event's payload, or the internal event's `output`. A timer or an
event without payload keeps the previous value. The first free data parameter of the next state's first
step receives it; the machine input is injected by annotation, as in any step.

### `ava.Machine`

| Member | Meaning |
|---|---|
| `.test(input, *, stub=None)` | Run an instance in memory with fake time. Returns the test driver below. `.test_async` in async code. |
| `.send(key, event, payload=None, idempotency_key=None, *, when=True)` | Inside a workflow function: a step that sends an event to an instance. Output: `ava.MachineEventReceipt`, or `None` when `when` is false. |
| `.key(input)` | The key tuple for an input. |
| `.spec` | The validated definition (states, transitions, work graphs). |

In `.send`, `key` is the tuple of key values in `key=` order, or the instance's run id. Arguments may be
step outputs. `idempotency_key` defaults to the sending step's `ctx.step_key`.

### Starting and calling from a workflow

| Call | Output |
|---|---|
| `ava.start_run(machine, input, *, when=True)` | `ava.RunStart`: `run_id`, `key`, `created` (`False` when the key already had an instance), `read_state`. |
| `ava.call(machine, input, *, timeout=None, when=True)` | Waits until the instance closes; output is the final state's result. See [../orchestration/control-flow.md](../orchestration/control-flow.md). |

### Result models

| Model | Fields |
|---|---|
| `ava.MachineEventReceipt` | `receipt_id: str`, `key: str`, `accepted_at: float`, `duplicate: bool`, `status: "accepted" \| "ignored"` |
| `ava.MachineInstance` | `machine`, `key`, `run_id`, `deployment_id`, `status`, `state`, `entry`, `version`, `accepts: list[str]`, `due: float \| None`, `finished: bool` |
| `ava.RunStart` | `run_id: str`, `key: list \| None`, `created: bool`, `read_state: "retained" \| "expired"` |

### Test driver (`machine.test(...)`)

| Member | Meaning |
|---|---|
| `.state` | Name of the current state. |
| `.history` | List of `(state, event, source)` records; `source` is `"internal"`, `"external"`, `"timer"` or `None` for the closing entry. |
| `.send(name, payload=None)` | Send an external event, then run until the machine waits or closes. |
| `.advance_time(timedelta)` | Move fake time forward; fires due timers and runs due `every` ticks. Advance one interval at a time: a late tick runs once. |
| `.reactions` | List of reaction runs, oldest first: `state`, `entry`, `number`, `work`, `tick_at`, `skipped_ticks`, `outcome`, `returned_event`, `result`, `error`. |
| `.decide(node, payload)` | Answer a decision state by its name (`m.decide("approve_plan", ...)`), or an `ava.decision` step inside the current state's work by its slug. |
| `.handle.result()` / `.handle.done()` | Result of the closed instance / whether it closed. |
| `.asend`, `.aadvance_time`, `.adecide` | Async variants, for use inside an event loop. |

`stub={step: [value, ...]}` replaces a step: each call takes the next value instead of running the
function. Values are validated against the step's return annotation.

## Example

`flows/article_machine.py`:

```python
from datetime import timedelta

import avalanche as ava
from pydantic import BaseModel


class Article(ava.BaseInput):
    site: str
    slug: str
    title: str


class Submission(BaseModel):
    body: str


class Review(BaseModel):
    approved: bool
    comment: str


@ava.step
def open_draft(article: Article) -> str:
    """Record that the draft is open."""
    return f"draft open: {article.title}"


@ava.step(emits=("approved", "changes_requested"))
def review_submission(article: Article, submission: Submission) -> ava.Event[Review]:
    """Review the submitted body and emit the outcome."""
    approved = len(submission.body.split()) >= 3
    review = Review(approved=approved, comment="ok" if approved else "too short")
    return ava.event("approved" if approved else "changes_requested", review)


@ava.step
def publish_article(article: Article, review: Review) -> str:
    """Publish the approved article."""
    return f"published {article.site}/{article.slug} ({review.comment})"


@ava.step
def archive_draft(article: Article) -> str:
    """Archive a draft nobody submitted."""
    return f"archived {article.slug}"


@ava.machine(input=Article, key=("site", "slug"))
def article_lifecycle():
    """Follow one article from draft to publication."""
    drafting = ava.state(open_draft, initial=True)
    reviewing = ava.state(review_submission)
    published = ava.state(publish_article, final=True)
    archived = ava.state(archive_draft, final=True)

    drafting.on("submitted", payload=Submission) >> reviewing
    drafting.after(timedelta(days=7)) >> archived
    reviewing.on("changes_requested") >> drafting
    reviewing.on("approved") >> published


def test_article_is_published() -> None:
    m = article_lifecycle.test(Article(site="blog", slug="hello", title="Hello"))
    assert m.state == "drafting"
    m.send("submitted", Submission(body="too short"))
    assert m.state == "drafting"
    m.send("submitted", Submission(body="long enough body now"))
    assert m.state == "published"
    assert m.handle.result() == "published blog/hello (ok)"
    assert [(h.state, h.event, h.source) for h in m.history] == [
        ("drafting", "submitted", "external"),
        ("reviewing", "changes_requested", "internal"),
        ("drafting", "submitted", "external"),
        ("reviewing", "approved", "internal"),
        ("published", None, None),
    ]


def test_article_is_archived_after_a_week() -> None:
    m = article_lifecycle.test({"site": "blog", "slug": "idle", "title": "Idle"})
    m.advance_time(timedelta(days=7))
    assert m.state == "archived"
    assert m.handle.result() == "archived idle"
```

A workflow that feeds the machine, `flows/article_router.py`:

```python
import avalanche as ava

from article_machine import Article, Submission, article_lifecycle


class Delivery(ava.BaseInput):
    site: str
    slug: str
    title: str = ""
    body: str = ""
    delivery_id: str


@ava.step
def build_article(delivery: Delivery) -> Article:
    """Build the machine input from the delivery."""
    return Article(site=delivery.site, slug=delivery.slug, title=delivery.title)


@ava.step
def has_body(delivery: Delivery) -> bool:
    """Tell whether the delivery carries a submission."""
    return bool(delivery.body)


@ava.step
def build_key(delivery: Delivery) -> tuple[str, str]:
    """Build the machine key in key-field order."""
    return delivery.site, delivery.slug


@ava.step
def build_submission(delivery: Delivery) -> Submission:
    """Build the event payload."""
    return Submission(body=delivery.body)


@ava.workflow(input=Delivery)
def route_delivery():
    """Open the article's machine if needed, then forward a submission to it."""
    started = ava.start_run(article_lifecycle, build_article())
    sent = article_lifecycle.send(
        build_key(),
        "submitted",
        build_submission(),
        idempotency_key=ava.input.delivery_id,
        when=has_body(),
    )
    started >> sent
    return started, sent
```

## Running it locally

```bash
ava dev flows/                                   # in another terminal
ava flow show article_lifecycle                  # Kind, key fields, states

# Start an instance. The same key again prints the same run id.
ava run article_lifecycle --input '{"site": "blog", "slug": "hello", "title": "Hello"}'

# Send an event, by key (values are JSON, so strings carry quotes) or by run id.
ava machine send article_lifecycle submitted --key site='"blog"' --key slug='"hello"' \
    --data '{"body": "long enough body now"}'
ava machine send submitted --run RUN_ID --data '{"body": "long enough body now"}'

ava run list --flow article_lifecycle            # TYPE RUN NAME DEFINITION STATUS NOTE
ava run history RUN_ID                           # transitions: from, to, event, source, entry
ava result RUN_ID --json                         # result of the closed instance
ava result RUN_ID --json --entry 1               # result of one completed state entry
ava run cancel RUN_ID
```

| Command | Options |
|---|---|
| `ava machine send MACHINE EVENT --key FIELD=JSON ...` | `--data JSON\|@file` (default `{}`), `--idempotency-key KEY` (default: random), `--connect HOST:PORT` (default `localhost:7433`) |
| `ava machine send EVENT --run RUN_ID` | Same options. Do not give the machine name with `--run`. |
| `ava run show RUN_ID` or `ava run show --flow MACHINE --key FIELD=JSON ...` | `--json`, `--connect` |
| `ava run history RUN_ID` | `--limit 1..100` (default 20), `--cursor`, `--connect` |
| `ava run retry RUN_ID --entry` | Retry an interrupted state entry; refused on a failed run. |
| `ava run retry RUN_ID --from [ENTRY]` | Failed or cancelled run: a new run of its key at that state entry (default the last), with its data. |
| `ava run links RUN_ID` | Parent and child runs. |

`ava machine send` prints the receipt as JSON. Exit code 1 with a one-line reason on refusal.

Read a reaction run with `ava run result RUN_ID --entry N --reaction M --json`.

To test a timer or an `every` tick without waiting, run under `ava dev` and fire the next one of an
instance:

```bash
curl -X POST -H 'content-type: application/json' -d '{}' \
    http://127.0.0.1:7435/api/v1/runs/RUN_ID/machine/timers:fire-next
```

Under `ava operator` this route answers `Timer fast-forward is available only in ava dev`.

## Rules

- `input` and `key` are required and keyword-only. `key` fields must be plain input fields (`str`, `int`,
  `bool`, dates, enums, plain nested models): no aliases, default factories or custom validators.
- Assign every `ava.state(...)` to its own local variable: `ValueError: each state must be assigned a
  unique builder-local name`. Pick names a reader understands; they are the state names everywhere.
- Exactly one `initial=True`: `ValueError: machine requires exactly one initial state`.
- A final state has no outgoing transition: `final state <name> has outgoing transitions`.
- A state must be able to do something: one that is not final and has no entry hook, no transition
  and no timer is refused with `state <name> can never do anything`.
- A state with no entry hook cannot have a zero-second deadline (`state <name> has no entry hook
  and a zero-second deadline`), wherever it leads; any positive delay is allowed. A state with an
  entry hook keeps `after(timedelta(0))`.
- `every` takes a `timedelta` of at least 1 minute (`a reaction interval in state <name> is under 60
  seconds`) or a five-field cron expression in UTC (`reaction cron '...' in state <name> is not a valid
  five-field expression`). A final state takes none: `final state <name> has reactions`.
- One transition per event name per state: `duplicate event transition in state <name>`.
- `ava.state` outside a machine function: `RuntimeError: ava.state must be used inside an @ava.machine
  builder`.
- A step that returns `ava.event(...)` must list the name in `emits=`. A workflow used as state work
  must repeat it: `@ava.workflow(emits=...)` equal to the `emits` of the step it returns.
- An internal event only triggers a transition declared on the same state: `internal event '<name>'
  not declared in <state> work emits`. An emitted or deferred event no state accepts is a discovery
  warning: `event '<name>' is accepted by no state`.
- An event the current state neither accepts nor defers is not an error: the receipt says
  `"status": "ignored"` and nothing happens. Check the receipt.
- On entering a state, inbox events it neither accepts nor defers are dropped.
- Event data must be a JSON object matching the transition's `payload` model: `Invalid event
  data: <field>: Field required`. With no `payload`, send `{}`.
- Sending to a closed instance fails with `run_closed`. A full inbox (64 events or 1 MiB) fails with
  `inbox_full`. The same idempotency key with different data fails with `idempotency_conflict`.
- Reuse the idempotency key when you resend the same event (a webhook delivery id). The duplicate is
  accepted once and reported with `"duplicate": true`.
- The entry hook and each reaction hold at most 64 steps each, counting mapped items.
- A decision state cannot be initial or final and takes no `on_entry`, `on_exit`, `every`, `on(...,
  run=)` or `after`: `decision state <name> cannot be the initial or a final state`, `a decision state
  runs no work, so it takes no reaction (run=)`, `a decision state takes no after(): give the decision a
  timeout and on_timeout`. It takes no `slug` and no step result as `show`.
- Every route value needs a transition: `decision state <name> has no transition for the answer
  verdict='approve'`. A timeout needs `on_timeout`: `decision state <name> has a timeout and no timeout
  answer: declare on_timeout`. `route` must name a `Literal`, `Enum` or `bool` field: `route 'feedback' of
  PlanReview must be a Literal, an Enum or a bool`.
- `route=` in a workflow is a `TypeError`; `ava.decision.map` in a machine function is a `TypeError`.
- A state's work may contain `ava.sleep` and `ava.decision`. Keep it short: no transition happens
  until the work ends. A local operator restart interrupts a state entry whose work is waiting on a
  decision; a decision state keeps waiting. Prefer the decision state when the answer chooses the
  next state.
- `machine.send` and `ava.start_run` inside a workflow need the operator. `Workflow.run()` raises
  `RuntimeError: Declared RUN/MACHINE nodes require a scheduler host`; use `workflow.test()`.
- A machine cannot be rerun from a step. Retry an interrupted state entry; once the run failed or
  was cancelled, start its key again for a fresh run, or retry it from a state it visited with
  `ava run retry RUN_ID --from [ENTRY]` (a new run of the key entered with that state's data;
  earlier runs stay readable by run ID, and sends by key reach the newest run). On Avalanche
  Cloud, `delta machine retry RUN_ID --from N` does the same.
- A step of a state's entry work that fails after its retries fails the run with that step's error
  (`ava run show` reports `failed`). `ava run retry RUN_ID --entry` refuses a failed run; it only
  retries an entry interrupted by an operator restart or that could not start, such as code that
  would not load. The run shows that error, and stays `waiting` until the retry.
- Calling `.test()` inside a running event loop raises `RuntimeError: use machine.test_async/asend/
  aadvance_time inside an event loop`.
- An exhausted stub fails with `NonRetryableError: stub exhausted for step <name>`: give one value per
  expected call.

## In the UI

- The machine is listed with the flows, kind `machine`, named after its function.
- State names everywhere (UI, `ava flow show`, `ava run history`) are the variable names from the
  machine function. Event names are the strings given to `.on(...)`. Choose both for a human reader.
- The steps of a state's work show name, docstring line and output like any step
  ([python-steps.md](python-steps.md)).
- A waiting instance has status `waiting`; `ava run list` notes `waiting on event`.
- A decision state is a gate on the graph: a pill with the prompt, and arcs labelled with the answers
  (the timeout's with its delay). While a run waits there the gate has a Decide button; it opens the
  time left, the shown data and a form built from the answer's fields. Name the fields for the reader.

## See also

- [workflows.md](workflows.md): the default DAG shape, discovery, `emits=`.
- [python-steps.md](python-steps.md): `emits=` on steps, `ctx.step_key`.
- [../orchestration/waits.md](../orchestration/waits.md): events and timers inside a DAG.
- [../orchestration/control-flow.md](../orchestration/control-flow.md): `ava.start_run`, `ava.call`.
- [../run/testing.md](../run/testing.md): test drivers and stubs.
- [../reference/ava-cli.md](../reference/ava-cli.md), [../reference/operator-api.md](../reference/operator-api.md): every command and route.
