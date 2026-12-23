# Move a local project to Avalanche Cloud

Take workflows that already run on the local operator and host them, so they run without your
machine. The workflow code stays the same. What changes is everything the code was borrowing
from the machine: its files, its logins and its environment.

## When to use it

- The workflows pass under `ava dev` or `ava operator` and should now run for a team, on a
  schedule, or on a public webhook.
- To start a project from nothing, read [getting-started.md](../getting-started.md) first.
- To host everything on your own server instead: [self-hosting.md](../run/self-hosting.md).

## What moves and what stays

| | Moves with a deploy | What to do |
| --- | --- | --- |
| Workflow code and locked dependencies | Yes | Nothing |
| Cron schedules declared in code | Yes, and they are on at once | Turn them off locally first (step 4) |
| Webhooks declared in code | Yes, with a new public URL | Give senders the new URL |
| Environment variables and keys | No | Declare and set each one |
| Accounts stored with `ava connect` | No | Connect them again with `delta connect` |
| Schedules switched on or given an input only on the operator | No | Set them again in the console |
| Run history, logs and traces | No | Keep `.avalanche/` to read them with `ava dev` |
| Runs in progress, waits and state machine instances | No | Let them finish, or start them again |

There is no command that imports local history or state.

## Steps

### 1. Check that nothing depends on your machine

Each step runs in its own sandbox. Look for, and replace:

| In the code | Replace with |
| --- | --- |
| A path on your disk shared by two steps | An `ava.Directory` passed to both, or an `ava.File` value. See [inputs-and-files.md](../building-blocks/inputs-and-files.md). |
| A file outside the project folder | Move it into the project, or pass it as a run input |
| A command-line login (`gh`, `claude`, a cloud CLI) | An API key in a declared variable |
| `localhost` services | An address the internet can reach |
| A dependency with no binary wheel, or a local path in `pyproject.toml` | A released package with a wheel |
| A step that can run for more than an hour | Several steps |

Steps have 60 seconds by default, 600 for `ClaudeAgent` and `OpenAIAgent` steps. Raise a
slower step under `[tool.delta.timeouts.<flow-slug>]` ([cloud.md](../run/cloud.md#step-timeouts)).

### 2. Install the CLI and sign in

`ava init` already added the CLI. In another project, first set `requires-python = ">=3.13,<3.14"`
in `pyproject.toml`: the CLI needs Python 3.13, and `uv add` fails if the project allows an older
one.

```bash
uv add --dev trampoline-delta
uv run delta login          # a person completes this in a browser
```

### 3. Declare the variables and write their cloud values

```toml
# pyproject.toml: flow slug = the names it receives
[tool.delta.env]
price-orders = ["OPENAI_API_KEY", "ORDERS_API_URL"]
```

A name that is not declared never reaches a step. Put the values in `.env.production`:

```bash
# .env.production
OPENAI_API_KEY=sk-...
ORDERS_API_URL=https://orders.example.com
```

It holds only the values the hosted runs should use. Never commit it: add `.env*` to `.gitignore`.
Do not deploy yet.

### 4. Turn off the local schedules, deploy and run once

Deploying turns on the schedules declared in code, and one that is on in both places runs twice.
So turn them off on the local operator first, while it is running:

```bash
uv run ava schedule list                 # "enabled": true is on
uv run ava schedule disable SELECTOR     # its "selector", such as flows.py::price_orders
```

Then create the project, deploy once with the variables, and start a run:

```bash
uv run delta init                     # creates the project and links it in avalanche.toml
uv lock && uv sync                    # after init, which can change the dependency settings
uv run delta deploy --env-file .env.production
RUN=$(uv run delta runs start price-orders --input '{"order_id": "A1", "quantity": 4}')
uv run delta runs get "$RUN" --json
```

`delta init` starts nothing. The deploy stores each variable in the file as a secret of the project.
Commit `avalanche.toml`. Compare the result with a local run of the same input before you go on.

#### Or deploy from the local web UI

A person can do this step without commands. With `trampoline-delta` in the project (step 2),
`AVALANCHE_CLOUD_UI=1 ava dev` can deploy from the project's page (a preview: without that
variable the web UI shows no Deploy):

1. Turn off the project's schedules on its **Schedules** tab.
2. Select **Deploy**, beside the tabs. It asks to connect to Avalanche Cloud and to link
   the project when that is not done yet.
3. Read the confirm screen: the cloud project, the flows, the declared names with no value in the
   cloud, and the schedules that turn on. Then confirm.
4. Select **Set env values** and set the missing names in the console.

The web UI sends no value, so runs of a flow with a missing name fail until it is set, those of a
schedule that turns on too. To give the first deploy its values, use `--env-file` as above.

To change a variable later, use `uv run delta env set NAME --secret`, with the value on stdin. It
needs the project, so it works only after `delta init`.

### 5. Move the webhooks, then stop the local operator

```bash
uv run delta webhooks get FLOW        # the new public URL
```

Give each webhook's sender the new URL, and stop the local operator once its last run has
finished. Keep using `ava dev` to change and test the workflows, then `delta deploy`.

## Rules

- Deploying turns on the schedules declared in code. Deploy when you are ready for them to run.
- Turn off a schedule on the local operator before the deploy that turns it on in the cloud.
- Give the first deploy its variables with `--env-file`, so the first scheduled run has them.
- Run `delta init` before the first deploy. Without a terminal to confirm in, `delta deploy` does not
  create a project, and `delta env set` needs one.
- Never commit `.env*` files or copy them into code or `avalanche.toml`. `delta deploy` leaves them out.
- `delta login` needs a person. An agent asks the user to run it.
- An agent deploys with `delta deploy`. The web UI's Deploy button is for a person.

## See also

- [cloud.md](../run/cloud.md): everything that differs from local, limits, and commands.
- [delta-cli.md](../reference/delta-cli.md), [debugging.md](debugging.md#avalanche-cloud).
