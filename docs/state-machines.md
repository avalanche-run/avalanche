# State-machine authoring and local tests

`@ava.machine` traces a builder once into a static, Pydantic `MachineSpec`.
It does not execute state work during discovery. Assign each `ava.state(...)`
to a local variable; that variable is the state's stable name. A state's entry
hook is the work that runs each time the state is entered: an ordinary step or
workflow, given as `on_entry=` or as the first argument. Exactly one state is
initial; final states have no outgoing transitions. Each entry hook and each
reaction has at most 64 nodes, including bounded map children.

```python
from datetime import timedelta
import avalanche as ava

class Request(ava.BaseInput):
    id: int

@ava.step
async def work() -> None:
    pass

@ava.machine(input=Request, key=("id",))
def approval():
    waiting = ava.state(on_entry=work, initial=True)
    closed = ava.state(on_entry=work, final=True)
    waiting.on("approved") >> closed
    waiting.after(timedelta(days=1)) >> closed

m = approval.test(Request(id=42))
assert m.state == "waiting"
m.send("approved")
assert m.state == "closed"
```

The key consists of the named input fields, in order; the wire representation
is a JSON array. Derive it with `approval.key(Request(id=42))`, which validates
only those key fields (full input validation belongs to a new run). There is no separate formatted-key parser.
`approval.spec` is a JSON-only declaration: states reference work graphs,
transitions optionally declare a Pydantic payload schema, timers hold seconds,
and graph metadata carries retry policies, waits, maps and emissions.
Discovery rejects unknown targets, invalid initial/final states, undeclared
internal emissions, oversized state entries and a state that can never do
anything. An event accepted by no state produces
a non-fatal discovery warning.

## Entry hooks and states with no entry hook

`ava.state(on_entry=work)` and `ava.state(work)` mean the same; giving both is
refused. The entry hook runs on every entry, including the first entry into the
initial state and each time a state is entered again.

A state may have no entry hook: `ava.state()`. Entering it runs nothing. The
entry is recorded with no steps, the machine waits at once, and the state's data
stays what it was, so the next state with an entry hook receives it. Any state
may have none, the initial state included: an initial state with no entry hook
is a pure starting point that waits for its first event or deadline.

A final state takes only an entry hook. The run finishes once that hook has
succeeded, and the run result is the hook's return. If the hook returns an
event, the event is not routed anywhere and the run result is the data inside
it. A final state with no entry hook finishes the run at once with a null
result.

The [helpdesk example](../examples/helpdesk.py) starts idle and has both kinds
of final state:

```python
@ava.machine(input=Ticket, key=("ticket",))
def helpdesk():
    idle = ava.state(initial=True)
    handled = ava.state(on_entry=summarize, final=True)
    withdrawn = ava.state(final=True)
    idle.on("requested", payload=Request) >> handled
    idle.on("withdrawn") >> withdrawn
```

A state that can never do anything is refused when the machine is loaded, with
its name: a state that is not final and has no entry hook, no transition and no
deadline (`state NAME can never do anything`). The check looks at that state
alone; it does not prove that every state can be reached or left.

A state with no entry hook cannot have a zero-second deadline: `after(timedelta(0))`
would leave it at once, and two such states could switch back and forth as
fast as the host can save them. The machine is refused when it is loaded, with
the state's name, wherever the deadline leads; give it a positive delay. A
state with an entry hook keeps zero-second deadlines.

The local operator, `machine.test()` and Delta run these states.

## Work on a timer while the machine stays in a state

`state.every(interval, run=work)` adds a reaction: work that runs on a fixed
interval, or [on a cron schedule](#on-a-cron-schedule), while the machine stays
in the state. `run=` takes one step or
workflow, like the entry hook. A reaction does not leave or re-enter the state:
the entry hook is not rerun and `after()` deadlines keep their time, so "check
every 2 minutes, give up after 10" gives up after 10 minutes.

```python
@ava.machine(input=Build, key=("build",))
def poller():
    waiting_for_ci = ava.state(on_entry=start_ci, initial=True)
    passed = ava.state(on_entry=announce, final=True)
    gave_up = ava.state(on_entry=give_up, final=True)
    waiting_for_ci.every(timedelta(minutes=2), run=check_ci)
    waiting_for_ci.on("ci_passed") >> passed
    waiting_for_ci.after(timedelta(minutes=10)) >> gave_up
```

The [poller example](../examples/poller.py) is this machine.

- **Ticks.** The first tick is one interval after the state is entered, then one
  per interval on a fixed grid: `every(2 minutes)` ticks at entry + 2, + 4, + 6.
  The grid does not drift. Ticks stop when the state is left and start on a
  fresh grid when it is entered again.
- **Nothing interrupts running work.** A tick that falls while the state is busy
  (its entry hook or another reaction is running) is skipped, not queued. The
  next run of that reaction shows how many ticks were skipped before it.
- **After downtime.** A tick whose time passed while the operator was stopped
  runs once when it is back; the next tick is the next grid time. Missed ticks
  are not replayed.
- **Data.** The reaction's work receives the state's data, the value the entry
  hook received. That data does not change while the machine stays in the state;
  a reaction's return is kept with its run only.
- **Moving on.** If the work returns an event the state has a transition for
  (declared with `emits=`, as for an entry hook), the machine takes that
  transition and the event's data becomes the next state's data. A returned
  event never starts another reaction.
- **Failure.** Steps retry under their own settings. A reaction that still fails
  is recorded as failed and the run keeps going: the machine stays in the
  state, the next tick runs and `after()` keeps counting. There is no retry
  command for a reaction. A local operator restarted while a reaction runs
  records it as interrupted, does not replay it and carries on.
- **Order when the state becomes free.** A passed `after()` deadline first, even
  over an event a reaction has just returned; then the event returned by the
  work that just finished; then a due tick (ticks due at the same moment run
  one after the other, in the order written); then the oldest outside event.
- **Limits.** The shortest interval is 1 minute (`a reaction interval in state
  NAME is under 60 seconds`). A final state takes no reaction (`final state
  NAME has reactions`).

### On a cron schedule

`every` also takes a cron expression in the place of the interval:

```python
waiting_for_ci.every("0 9 * * 1-5", run=morning_report)  # 09:00 UTC, Monday to Friday
```

- The expression has five fields (minute, hour, day of month, month, day of
  week) and is read in **UTC**. There is no timezone option yet.
- The first tick is the expression's next matching time after the state is
  entered; each later tick is its next matching time. Entering the state at
  08:59:30 ticks at 09:00; entering it at 09:00:30 ticks the next day.
- Every other rule above is the same: a tick that falls while the state is busy
  is skipped and counted, a tick whose time passed while the operator was
  stopped runs once, and ticks stop when the state is left. A tick that falls
  while the entry hook is still running is skipped like any other, so a state
  entered a second before a matching time may miss that one.
- An expression that is not five valid fields, that never matches
  (`0 0 31 2 *`) or that uses a random member (`R`) is refused when the machine
  is loaded: `reaction cron '...' in state NAME is not a valid five-field
  expression`.
- A state may have several reactions, intervals and cron expressions together.
  Ticks due at the same moment run one after the other, in the order written.

## Handle an event without leaving the state

`state.on(event, payload=Model, run=work)` adds a reaction to an event: when the
event arrives, `work` runs and the machine stays in the state. It takes no
`>> target`; without `run=`, `on(...)` is a transition and needs `>> target`, as
before.

```python
@ava.machine(input=Ticket, key=("ticket",))
def support_desk():
    new = ava.state(initial=True)
    open_ = ava.state(on_entry=acknowledge)
    escalated = ava.state(on_entry=page_oncall, final=True)
    closed = ava.state(on_entry=close_ticket, final=True)
    new.on("open", payload=Opened) >> open_
    open_.on("comment", payload=Comment, run=triage)  # handled in open_
    open_.on("escalate") >> escalated                 # triage may return it
    open_.on("close") >> closed
    open_.after(timedelta(days=7)) >> closed
```

The [support desk example](../examples/support_desk.py) is this machine.

- **What the work receives.** The state's data first, then the event's data:
  `def triage(opened: Opened, comment: Comment)`. Work that declares one input
  receives only the state's data. The state's data is not replaced by the
  event's: the next event, tick or state sees the same data. Until a transition
  carries data, the state's data is the machine input, which the work takes
  through its `BaseInput` parameter: `def seen(case: Ticket, note: Note)` gets
  the machine input and the event's data.
- **Moving on.** To run work and then move, the work returns an event the state
  has a transition for (`emits=` on the step), as an entry hook does. A
  returned event never starts another reaction.
- **Failure.** A reaction that fails after its retries is recorded as failed;
  its event is used up, the machine stays in the state and the next event is
  handled normally. There is no retry command for a reaction.
- **Order.** Events wait in the inbox while the state's work runs and are taken
  in arrival order, whether they lead to a transition or to a reaction. A due
  tick runs before a waiting outside event, and a passed deadline goes first.
- **Limits.** One event is either a transition or a reaction of a state, not
  both (`event 'NAME' in state STATE is both a transition and a reaction`);
  `run=` with `>> target` is refused (`event 'NAME' in state STATE runs work in
  the state (run=), so it takes no >> target`); a final state takes no reaction.
- **Sending.** Send it like any event: `ava machine send MACHINE EVENT --key
  ... --data '{...}'`. The receipt says `accepted`, and the reaction run
  records it.

A reaction run is addressed as "entry N, reaction M": the Mth reaction run of
the Nth state entry. Read its result, or one of its steps, with
`ava run result RUN_ID --entry N --reaction M [--node NAME]`; see
[reading outputs](#read-run-state-entry-and-step-outputs).

The local operator, `machine.test()` and Delta run reactions, timed or to an
event.

## The exit hook

`ava.state(on_entry=start, on_exit=cleanup)` gives a state an exit hook: one step
or workflow that runs when the state is left. A state's hooks are its entry
hook, its reactions and its exit hook.

```python
@ava.machine(input=Ticket, key=("ticket",))
def shift_desk():
    waiting = ava.state(initial=True)
    working = ava.state(on_entry=take_seat, on_exit=release_seat)
    closed = ava.state(on_entry=close, final=True)
    expired = ava.state(on_entry=expire, final=True)
    waiting.on("assigned", payload=Agent) >> working
    working.on("reassigned", payload=Agent) >> working
    working.on("done", payload=Done) >> closed
    working.after(timedelta(hours=8)) >> expired
```

The [shift desk example](../examples/shift_desk.py) is this machine.

- **When it runs.** Once a way out of the state is chosen (a passed deadline,
  an event the state's work returned, or an outside event) and before the next
  state's entry hook. A state going back to itself (`reassigned` above) runs
  its exit hook, then its entry hook.
- **When it does not run.** A reaction never runs it, since the state is not
  left. Cancelling the run does not run it; a cancel while it runs cuts it
  short. A final state takes none (`final state NAME has an exit hook`).
- **What it receives.** The state's current data, the value its entry hook
  received, not the data of the event that caused the leaving.
- **What it cannot do.** It cannot change the destination: its return is
  recorded only, and exit work that declares events is refused when the
  machine is loaded (`exit work for state NAME declares events`).
- **Failure.** If it fails after its retries, the failure is recorded and the
  machine still enters the next state. There is no retry command. A cleanup
  that must succeed belongs in a state of its own, whose entry hook fails the
  usual way.
- **Meanwhile.** The state's deadlines and ticks have stopped. Outside events
  sent while it runs wait in the inbox and are seen by the next state.
- **Restart.** A local operator stopped while it runs records it as
  interrupted, does not replay it, and moves on into the next state.

The exit hook run is addressed as "entry N, exit". Read its result, or one of
its steps, with `ava run result RUN_ID --entry N --exit [--node NAME]`; see
[reading outputs](#read-run-state-entry-and-step-outputs). The operator UI lists
it on the state's card and on the timeline, just before the line that leaves
the state.

The local operator, `machine.test()` and Delta run the exit hook.

## A decision as a state

Inside a machine builder, `ava.decision(...)` declares a decision state: a state
that runs no work. Entering it shows a card to a person and waits; the answer
chooses the way out.

```python
class PlanReview(ava.Event):
    verdict: Literal["approve", "request changes"]
    feedback: str = ""

@ava.machine(input=Ticket, key=("ticket",))
def plan_review():
    plan = ava.state(on_entry=write_plan, initial=True)
    approve_plan = ava.decision(
        PlanReview,
        prompt="Approve this plan?",
        route="verdict",
        timeout=timedelta(days=3),
        on_timeout=PlanReview(verdict="request changes", feedback="No answer in 3 days."),
    )
    build = ava.state(on_entry=build_plan, final=True)
    dropped = ava.state(final=True)
    plan.on("planned") >> approve_plan
    approve_plan.on("approve") >> build
    approve_plan.on("request changes") >> plan
    approve_plan.on("withdrawn") >> dropped
```

The [plan review example](../examples/plan_review.py) is this machine.

- **One call, two places.** In a workflow, `ava.decision` is a step whose result
  is the answer ([waits](retries-and-waits.md#three-other-graph-level-waits)). In
  a machine builder the same call is a state. `outcome`, `prompt`, `timeout` and
  `on_timeout` mean the same in both. `route=` belongs to a machine only. `slug=`
  and a step's result as `show=` belong to a workflow only: the state is named by
  its variable. `ava.decision.map` stays a workflow call.
- **The way out.** `route=` names one field of the answer: a `Literal`, an `Enum`
  or a `bool`. Each of its values is an event of the state, taken by
  `approve_plan.on("approve") >> build`; a `bool` gives `"true"` and `"false"`.
  Every value needs a transition, or the machine is refused when it is loaded
  (`decision state NAME has no transition for the answer verdict='approve'`).
  `route=` may be left out when the answer has exactly one `Literal` field.
- **The card.** It shows the `prompt` and the data the state carries: what the
  transition into it carried (the plan above), or the machine input until a
  transition has carried data. `show=` takes a constant, a JSON value or a model,
  to show in its place.
- **What the next state receives.** The data the decision state carried,
  unchanged, then the answer:
  `def write_plan(ticket: Ticket, previous: Plan | None = None, review: PlanReview | None = None)`.
  This is how a reaction receives an event's data: a step that declares one data
  input receives only the state's data.
- **Timeout.** `timeout` is required; `None` waits until answered. A decision
  state with a timeout must declare `on_timeout`, or the machine is refused when
  it is loaded (`decision state NAME has a timeout and no timeout answer: declare
  on_timeout`). This is stricter than in a workflow, where a missing `on_timeout`
  fails the run: a machine may live for months, and one unanswered card should
  not fail it. When the timeout passes, the system answers with `on_timeout`,
  and that answer is routed like a person's. A zero-second timeout and `after()`
  on the state are refused; the timeout is the state's only deadline.
- **Outside events.** A decision state takes outside events like any state
  (`withdrawn` above). Leaving by one withdraws the card, and the next state
  receives no answer. An outside event named like a route value (`approve`) is
  ignored: only deciding takes those ways out.
- **Every entry asks again.** Each entry of the state has its own card and its
  own answer. A plan sent back twice leaves two answered cards and a third one
  waiting.
- **Limits.** A decision state cannot be the initial or a final state, and
  takes no entry hook, exit hook, reaction or `every()`. Any principal with
  `run:decide` on the run may answer; a decision names no approvers.

Answer it by the state's name:

```sh
ava run decide RUN_ID approve_plan '{"verdict":"request changes","feedback":"add tests"}' \
  --idempotency-key review-1
```

The name addresses the entry the machine is in now. One entry's card is
`e{entry}.{state}` (`e2.approve_plan`), the name the waits listing
(`GET /api/v1/runs/RUN_ID/waits`) and the receipts use; an entry that was left
refuses with `already_resolved_or_withdrawn`. Over REST it is `POST
/api/v1/runs/RUN_ID/decisions/approve_plan`, as for a workflow's decision, with
the same refusals. Repeating a request with the same idempotency key returns the
same receipt.

A machine waiting in a decision state is waiting, not running: on the local
operator the card, its deadline and its answers survive a restart, and nothing
needs a retry afterwards. A timeout that passed while the operator was stopped
answers once it is back. Under `ava dev`, `timers:fire-next` fires the timeout.
A [retry from a state](#retry-a-failed-or-cancelled-run-from-a-state) that an
answer led to hands that state its data and the answer again.

On Avalanche Cloud the card's address is `e{entry}._machine_decision`:
`delta runs decide RUN_ID e2._machine_decision --outcome '{"verdict":"approve"}'`.

The local operator, `machine.test()` (`m.decide("approve_plan", answer)`, and
`m.advance_time(...)` for the timeout) and Delta run decision states.

## Keys are a run feature

Ordinary workflows can opt into the same run identity:

```python
@ava.workflow(input=Request, key=("id",))
def notification():
    return work()

assert notification().key({"id": 42}) == (42,)
```

The ordered typed fields and key derivation are identical to machines. Hosts
start both through the normal run path and resolve run IDs or named
`--key field=value` arguments with the ordinary input-field parser. Existing
keys return the original run and ignore replacement non-key input/files; omitted
`key=` keeps independent ordinary flow starts. Discovery exports `key_fields` for
both kinds. The embedded runner refuses keyed workflows because it has no durable
identity index; use `.test()` for isolated authoring or a run-capable host such
as `ava operator`.

Key fields follow one portable contract (`avalanche.run_keys`) on the test host,
the local operator and deployed hosts: `str`, `int`, `float`, `bool`, `None`,
`UUID`, `date`, UTC `datetime`, enums (by value), tuples, sets and frozensets
(sorted canonically, independent of the hash seed), plain nested models and
plain unions or `Optional`. Existing list, dict and literal key shapes keep
their bytes. The decorator refuses a key field with custom validators or
serializers, aliases or alias generators, default factories, or an unsupported
type or model configuration, and the error names the field. Normalize business
values before the start and pass a plain identity field instead.

## Typed work events

A step declares `emits=("done", ...)` and returns
`ava.event("done", output)`, annotated `ava.Event[Output]`. A returned name not
in `emits` raises `NonRetryableError`, without spending retries on the same typo.
Downstream steps receive the typed output, not the event envelope. The machine
routes on the returned workflow event and carries its output into the next
state's unbound data parameter. The original machine input remains available
through `BaseInput` injection.

A workflow declares the same `emits` as its returned node. The returned node need
not be the last node to execute: the PR review example returns the review while
also waiting for `post_summary`. `@ava.workflow(output=Model)` validates the
workflow output (the event's data for an event-returning workflow).

`ava.Event` is also the base for typed decision answers. The previous decision
base was renamed without an alias. `OutcomeUnknownError` is different: an
external effect may have succeeded even though its reply was lost, so its name
and uncertainty policy are unchanged. Local state entries reuse the existing decision
and reconcile controls; `m.decide(node, answer)` resumes a parked
local decision without replaying verified work. When the answer chooses the next
state, declare [a decision as a state](#a-decision-as-a-state) instead of a
decision inside a state's work.

## Run-to-completion and external events

`state.on("changed", payload=Changed)` validates external payloads against that
model. Without `payload=`, the body must be empty. Events accepted by the current
state are buffered while its work runs, then consumed after the whole state entry
finishes. Unlisted events are ignored. `defer=["changed"]` opts into buffering
for a later state. On transition the inbox drops events the new state neither
accepts nor defers. `m.waits.facts` exposes ignored/dropped local inbox facts.

A state's `after(timedelta(...))` timer starts on entry and is cancelled on exit.
`m.advance_time(duration)` advances a fake clock; no wall-clock sleep or worker
is needed. Exhausted step retries fail the instance. `on_uncertain="hold"`
continues to park for a human reconciliation rather than automatically replaying
an uncertain external effect.

## Artifact payloads, replay and retention

Event payload models may declare `File`, `Directory`, lists or nested models,
just like run inputs. Send preserves native models until host admission; dumping
JSON references alone does not upload, authorize, copy or retain their contents.
The host must use the normal upload/reference path and bind accepted payloads
into the target run before issuing a receipt, including deferred events. A host
that has not implemented uploads must explicitly refuse them, never accept an
unusable reference. The in-memory test host can bind locally registered references;
it is not durable artifact storage.

The local operator passes File and Directory values to another run, as child
input or in an event, by reference: the recipient binds the same file or folder,
and nothing is restaged, exported or copied. Local references are not snapshots;
the file or folder must stay on disk, as for flows. A replayed start or send
binds nothing new. Event payloads, including deferred ones, are validated
against the receiving model before acceptance; a missing reference or a
mismatched file digest is rejected.

An existing key is resolved after authorization and validation of key fields only.
Replacement input/files are ignored, not retained or applied; only a new key needs
complete input/artifact validation. General machine reruns and from-step reruns
are unsupported; a failed or cancelled run can be retried from one of its states
(below). Interrupted-state-entry repair is a new state entry in the same
state/run, not replay.

### Fresh start of a failed or cancelled key

A key belongs to one current run. While that run is unfinished or succeeded, a
start of the key returns it. Once it ended `failed` or `cancelled`, the next start
of the key is a fresh run from the initial state, with the new input. This is
the same rule for every keyed run, machine or keyed workflow:

```sh
ava run code_review --input '{"repo":"acme/api","pr":7}'   # run_a, fails
ava run code_review --input '{"repo":"acme/api","pr":7}'   # run_b: a fresh start
ava run show run_a                                          # still readable
```

Key-addressed reads and sends (`ava run show --flow M --key ...`,
`ava machine send M --key ...`) resolve to the newest run of the key; earlier
runs stay readable by run ID. Event idempotency spans every run of the key: a
send repeated after a fresh start with the same idempotency key returns the
earlier receipt with `duplicate=true` and is not delivered to the new run.
Avalanche Cloud follows the same rule, but checks only the run just before
the newest one: a repeat of an event that a run two or more fresh starts back
accepted is delivered to the newest run.

### Retry a failed or cancelled run from a state

A failed or cancelled run can be retried from a state it visited, instead of
starting its key over from the initial state. The retry is a new run of the
same key (a fresh start): it enters the chosen state with the data that state
was entered with and the run's original input, using the current definition.
By default it starts at the run's last state, the one that failed:

```sh
ava run retry run_a --from      # run_c: enters run_a's last state again
ava run retry run_a --from 2    # or state entry 2 of run_a, with its data
```

The failed run stays as it is, readable by its ID. The two runs name each other:
the new run's head has `retry_of` (`run_id`, `entry`) and the failed run's head
has `retried_by`. The failed run's queued events, timers and receipts are not
carried over; idempotency still spans the key's runs, as for a fresh start.
Over the API: `POST /v1/runs/{run_id}/machine/retries` with `{}` (the last state entry)
or `{"entry": N}`, answering `{"run_id": ...}`.

Only the key's newest run can be retried, and only while it is `failed` or
`cancelled`; a retry is refused with `run_not_retryable`, `run_not_newest`,
`entry_not_visited` (a state entry the run never reached), or `state_missing`
(the state is no longer in the definition). A run recorded before Avalanche
kept each state's data offers only its last state
(`entry_data_not_recorded` for the others).

On Avalanche Cloud, `delta machine retry RUN_ID --from N` does the same (leave out
`--from` for the last state), and the run page offers **Retry from this state** on
each state entry. Over the API it is `POST
/v1/orgs/{org}/projects/{project}/machines/{machine}/instances/{key}/retries` with
`{"run_id": ..., "entry": N}`, both optional.

Key-to-run identity survives the expiry of terminal evidence under the host's
normal retention policy: reads return `read_state="expired"`, not an empty
history masquerading as success. Live inputs and deferred payloads must remain
reachable for the life of their run. No fixed retention duration is promised.

## Test controls

The [PR lifecycle example](../examples/pr_lifecycle.py) exercises the review,
amend, review-again, merge and final-state history with
`stub={ai_review: [ava.event(...), ava.event(...)]}`. Other work actually runs.
A depleted stub fails rather than silently calling the real effect.

- `m.state`: current stable state name.
- `m.send(name, payload=None)`: a local external event; receipt reason is
  `accepted` or `ignored`.
- `m.history`: Pydantic entries with `state`, `event` and `source` (`internal`,
  `external`, `timer`, or `None` for the final entry).
- `m.advance_time(timedelta(...))`: fake-clock advancement. It fires due
  deadlines and runs due ticks under the same rules as the operator. A deadline
  that has passed wins over a tick, and a tick that is late runs once, so move
  the clock one interval at a time to see each run of a reaction.
- `m.reactions`: every reaction run so far, oldest first, each with `state`,
  `entry`, `number`, `work`, `tick_at`, `skipped_ticks`, `outcome`
  (`succeeded` or `failed`), `returned_event`, `result` and, for a failed
  run, `error`.
- `m.decide(name, answer)`: answer the decision state the machine
  waits in, by its name, or a decision inside the current state's work, by its
  slug. `m.waits.snapshot()` lists the cards.
- `m.exits`: every exit hook run so far, oldest first, each with `state`,
  `entry`, `work`, `target` and `event` (where the machine went, and why),
  `outcome` (`succeeded` or `failed`), `result` and, for a failed run, `error`.
- `m.handle`: the existing local run controls, receipt/idempotency boundary and
  terminal result/failure.

The test driver is native async and creates no threads. In async code, use
`m = await machine.test_async(...)`, `await m.asend(...)` and
`await m.aadvance_time(...)`. A synchronous `send` called by active state work
only queues the event; it never re-enters the driver.

## Declared machine operations

An instance is a run: starting it belongs to the normal run-start path,
`ava run <machine> --input ...`, with the same file/directory inputs as flows.
The host derives the key from the input and returns the existing run for an
existing key. The local operator executes machines through this same run path;
see [Run locally](#run-locally).

Inside a workflow, `ava.start_run(target, input)` starts either a flow or a
machine through the same declared run operation. `machine.send` declares the
only machine-specific operation. Neither performs worker HTTP calls or requires
worker credentials. Arguments, including a catalog-name target, may be node futures.

```python
@ava.workflow
def router():
    started = ava.start_run(approval, Request(id=43))
    sent = approval.send((43,), "approved")
    started >> sent
    return sent

run = router().test()
assert run.handle.result().status == "accepted"
```

`ava.call(target, input, *, timeout=None, when=True)` declares a start plus a
workerless wait and returns the child's typed final output. It is a graph
operation, **not** an awaited function. A state entry can call a flow or another
machine, including a different key of its own definition. A machine call waits
until the instance closes; its queued events continue to follow ordinary inbox
rules. The target object is captured by name without eagerly building its graph.

```python
from datetime import timedelta

@ava.workflow
def review_and_wait():
    verdict = ava.call(approval, Request(id=45), timeout=timedelta(days=7))
    return verdict
```

The returned future can feed ordinary steps or be a workflow's return value.
`when=False` returns `None` without starting or waiting; the run view shows the
call as a skipped step with the reason `when=False`, counted in the run's skipped
steps. Nothing after it is skipped and the run's status is unchanged. Calls propagate
`child_run_failed`, `child_run_cancelled`, or `child_run_timeout` with the child
run ID and stop dependent work. Timeout leaves the child running. Self-instance
waits (`child_run_self_wait`) and wait cycles (`child_run_wait_cycle`) are refused.
Cancelling the caller cancels only runs it created, not keyed runs it attached
to. The local operator stores waits and links in SQLite, restores parked callers
after restart (a crash or SIGINT/SIGTERM; stopping the operator cancels
nothing), and exposes both link directions with `ava run links RUN_ID --json`
and `GET /api/v1/runs/RUN_ID/links`. A child still executing at restart fails,
and its caller receives that failure. The operator UI shows the run tree (see
[Operator UI](#operator-ui)). Delta runs the same calls.

`ava.start_run` returns `ava.RunStart(run_id, key, created, read_state)`. An
unkeyed flow has `key=None`; a key may resolve to an `expired` run
whose terminal history/artifacts have been removed by normal retention.
`send` returns a node whose output is `ava.MachineEventReceipt`, containing
`receipt_id`, event `key`, `accepted_at`, `duplicate` and `status` (`accepted` or
`ignored`). Omitting a declared send's `idempotency_key` uses that node's stable
`RunContext.step_key`, so retries keep the same delivery identity. Defer/drop
remain later inbox facts, not additional receipt statuses.

Both operations accept `when=bool_or_future`. The scheduler first resolves a
strict boolean: false skips other argument validation and host calls and yields
`None`. It satisfies ordering edges but does not implicitly skip children. A
consumer of a conditional result must handle `None`; separate predicates express
start vs send (and false/false for irrelevant deliveries). This is not Python
branching on a future. The [local router example](../examples/pr_lifecycle.py)
uses two explicit predicates. For dynamic catalog-name targets, register test
implementations with `workflow.test(targets=(flow_builder, machine, ...))`.

`workflow.test()` and `await workflow.test_async()` execute these operations
against an isolated in-memory host, sharing the machine transition reducer.
These are authoring/test facilities, not restart durability. The operator parks
RUN and MACHINE nodes and performs their operations on its host; no step executor
or tenant credential is used. Bare embedded `workflow.run()` still refuses these
nodes without that host. `machine.run()` is not an instance execution API.

Outside a workflow, send to an already started instance with an explicit host:

```python
async def approve(host: ava.MachineHost):
    return await approval.send(
        approval.key(Request(id=44)), "approved",
        idempotency_key="delivery-44", host=host,
    )
```

The host implements async `send(machine, key_or_run_id, event, payload, idempotency_key)`
only. `Machine.start`, `MachineStart` and a host-start API do not exist. The
scheduler handles declared starts through its ordinary run path. The standalone SDK
does not select a host, read hosted environment settings, or ship a hosted HTTP
client. This breaks 0.20.x callers using API URL/token/organization/project,
deployment or retry transport kwargs: start through the run path and send with
`host=`. Outside a workflow, sends must provide their own replay identity.
Transport retry policy belongs to the explicit host; see
[host retries](http-retries.md).

The decorator and discovery spec no longer accept formatted-key templates.
Remove that argument from 0.20.x declarations. Hosts address instances by run ID
or named key fields parsed with the ordinary flow input-field parsing; the SDK
only derives keys from validated input with `Machine.key(input)`.

## Run locally

Save the [approval example](../examples/approval.py) as `approval.py`. Its input
is `{"ticket":44}`; an `approved` event carries `{"reviewer":"Ada"}`. It runs
`pending -> cooling -> done`, with a two-second real timer in `cooling`.

```sh
ava operator approval.py
# In another terminal, using the same operator:
ava run approval --input '{"ticket":44}'
# Prints a run ID. Repeating it returns that run, unless it failed or was cancelled.
ava machine send approval --key ticket=44 approved \
  --data '{"reviewer":"Ada"}' --idempotency-key approval-44
ava flow list
ava flow show approval           # `ava flow get` is equivalent
ava run list --flow approval
ava run show RUN_ID
ava run history RUN_ID --limit 20
ava result RUN_ID --wait --output-dir ./approved-result
```

### Read run, state entry and step outputs

```sh
ava run result RUN_ID --json                       # final output, after closure
ava run result RUN_ID --entry 1 --json              # completed entry's return
ava run result RUN_ID --entry 1 --node inspect_1 --json
ava run result RUN_ID --entry 1 --reaction 2 --json # a reaction run's return
ava run result RUN_ID --entry 1 --reaction 2 --node check_ci_1 --json
ava run result RUN_ID --entry 2 --exit --json       # the exit hook run's return
```

The same commands read ordinary flows; omit `--entry` for a flow step.
`--reaction M` selects the Mth reaction run of the entry and needs `--entry`;
`--exit` selects the entry's exit hook run, needs `--entry` and is refused with
`--reaction`.
`ava result` is equivalent to `ava run result`. `--wait` waits for the selected
result, so reading a completed state entry does not wait for the machine to close.
Without `--json`, use `--output-dir PATH` to explicitly download artifacts.

Operator REST serves the same document at
`GET /api/v1/runs/RUN_ID/result?entry=1&node_id=inspect_1`, with `reaction=2`
for a reaction run. `GET /api/v1/runs/RUN_ID/machine/entries/1/reactions` lists
an entry's reaction runs, newest first and in pages, and
`.../reactions/2` returns one with its record and steps. With `exit=true` the
route reads an entry's exit hook run; `.../machine/entries/2/exit` returns that
run with its record and steps, and the entry's own document names it under
`exit` when it has one. The machine view
(`GET /api/v1/runs/RUN_ID/machine`) carries `next_tick`, the time of the
current state's next tick, next to `due`.
The document has `run_id`, nullable `entry` and `node_id`, `version: 1`, and
`value` in the shared result codec. Models use JSON aliases; tuples have a tuple
kind; sets are canonical ordered lists. File and Directory values carry references,
not inline bytes. A successful null return is a scalar null value; a missing,
unfinished or failed result is an error, never a fabricated null.

Completed state entry/step outputs survive an operator restart and expire with the
run's retained details. Outputs discarded by older operator versions cannot be
reconstructed from display previews.

Delta uses `delta runs result RUN_ID --json` with the same selectors and shape,
and `GET /v1/orgs/ORG/projects/PROJECT/runs/RUN_ID/result`. A flow deployment
must carry its explicit return declaration: redeploy older flows to enable final
run-result reads. Existing per-step `/outputs` reads remain available. Machine
state entry results stay readable after state-entry compaction through bounded archive reads.

Use `ava machine send approved --run RUN_ID` when the run ID is available;
this form omits the machine name because the run already identifies it.
`--key` is repeated for multiple key fields. Values use the ordinary flow-input
JSON field grammar: numbers stay numbers, booleans stay booleans, and strings
must be JSON quoted (for example `--key 'repo="acme/api"'`). `--data @event.json`
reads a JSON payload from a file. It does not upload an artifact; a declared
File or Directory field takes an existing reference, such as one returned by
another run. `ava run` retains the ordinary `--file FIELD=PATH` and
`--dir FIELD=DIR` input facilities. Captured input belongs to the original
run. All state entries of an instance share one directory folder, kept across operator
restarts, so a later state entry sees earlier edits, as flow steps do. Repeating an
existing key validates the key first, then returns the existing run without
replacing its input or claiming new files.

Definition and run lists display a TYPE column (`flow` or `machine`); detail
prints Kind. Machine definition detail includes states and key fields from
discovery. Add `--json` for machine-readable output: definitions carry `kind`,
run lists carry it on each run, and run snapshots carry `summary.kind`. Run
kind comes from persisted run metadata, even when the latest definition has
changed or the retained evidence has expired. History is paged; continue with
the returned `next_cursor` using `--cursor`.

A send returns `receipt_id`, `key` (the delivery's idempotency key),
`accepted_at`, `status` (`accepted` or `ignored`), and `duplicate`. Retrying the
same event/body/key returns the same receipt with `duplicate=true`, even after
the run finishes or its key was started afresh. Reusing the key with different JSON is a conflict. Admission
is not consumption: deferred, consumed and dropped events are later facts.

`after()` uses an absolute UTC deadline from state entry. It never interrupts
unfinished state entry work. The shared reducer chooses final completion first, then
the earliest expired timer, a returned internal event, and the first consumable
external event; a due tick of a timed reaction comes after a returned event
and before an external event. A state transition cancels its remaining timers
and stops its ticks. `ava dev` additionally enables the run-owned
`timers:fire-next` control, which fires whichever is next, a deadline or a
tick; the normal operator refuses it.

The database retains machine runs, state entry snapshots, receipts, inbox and timers.
Restarting while waiting re-arms the original deadlines; overdue timers fire
once through the transition transaction, in deadline order. Restarting in the
middle of state entry work stops its old process and marks that state entry `interrupted`
with an unknown outcome; so does entry work that cannot start, for example because its
code does not load. The run then names the cause: in the UI, as `error` of the machine in
REST and gRPC, and as the run's `error_message`. A step of the entry
work that fails after its retries is a known outcome: the run fails with that step's
error. An interrupted entry does **not** repeat side effects automatically:

```sh
ava run retry RUN_ID --entry  # explicit new entry, same run/key/state
ava run cancel RUN_ID         # also works while parked on a timer/event
```

Check an uncertain external effect before retrying. General machine reruns are
not supported; cancel the run, then start its key again for a fresh run, or retry
it from a state with `ava run retry RUN_ID --from [ENTRY]`.
Ordinary unfinished flow runs still fail on restart rather than resume (P10).
Finished decision cards and receipts remain readable after restart, including
cards from earlier machine state entries. The waiting card of a
[decision state](#a-decision-as-a-state) survives too, with its deadline. Stored records have no automatic expiry;
normal state pruning/deletion removes retained data but keeps the key-to-run
link, and history reads explicitly report `expired`. Removing the database
itself is a destructive identity reset.

Each state entry imports the latest source code on disk and records the operator's
catalog revision. Only a successfully loaded definition without the run's current
state produces `needs_attention` with `state_missing`. Restore that state and run
`ava run retry RUN_ID --entry` to resume without redoing its completed work or
changing the run/key. If the state is intentionally retired, cancel the run and
start the key again: a cancelled run's key starts afresh.

A missing/renamed file or symbol, import error, or build error is different:
waiting runs stay `waiting`, with reason `definition_unavailable` and an error
summary in the event facts. No transition executes against a last-valid catalog
while the definition is unavailable. Original timers remain armed; source loading
is retried on sends (including receipt replays), timer delivery, explicit retry,
and operator restart, even when source watching is off. Only the affected
machine's unavailable definition triggers loading; unrelated broken files do not
cause reloads on a healthy machine's path. The owner coalesces loading to one
catalog refresh per loop pass and a shared minimum interval of one second.
Commands share a refresh completed after they arrived; a newer repair command
waits in a timed queue until the next allowed refresh, without sleeping on the
owner thread or blocking unrelated commands. A successful read is usable during
backoff, and closing a run or removing its catalog entry drops stale retry state.
Without watching, timer retries share exponential backoff per machine definition
(not per keyed run): one second, doubling to a 60-second cap. Send, explicit retry
and restart bypass that timer backoff, subject only to the shared minimum interval.
With watching, catalog reload wakes waiting runs directly, including those without
timers; unavailable timers do not poll discovery. Restoring the source clears the
reason and resumes the same run/key; overdue timers keep their original deadlines,
retain reducer priority and fire once in deadline order.

Sends during definition loss durably queue their JSON and return an `accepted`
ingress receipt before any processing. The restored definition validates queued
payloads before consumption. Invalid payloads produce a visible `rejected` fact
with the validation error; events not accepted/deferred by the restored state
produce an `ignored` fact. Receipts remain replayable, and valid/deferred events
follow the ordinary reducer/inbox rules. Admission still does not promise a
transition. If source loading fails during validation, the event stays queued.
Source-lookup races also leave the event queued with `definition_unavailable`,
without stopping the operator. Recovery uses one heap
wake per run, backing off from one second to 60 seconds even without a user timer
or while watching. Original timer deadlines are unchanged. If source becomes
unavailable again, source backoff or the watcher also gates that recovery wake.
A validation subprocess that exits nonzero, dies by signal or times out (60 s)
has a separate durable budget: three failures per receipt, with the same
backoff, then no automatic retries, so a hung validator holds the host for at
most three timeouts. The run's reason is then `validation_retry_limit` (run
detail in REST, gRPC `GetRunSnapshot` and `ava run show`), and its facts name the
receipt and the failure. The receipt and inbox row remain; restart does not reset
the failure count. The inbox is consumed in receipt order, so events queued behind
a capped event wait for it. After repairing the source, `ava run retry RUN_ID
--entry` resets the budget and validates the queued event again; it does not
start a new state entry on a waiting run.
A state entry that already started but fails to prepare remains `interrupted` and
requires explicit retry; restoring a definition never replays uncertain work.
A retry while source is still unavailable creates no new state entry and now fails
with `definition_unavailable`; a loaded graph without the current state fails
with `state_missing`. This corrects the former successful no-op: CLI exits
unsuccessfully, REST returns 409 and gRPC returns FAILED_PRECONDITION, each with
the reason. An interrupted run retains its unknown-outcome protection until a
successful explicit retry. A send queued on such a run while its state is absent
records `state_missing`, not `definition_unavailable`.

Editing a timer delay does not move an already-entered state's deadline; the
new delay applies on the next entry. Local state entries are therefore different from
Delta, where an instance remains pinned to its starting deployment. Application
environment comes from the operator; see [self-hosting environment files](
../README.md#application-environment-for-self-hosters).

### Operator UI

A machine run is a run: `ava operator` opens it on the normal run page. The
runs panel (titled Runs) lists it by its key label. The bottom pane has two
tabs, Logs and Timeline. The Timeline lists, in time order: each state entry entered
and left (with the arc it took), the state entry's steps, events received (accepted,
deferred, ignored, dropped, delivered) with their send receipts, timers armed,
fired or cancelled, waits, a cancel and the outcome. What the run waits for now
(its timer, deferred events, open waits) stays pinned on top, and Send event
stays in the run controls.

A state that has reactions lists them as rows on its card ("on entry:
start_ci", "every 2 min: check_ci", "cron 0 9 * * 1-5: morning_report"), and
the current state counts down to its next tick. The Timeline has one line per reaction run under its state entry,
with its outcome, duration, skipped ticks and returned event. A state entry's
step view has a selector: the entry hook, or one of its reaction runs; clicking
a reaction's line selects it.

A [decision state](#a-decision-as-a-state) is drawn as a gate: a pill with its
prompt, and arcs labelled with the answers (the timeout's answer with its
delay). While a run waits there the gate has a Decide button, and the Timeline
pins the waiting decision on top. Decide, or a click on the gate, opens the
decision in the side panel: the time left, the reviewed data and the form.

Hover an entry to light up its state and arc on the graph; click a state on
the graph to show only its entries. A state-entry row's Steps action opens that
state entry's steps; Logs shows its step logs, which the Logs tab also lists for the
whole run, labelled by state entry. Flow runs have the same tab with their steps,
waits, retries and outcome.

Selecting a state entry's step shows its typed output in the step panel's Run I/O
tab, read from the result route, as for a flow step. Under the run list, the
selected run appears between its parents and its children (from `ava.call` and
`ava.start_run`), with status and time ago; flow and machine runs look the same.
A call or start node on the graph links to its child run.

### Run-owned transport

The browser REST prefix is `/api/v1`. Start/list/show/cancel use the normal run
routes, not a separate machine start or list product. A run snapshot includes
`machine_json`; discovery includes `machine_spec_json`.

- `POST /runs/{run}/machine/events/{name}`: JSON body and `Idempotency-Key`,
  returns the receipt with HTTP 202.
- `GET /runs/{run}/machine`: current state/state entry, accepts, absolute `due`,
  pending events and the most recent 100 receipts.
- `GET /runs/{run}/machine/history?limit=20&cursor=...`: bounded transitions.
- `GET /runs/{run}/machine/entries/{entry}`: scoped snapshot, qualified nodes,
  entry/exit clocks, catalog revision and transition.
- `GET /runs/{run}/machine/entries/{entry}/events?limit=20&cursor=...`: bounded
  event facts. An empty page can still have a continuation.
- `POST /runs/{run}/machine/entries:retry`: explicit interrupted-state-entry repair.
- `POST /runs/{run}/machine/timers:fire-next`: dev-only timer control; fires the
  next deadline or tick, or a decision state's timeout.
- `POST /runs/{run}/decisions/{state}`: answer the decision state the machine
  waits in (`e{entry}.{state}` for one entry's card); `GET /runs/{run}/waits`
  lists the cards.
- `GET /runs/{run}/machine/entries/{entry}/reactions?limit=20&cursor=...`: the
  entry's reaction runs, newest first.
- `GET /runs/{run}/machine/entries/{entry}/reactions/{reaction}`: one reaction
  run with its record and steps.
- `GET /runs/{run}/result?entry=&node_id=`: typed run, state entry or step result.
- `GET /runs/{run}/links`: native parent and child links.

The gRPC `ControlMachine` method carries these typed operations as JSON, next
to ordinary `StartRun`, `CancelRun`, `GetRunSnapshot` and `ControlWait`. These
are local APIs, not an authentication boundary: keep the operator on loopback
or behind an authenticated trusted proxy.
