# Avalanche Cloud

Avalanche Cloud is the managed runtime for Avalanche workflows. You deploy a project with the
`delta` CLI; the cloud runs each step durably in its own sandbox, and a web console shows
flows, runs and traces. The workflow code is the same code that runs on the local operator.

Avalanche Cloud is in **private preview**: it serves only organizations that have been
enabled. For any other organization the API and CLI answer 503
`durable_runs_org_unconfigured` and the console shows "Avalanche Cloud is in private preview".

## When to use it

- Use it when runs must survive restarts, run on a schedule or a public webhook without a
  machine of your own, or be shared with a team in a console.
- Use the local operator to develop and to test: [local.md](local.md). Deploy only what
  already runs locally.
- To host everything yourself, use `ava operator`: [self-hosting.md](self-hosting.md).
- To move a project that already runs locally:
  [move-to-avalanche-cloud.md](../guides/move-to-avalanche-cloud.md).

## Interface

The CLI is the `delta` command of the `trampoline-delta` package. `ava init` adds it to the
project's `dev` dependency group, so `uv run delta ...` works in an initialized workspace.
Every command and flag is in [../reference/delta-cli.md](../reference/delta-cli.md).

### Sign in

| Command | Meaning |
| --- | --- |
| `delta login` | In a terminal, opens a browser. With no terminal (an agent), prints `https://cloud.avalanche.run/device` and a code, and waits up to 15 minutes for a person to approve it there. |
| `delta login --start`, `delta login --finish` | The same code sign-in in two calls, for an agent whose commands time out. |
| `delta login --no-browser` | Prints a sign-in URL and waits for a pasted response. Automatic over SSH or without a display. |
| `delta auth status`, `delta auth whoami` | Show the sign-in state and the account. |
| `delta logout` | Sign out. |
| `DELTA_TOKEN=...` or `--token` | A bearer token for automation, instead of a login. |

An agent signs in with `delta login`: show the person the printed page and code, ask them to open it in a browser signed in to Avalanche Cloud, check the code and approve, and keep the command running until it prints `Signed in as ...`. If your commands time out first, run `delta login --start`, relay the page and code, then `delta login --finish` (re-run it after a timeout).

### Organization, project, deployment, flow

| Object | What it is |
| --- | --- |
| Organization | The account boundary: members, permissions, org-level variables. ID like `org_...`. |
| Project | One deployed codebase (one `pyproject.toml`). ID like `proj_...`. Linked to a folder by `[cloud]` in `avalanche.toml`. |
| Deployment | An immutable build of the project's source and locked dependencies. ID like `dpl_...`. |
| Flow | One discovered `@ava.workflow` or `@ava.machine` in a deployment, addressed by its flow slug. |

There are no separate environments (staging, production) inside a project. Use two projects.

The flow slug is the workflow function name, lowercased, with every run of characters
outside `a-z0-9` replaced by `-`: `price_orders` becomes `price-orders`. Two workflows that
map to the same slug fail the deploy with `Flow slug collision`.

`avalanche.toml`, the [project file](../reference/project-layout.md#avalanchetoml), at the
project root. It links the folder to its project (`[cloud]`), and `delta deploy` and
`delta build` take three settings from it: the flow paths (`flows`), the variables each flow
declares (`[env]`) and the step time budgets (`[timeouts]`). `ava dev` reads the same `flows`
list, so both scan the same files. Commit it.

```toml
flows = ["src"]

[cloud]
organization = "org_..."
project = "proj_..."
api_url = "https://api.avalanche.run"

[env]
price-orders = ["OPENAI_API_KEY", "MODEL_NAME"]

[timeouts.price-orders]
default_s = 300
```

`delta init` writes the `[cloud]` table (so does the first `delta deploy`, after a person
confirms creation at a terminal, and a first `ava connect`). An existing `avalanche.toml` keeps
everything else. A folder without one gets the file with a `flows` list: the paths given with
`delta init --flow-path`, else the files and folders that import Avalanche (`src` when none does
yet). At a terminal you confirm that list once; without one it is used and printed. The link is
overridden by `--org` / `--project` / `--api-url`, then by `DELTA_ORG` / `DELTA_PROJECT` /
`DELTA_API_URL`. `delta clone` links the clone in `avalanche.toml` when the deployed project has
one.

`delta.toml` is the older file. A project that has it and no `avalanche.toml` works unchanged
and keeps its link there; nothing moves or deletes it.

```toml
org = "org_..."
project = "proj_..."
api_url = "https://..."
python = ".venv/bin/python"

[flows]
paths = ["src"]
```

| Key | Meaning |
| --- | --- |
| `org`, `project`, `api_url` | The older place of the link. Not used when `avalanche.toml` has a `[cloud]` table. |
| `python` | Project interpreter used to discover flows (default `.venv/bin/python`; also `DELTA_PROJECT_PYTHON`). |
| `execution_env` | Default execution environment name (also `--execution-env`, `DELTA_EXECUTION_ENV`). |
| `[flows] paths` | Project-relative folders to search for flows. The older place: `flows` in `avalanche.toml` replaces it. |

The other older places still work too: `[tool.delta.env]` and `[tool.delta.timeouts]` in
`pyproject.toml`. Each setting is decided on its own: when `avalanche.toml` holds it, that wins
and the deploy prints `Note: ... is ignored` for the older place; when `avalanche.toml` leaves it
out, the older place is used.

### Deploy

```bash
uv lock                      # the deploy needs an up-to-date uv.lock
uv sync                      # and the project environment, to discover flows
uv run delta deploy          # from the project root
uv run delta deploy --json   # machine-readable result
```

What `delta deploy [PATH]` does:

1. Resolves the project: the folder's link, else `--project ID`, else an existing project named
   `--name` or `[project].name`. With no match it offers to create one, only in an
   interactive terminal; with `--json` or without a terminal it fails with guidance.
2. Discovers flows with the project's Python. No flow found: `No Avalanche workflows were
   discovered for deployment.`
3. Freezes the project folder (not the git index), builds a wheelhouse from `uv.lock` for
   the runtime's platform, uploads both, and finalizes the deployment.
4. Makes the new deployment current for its flows and turns on their code-declared schedules
   and webhooks.

It prints the deployment ID, one line per flow (`- <flow-slug>: <workflow name> (<file>)`) and a
link to the project in the console. Give the user that link.

The local operator's web UI deploys too, without the CLI's `--env-file`: **Deploy** on the project's
page, in preview, when `ava dev` starts with `AVALANCHE_CLOUD_UI=1`. See [move-to-avalanche-cloud.md](../guides/move-to-avalanche-cloud.md#or-deploy-from-the-local-web-ui).

| Related command | Meaning |
| --- | --- |
| `delta init [PATH] [--org] [--project] [--name] [--flow-path P]` | Create or bind a project and write its link to `avalanche.toml` without deploying. Also adds `litellm` to `[tool.uv] exclude-dependencies`. |
| `delta projects list`, `rename NAME`, `delete [--yes] [--wait]` | List, rename, or permanently delete a project and all its data. |
| `delta flows list`, `delta flows get FLOW` | Flows and the deployment each one currently runs. |
| `delta deployments list`, `get DPL` | Finalized deployments. |
| `delta deployments promote DPL [--flow SLUG] [--yes]` | Make an older deployment current again. |
| `delta deployments rollback --flow SLUG [--yes]` | Point a flow at the newest deployment older than its current one. |
| `delta clone PROJECT [DIR] [--deployment DPL]` | Fetch a project's deployed source into a new folder bound to it (one commit, no history). |

### Change a deployed flow

A deployment is immutable: to change a flow, deploy again.

- With the repository and a `delta` session: edit, run it locally, then `uv run delta deploy`.
- Without the code: `delta clone PROJECT` fetches the deployed source into a folder bound to
  the project; edit there, then `delta deploy`.
- Without a `delta` session: use the hosted connector, [connector.md](connector.md).

`delta deploy` makes the new deployment current for its flows.
`delta deployments rollback --flow SLUG` goes back.

### Variables and secrets

A deployed step sees only the variables its flow declares. Declare names in `avalanche.toml`,
then set values with the CLI.

```toml
[env]
price-orders = ["OPENAI_API_KEY", "MODEL_NAME"]   # flow slug = names it receives
```

`[tool.delta.env]` in `pyproject.toml`, with the same content, is the older place and still
works.

```bash
uv run delta env set OPENAI_API_KEY --secret < key.txt        # project scope (default)
uv run delta env set MODEL_NAME --flow price-orders --value-file model.txt
uv run delta env set REGION --org < region.txt
uv run delta env list
uv run delta env unset MODEL_NAME --flow price-orders
uv run delta deploy --env-file .env.production                # set every name, then deploy
```

| Rule | Detail |
| --- | --- |
| Scopes | `--org`, `--project` (default), `--flow SLUG`. |
| Value source | stdin, or `--value-file`. Never a command-line argument. |
| `--secret` | Encrypts the value; `env list` never returns it. |
| Names | `[A-Z][A-Z0-9_]{0,127}`, not starting with `DELTA_`. At most 64 names per flow. |
| `--env-file` | A UTF-8 dotenv file: at most 128 variables, 128 KiB, 8 KiB per value, no `$` interpolation. Each name is stored as a project-scoped secret; names no flow declares are stored but not injected, with a warning. |
| `[tool.delta.env]` as a list | Allowed only when the project has exactly one flow. `[env]` in `avalanche.toml` always names the flow. |

Accounts for integrations are separate: `delta connect` lists the integrations the flows
declare, `delta connect NAME` stores an account. See [integrations.md](../connect/integrations.md).

### Step timeouts

```toml
[timeouts.price-orders]                # in avalanche.toml; the key is the flow slug
default_s = 300                        # every ordinary step of this flow
steps = { format_receipt_1 = 900 }     # one step, by node ID
```

`[tool.delta.timeouts.price-orders]` in `pyproject.toml` is the older place and still works.

| Step kind | Default budget |
| --- | --- |
| Ordinary step, `PredictRLM` agent step, classifier step | 60 seconds |
| `ClaudeAgent` or `OpenAIAgent` agent step | 600 seconds (not changed by `default_s`; name the node in `steps`) |
| Maximum for any step | 3600 seconds (`step_timeout_exceeds_runtime_max` above it) |

### Run and inspect

```bash
RUN=$(uv run delta runs start price-orders --input '{"order_id": "A1", "quantity": 4}')
uv run delta runs get "$RUN" --json        # status, each step's attempts and error code
uv run delta runs events "$RUN" --json     # event stream, one JSON object per line
uv run delta runs result "$RUN"            # the run's result
uv run delta runs result "$RUN" --node format_receipt_1
uv run delta runs download "$RUN" --out ./out
```

| Command | Meaning |
| --- | --- |
| `delta runs start FLOW --input JSON [--file FIELD=PATH] [--dir FIELD=DIR] [--deployment DPL] [--sid ID]` | Start a run on the flow's current deployment; prints the run ID. `--input` is required (use `{}`), except with `--rerun-of`. `--sid` makes a retry of the same request return the same run. |
| `delta runs start FLOW --rerun-of RUN --from SLUG [--only] [--input JSON]` | Rerun from a step, reusing earlier results. |
| `delta runs list [--flow] [--status] [--deployment] [--after RUN]` | Runs of the project. |
| `delta runs get RUN`, `history RUN`, `events RUN` | Snapshot, machine transitions, event stream. |
| `delta runs result RUN [--node NODE_ID] [--entry N]`, `outputs RUN`, `artifacts RUN`, `download RUN` | Results and files. |
| `delta runs cancel RUN` | Cancel. |
| `delta runs send-event RUN KEY --data JSON\|@file`, `delta runs decide RUN INVOCATION --outcome JSON` | Answer waits and approvals. |
| `delta runs links RUN`, `children RUN`, `parent RUN` | Child and parent runs. |
| `delta machine send [MACHINE] EVENT (--run RUN \| --key FIELD=VALUE) [--data JSON]` | Send an event to a state machine run. |
| `delta schedules list\|get\|disable`, `delta webhooks list\|get` | Inspect triggers declared in code. |
| `delta tui [--flow] [--run] [--read-only]` | The terminal UI against the cloud; interactive. |

All of these accept `--json`, `--org`, `--project`, `--api-url`, `--token`.

### Webhook deliveries

`delta webhooks get FLOW` prints the flow's public URL. A `POST` with a JSON object starts a run.

| Answer | Meaning | What the sender does |
| --- | --- | --- |
| `202`, `state: started` | A new run started; the body has its `run_id`. | Nothing. |
| `202`, `state: pending` | No run can start right now. The call is kept and starts later, for up to a day. `run_id` may be `null`. | Nothing. |
| `200` | This delivery already started a run; the body has that `run_id`. | Nothing. |
| `5xx`, `429`, or no answer | Treat it as not delivered. It is not kept. | Send it again, with the same key. |
| Any other `4xx` | The delivery was refused. No run started, and it is not kept. | Fix the cause first, then send it again. |

Every accepted answer has a `call_id`. For a pending call,
`GET /v1/orgs/ORG/projects/PROJECT/webhooks/FLOW/calls/CALL_ID` says whether it still waits, started
a run, or was given up. The run of such a call shows when the call arrived. A call is given up after a
day, or when its flow no longer has the webhook. `delta webhooks get FLOW` and the flow's page in the
console count those calls and list the last ones, with the reason but without the body.

Up to 200 calls per webhook and 1,000 per organization are kept, each up to 256 KB. Beyond that the
sender gets an error and must send the call again.

**The key.** Send an `Idempotency-Key` header with a value of your own for each delivery, and the
same value when you send it again. For 7 days, the same key on the same URL never starts a second
run. This matters when an answer is lost: the run may have started, and the repeat then returns
its `run_id`. Without the header, every `POST` that is accepted starts a run of its own, also when a
sender repeats it.

- 1 to 128 characters: letters, digits and `. _ ~ : / + = -`. Anything else gets `422`.
- Without `Idempotency-Key`, the `webhook-id` header is used, then GitHub's `X-GitHub-Delivery`.
- A workflow with its own `key=` goes by that [run key](../orchestration/retries.md#run-keys)
  instead: a repeat returns the key's run, but starts a new one if that run failed or was cancelled.

```bash
curl -X POST "$WEBHOOK_URL" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: order-812-paid' -d '{"order_id": 812}'
```

**GitHub does not send a failed delivery again by itself**
([GitHub's docs](https://docs.github.com/en/webhooks/using-webhooks/handling-failed-webhook-deliveries)).
It also counts a delivery as failed when no answer comes within 10 seconds. You can send it again
for 3 days. It keeps its `X-GitHub-Delivery`, so the key above works without any setup:

- By hand: in the repository, **Settings** > **Webhooks** > the webhook > **Recent deliveries** >
  the delivery > **Redeliver**
  ([steps](https://docs.github.com/en/webhooks/testing-and-troubleshooting-webhooks/redelivering-webhooks)).
- By API: list the deliveries, then redeliver each one whose `status` is not `OK`
  ([repository](https://docs.github.com/en/rest/repos/webhooks#redeliver-a-delivery-for-a-repository-webhook),
  [organization](https://docs.github.com/en/rest/orgs/webhooks#redeliver-a-delivery-for-an-organization-webhook)).

```bash
gh api --paginate "repos/OWNER/REPO/hooks/HOOK_ID/deliveries" \
  --jq '.[] | select(.status != "OK") | [.id, .guid, .delivered_at, .status] | @tsv'
gh api -X POST "repos/OWNER/REPO/hooks/HOOK_ID/deliveries/DELIVERY_ID/attempts"
```

## Example

A project that already runs under `ava dev`, deployed and run once:

```bash
uv run delta login                       # prints a page and code; a person approves
uv lock && uv sync
uv run delta init                        # creates the project and links it in avalanche.toml; commit it
printf '%s' "$OPENAI_API_KEY" | uv run delta env set OPENAI_API_KEY --secret
uv run delta deploy
uv run delta flows list
RUN=$(uv run delta runs start price-orders --input '{"order_id": "A1", "quantity": 4}')
uv run delta runs get "$RUN" --json
```

```toml
# pyproject.toml
[tool.avalanche]
flow_targets = ["flows"]

[tool.delta.env]
price-orders = ["OPENAI_API_KEY"]

[tool.uv]
exclude-dependencies = ["litellm"]
```

## What differs from local

| Topic | Local operator | Avalanche Cloud |
| --- | --- | --- |
| Where steps run | Processes on your machine, your files and logins available | Each step in its own sandbox; nothing from your machine |
| Files between steps | Any local path works | Only an `ava.Directory` passed to the steps, or `ava.File` values. See [inputs-and-files.md](../building-blocks/inputs-and-files.md). |
| Environment | The operator's environment | Only names declared in `[tool.delta.env]` and set with `delta env set` |
| Code in use | Reloaded when a file is saved | Fixed per deployment; `delta deploy` again to change it |
| Restart | In-flight flow runs fail | Runs are durable |
| Step time | No limit | Budget per step, 3600 seconds at most |
| Flow addressing | Function name or `file.py::name` | Flow slug (`price-orders`) |
| Schedules | Start disabled; `ava schedule enable` | On as soon as the flow is deployed. Turn one off in the console, or with `delta schedules disable SCHEDULE_ID --expected-revision N` (ID and revision from `delta schedules list --json`); the choice survives later deploys |
| Webhooks | `http://127.0.0.1:7434/webhooks/...` | A public URL per flow: `delta webhooks get FLOW`. See [webhook deliveries](#webhook-deliveries). |
| Dependencies | Whatever the environment has | Hash-locked binary wheels from `uv.lock` |
| Access | No authentication | Sign-in, organizations, permissions |

## Limits

| Limit | Value | Error |
| --- | --- | --- |
| Step budget | 60 s default, 3600 s maximum | `step_timeout_exceeds_runtime_max` |
| Steps in one flow | 192 | refused at deploy |
| One uploaded input file (`--file`) | 64 MiB | upload refused |
| Project source at deploy | 20,000 files, 25 MiB per file, 128 MiB in total | named in the deploy error |
| Variables | 64 names per flow; dotenv file 128 variables, 8 KiB per value | `env_declaration_invalid`, `environment_*` |
| Dependencies | Must have a locked binary wheel for the runtime; no local or editable paths, no source-only packages | `dependency_sdist_only:<name>`, `dependency_platform_unsupported:<name>` |
| Pending file uploads | Capped per organization, by count and bytes | `file_upload_pending_count_limit`, `file_upload_pending_bytes_limit` |

## Rules

- Make the flow pass locally first; a deploy does not run your code, it only discovers it.
- Commit `pyproject.toml`, `uv.lock` and `avalanche.toml`. `Dependencies require uv.lock. Run uv
  lock and retry.` means the lock is missing or stale.
- The deploy freezes the working folder as it is, committed or not. It leaves out `.git`,
  `.venv`, `venv`, caches, root-level `build`/`dist`, every `.env*` file, and paths matched
  by the project's `.gitignore` files. It also leaves out symbolic links under a dot folder
  at the project root (`.claude`, `.agents`) and names them; a link anywhere else stops the
  deploy.
- Never put a secret in code, in `avalanche.toml` or on a command line. Use `delta env set NAME
  --secret` with stdin.
- Declare every variable a flow reads in `[tool.delta.env]`. A value that is set but not
  declared never reaches the step.
- Write nothing next to your code at run time: the deployed package is read-only. Share
  files between steps through an `ava.Directory` parameter; use `/tmp` for scratch.
- Pass values and relative names between steps, never absolute paths.
- Split work that needs more than an hour into several steps.
- Do not rely on local logins (`claude`, `gh`, cloud CLIs). Use API keys as declared secrets.
- `delta deploy` never renames a project and never creates one silently. In automation pass
  `--project ID` (find it with `delta projects list`).
- A run addresses the flow slug, not the Python name: `delta runs start price-orders`.
- Sign in with `delta login` and relay its page and code to the person; never ask for a
  password or a token in chat.
- Built-in integrations and named connections are not available on every account yet. See
  [integrations.md](../connect/integrations.md).

## In the UI

- The console shows the same flow and run views as the local web UI: graph, step cards with
  the first docstring line, inputs and outputs, logs, agent traces.
- Projects, deployments, variables and integrations have console pages; everything on this
  page is also reachable with the CLI, except what
  [templates-and-sharing.md](templates-and-sharing.md) lists as console-only.

## See also

- [local.md](local.md), [self-hosting.md](self-hosting.md), [templates-and-sharing.md](templates-and-sharing.md),
  [connector.md](connector.md).
- [../reference/delta-cli.md](../reference/delta-cli.md), [../reference/project-layout.md](../reference/project-layout.md).
- [../building-blocks/inputs-and-files.md](../building-blocks/inputs-and-files.md),
  [../connect/triggers.md](../connect/triggers.md), [../connect/integrations.md](../connect/integrations.md).
- [../guides/debugging.md](../guides/debugging.md).
