# CLI reference

The supported command is `ava`, installed with `avalanche-ai`. Run it in the
project environment with `uv run ava`. Every command supports `-h` / `--help`.
Invoking without a subcommand prints help and returns `2`; argument-parser errors
also exit with status `2`.

Commands operate on local-development workflows. See [workflow declarations](workflows.md),
[inputs and context](inputs-context.md), and [file/directory values](files-directories.md)
for the Python values submitted or retrieved through the CLI.

## `ava init [--editable-deps]`

Initialize an empty working directory using the packaged bootstrap script.
`--editable-deps` clones Avalanche and PredictRLM for editable development instead
of using only published packages. This command installs dependencies; it is not
a read-only project inspection. It creates `start_flow`, a starter workflow of
three plain Python steps that runs without an API key, and a `README.md` that explains
how to run it and how to add an agent step. It returns the bootstrap script's exit status.

## `ava operator [FLOW ...] [options]`

Discover workflows, serve gRPC and local webhooks, watch source changes, and by
default serve the browser UI and REST API.

| Argument | Default | Meaning |
| --- | --- | --- |
| `FLOW ...` | Workspace configuration | Python file/directory targets; accepts `alias=path` roots. Discovery imports Python modules, so use narrow trusted paths, not `.` over an arbitrary repository. |
| `--host` | `127.0.0.1` | gRPC listener host. Non-loopback use requires an external trusted, authenticated boundary. |
| `--port` | `7433` | gRPC port. |
| `--webhook-port` | `7434` | Local webhook HTTP port. |
| `--web-port` | `7435` | Loopback browser UI and REST API HTTP port. |
| `--allow-host NAME` | None | Another host name that web and webhook requests may use, such as a tunnel's public name. Repeat it for more names. Without it, only localhost names are answered; any other gets `403`. |
| `--no-web` | Off | Disable the browser/REST listener, leaving gRPC and webhook operation. |
| `--login-port` | `7436` | Loopback port a [browser login](../integrations.md#log-in-through-the-browser) comes back to. It is listened on only while a login is waiting. |
| `--log-level` | `WARNING` | Terminal log threshold: `DEBUG`, `INFO`, `WARNING`, `ERROR`; input is case-normalized. |
| `--discovery-timeout SECONDS` | `60.0` | Positive finite maximum duration of a discovery scan. |
| `--prepare-timeout SECONDS` | `60.0` | Positive finite time a run may take to load its flow file; a run past it fails with `flow_load_timeout`. |
| `--schedules-enabled` | Off | Start with every discovered cron schedule enabled, for this start only. Otherwise each schedule starts as it was last turned on or off, kept in the state database; a schedule never turned on starts disabled. |
| `--state-db PATH` | `.avalanche/operator/state.db` | SQLite file that holds the operator's state (runs, step states, logs, events, traces, evaluations, the result index and schedules), relative to the folder the command starts in; result bundles and input files go in folders next to it. `:memory:` uses a throwaway database. Only one operator can use a file at a time; a second one fails at startup. A file written by a newer Avalanche version is refused. See [what survives a restart](#what-the-operator-keeps-across-restarts). |

### Target configuration

Explicit positional targets take precedence. With none, the nearest
`avalanche.toml` in the working directory or its parents supplies them through
its required `flows` list, whose paths are relative to the file and stay inside
its folder:

```toml
flows = ["src/workflows", "src/report.py"]
```

Older projects keep the list in the nearest `pyproject.toml` that sets it. In
one folder, `avalanche.toml` wins:

```toml
[tool.avalanche]
flow_targets = ["src/workflows", "reports=src/report.py"]
```

Relative configured paths resolve against that file's directory, not the shell's
working directory. Empty, invalid, or inaccessible targets fail rather than
falling back to scanning the current directory. With no configuration at all,
`ava operator` fails too, and `ava dev` [waits for a project](#ava-dev-flow--options). An alias names a configured
root used in canonical workflow selectors.

A target belongs to the project whose folder holds it, else to a project named
after the target's folder. A folder that is in no project but holds several
`avalanche.toml` files starts every one of them, in one process and one Python
environment. `ava flow list` shows each flow's project and its name there, the
same name as on Avalanche Cloud; two flows with one name in a project stop startup.

## `ava dev [FLOW ...] [options]`

Start the operator and browser/REST listener, open the browser, watch workflows,
and stop owned services on exit. Uses the same target selection and local
execution as `operator`.

With no `FLOW` and no project file in the working directory or its parents,
`ava dev` starts the projects below the working directory: every folder with an
`avalanche.toml`. There may be none yet; the flow list is then empty. A project
added, changed or removed while it runs is picked up without a restart. Files
outside every project are never scanned. The IDs of these flows start with the
project, `orders-src/orders.py::price_orders`, so another project never changes
them.

It looks for projects up to four folders below the working directory, in at most
4,000 folders, nearest first. It skips dot folders, `node_modules`, caches and
virtual environments, folders it may not read, and symbolic links. When there are
more folders than that, or more than the system lets it watch (on Linux
`fs.inotify.max_user_watches`), it logs one warning that starts with
`Too many folders to watch` and says what is not picked up, and keeps serving the
projects it found. Start it in your project folder instead.

| Option | Default | Meaning |
| --- | --- | --- |
| `--port` | `7433` | Local gRPC listener port. |
| `--web-port` | `7435` | Local browser/REST port. |
| `--allow-host NAME` | None | Another host name that web and webhook requests may use, such as a tunnel's public name. Repeat it for more names. Without it, only localhost names are answered; any other gets `403`. |
| `--login-port` | `7436` | Loopback port a browser login comes back to. |
| `--log-level` | `WARNING` | `DEBUG`, `INFO`, `WARNING`, or `ERROR`. |
| `--discovery-timeout SECONDS` | `60.0` | Positive finite discovery deadline. |
| `--prepare-timeout SECONDS` | `60.0` | Positive finite time a run may take to load its flow file. |
| `--schedules-enabled` | Off | Start with every cron schedule enabled, for this start only; not saved in the state database. |
| `--state-db PATH` | `.avalanche/operator/state.db` | SQLite file that holds the operator's state (runs, step states, logs, events, traces, evaluations, the result index and schedules), relative to the folder the command starts in; result bundles and input files go in folders next to it. `:memory:` uses a throwaway database. Only one operator can use a file at a time; a second one fails at startup. A file written by a newer Avalanche version is refused. See [what survives a restart](#what-the-operator-keeps-across-restarts). |

Unlike `operator`, `dev` has no `--host`, `--webhook-port`, or `--no-web` options.
Its local webhook port is `7434`. Startup reports discovery, gRPC readiness, and
browser/REST endpoints. Ctrl-C initiates cleanup of owned services. Startup or
shutdown failure returns a nonzero status.

### What the operator keeps across restarts

`ava operator` and `ava dev` keep their state in the `--state-db` file and four
folders next to it: `results/` (result bundles), `input-files/` (uploaded run input
files; the ones a run used are kept with it), `schedule-inputs/` (copies of files
a schedule's input uses) and `step-outputs/` (each successful step's saved return
value and copies of its files). A step whose files cannot be copied, such as more than
2 GiB of file content, is marked not reusable and its run carries on. After a restart, including a crash or `kill -9`, the run
list, each run's step states, logs, agent and classifier events, traces and
evaluations, `ava result RUN_ID`, each schedule's on/off state, input and last
trigger, and the accounts connected with [`ava connect`](#ava-connect-name-options)
are as they were. Connected clients reload them on their own.

Each run and schedule keeps the project of its flow. The first start after an
upgrade from a version that did not store it finds the project from each one's
flow file. A run whose flow file is gone may stay without a project.

A schedule stays with its flow when the flow's ID changes, for example because
you added an `avalanche.toml` or moved the flow file: the next start finds the
flow by its file and function, or else by its project and flow name, and keeps
the on/off state, input and last run. Runs missed while the operator was stopped
are not made up. When a schedule is on and its flow is not found, startup logs a
warning and keeps the schedule stored until the flow is back. To stop the
warning, turn that schedule off with the command it names, `ava schedule disable`
and the old ID.

A run that was unfinished when the operator stopped is **not resumed**: the next
start stops any of its processes still running, then marks the run and its
unfinished steps failed with "Operator restarted before the run finished; it was
not resumed". An evaluation still pending is marked failed the same way.
`--schedules-enabled` applies to one start only and is not saved.

Startup fails with an error when another operator uses the database, when the
database was written by a newer Avalanche version, or when a stored schedule's
input file is missing (restore the file, or run
`ava state clear --include-schedules` to forget the schedules). It only warns
about result bundles that do not match the index, and never serves them.

Nothing expires: no time limit and no size limit. Use [`ava state`](#ava-state-command-options---state-db-path)
to see and clear what is kept. The database and folders are local, unencrypted
files that hold step inputs, tool outputs, logs and results as recorded; keep
them on a local disk and out of version control. There is one operator per
database, with no authentication or shared store.

## `ava web [options]`

Serve the browser UI and REST/gRPC-Web proxy for an **already running** operator;
it does not start a second workflow engine.

| Option | Default | Meaning |
| --- | --- | --- |
| `--connect HOST:PORT` | `localhost:7433` | Upstream operator gRPC address. |
| `--host` | `127.0.0.1` | HTTP listen host. |
| `--port` | `7435` | HTTP listen port. |
| `--allow-host NAME` | None | Another host name that browser and REST requests may use, such as a tunnel's public name. Repeat it for more names. Without it, only localhost names are answered; any other gets `403`. |
| `--trusted-proxy` | Off | Explicitly acknowledge that non-loopback browser access is protected by a trusted proxy; does not implement authentication itself. Requests may then use any host name. |

Browser UI is at `/`; REST endpoints at `/api/v1`; interactive documentation at
`/api/docs`; OpenAPI JSON at `/api/openapi.json`.

Every page of the browser UI has an address, so you can reload it, go back, or
send its link to someone who can reach the operator:

| Address | Page |
| --- | --- |
| `/projects/PROJECT` | A project: its flows. |
| `/projects/PROJECT?tab=runs` | The project's runs. `&status=failed` keeps the runs with one status. |
| `/projects/PROJECT?tab=schedules` | The project's cron schedules, each with its switch. |
| `/projects/PROJECT?tab=dataflows` | The project's data flows, each with its Refresh button. |
| `/projects/PROJECT?tab=deployments` | Says that runs here use the code in the project's folder. |
| `/projects/PROJECT?tab=settings` | The integrations the project's flows declare. `&section=env` lists the names they declare under `[env]` and whether each is set in the operator's environment, never a value. |
| `/projects/PROJECT/flows/FLOW` | A flow, by its name: `price-orders`. |
| `/projects/PROJECT/runs/RUN_ID` | A run. |
| `/activity` | The runs of every project. `?status=failed` keeps the runs with one status. |
| `/workspaces` | The workspaces. `?workspace=NAME` shows one with its versions and files. |
| `/integrations` | The integrations the flows declare. |
| `/dataflows` | The data flows. |

`/` lists the projects. With one project it opens that project, and with none it
says how to create the first one.

## `ava run FLOW [options]`

Submit one run to an existing operator and print its run ID. Submission does not
wait for workflow completion. `FLOW` is the flow's name (`price-orders`), its
function name (`price_orders`) or the operator's canonical selector
(`file.py::price_orders`).

| Option | Default | Meaning |
| --- | --- | --- |
| `--project NAME` | Omitted | Project of the flow, for a name that flows of several projects have. Without it such a name is refused and their selectors are listed. |
| `--connect HOST:PORT` | `localhost:7433` | Operator address. |
| `--input JSON` | Omitted | JSON **object** for the declared `BaseInput` model. |
| `--context JSON` | Omitted | JSON **object** for declared run context. |
| `--file FIELD=PATH` | None; repeatable | Read local bytes and attach a top-level `File` input. |
| `--dir FIELD=DIR` | None; repeatable | Send a local directory to the operator, which keeps a copy in its own store, and pass that copy as a top-level `Directory` input. Symbolic links and special files are refused. |
| `--rerun-of RUN_ID` | Omitted | Rerun this finished, failed or cancelled run. Needs `--from`. |
| `--from SLUG` | None; repeatable | With `--rerun-of`, a step to run again. Steps after it run too. |
| `--only` | Off | With `--rerun-of`, run only the `--from` steps. |

The same field cannot be supplied by JSON, a file attachment, and/or a directory.
Invalid JSON, assignment syntax, duplicate fields, or an operator submission error
fails the command; it does not silently omit inputs. Successful submission returns
`0`; handled parsing/submission errors return `1` and print their message to stderr.
Submission success does not mean the input/context models have validated or the
workflow has succeeded. Syntactically valid object JSON with missing required
fields or invalid model values can receive a run ID and exit status `0`, then fail
the asynchronous run. Inspect the run outcome, for example with
`ava result RUN_ID --wait --output-dir PATH`, before treating it as successful.

With `--rerun-of`, earlier steps reuse their saved outputs and the source run's input,
context and files are reused; `--input`, `--context` and `--file` replace only the fields
they name. Unlike a normal start, the command waits for the checks. A rerun that cannot
work starts nothing: the command returns `1` and prints every problem and the earliest step
to rerun from. See [Reruns](reruns.md).

## `ava result RUN_ID --output-dir PATH [options]`

Download a successful terminal result. This is separate from run submission.

| Argument / option | Default | Meaning |
| --- | --- | --- |
| `RUN_ID` | Required | Submitted run identifier. |
| `--output-dir PATH` | Required | **New**, nonexistent destination directory; parent is a caller-owned local namespace. Existing destinations are not overwritten. |
| `--connect HOST:PORT` | `localhost:7433` | Operator address. |
| `--wait` | Off | Wait for a nonterminal run before attempting retrieval. |
| `--timeout SECONDS` | `300.0` | Positive finite wait limit, used with `--wait`; validated even without that flag. |

Writes result metadata and file/directory outputs into the new destination,
then prints JSON metadata rather than binary contents. Existing destinations are
not overwritten. Failed, cancelled, unavailable, or still-running results cannot
be downloaded as successful results. Success returns `0`, handled retrieval or
filesystem failures `1`, and invalid timeout `2`. The output parent must be a
caller-owned local directory.

## `ava connect [NAME] [options]`

List the integrations that discovered workflows declare, or connect the account
of one. It talks to a running operator; the default is `localhost:7433`.

| Option | Default | Meaning |
| --- | --- | --- |
| `NAME` | none | Integration to connect. Without it, list every declared integration. |
| `--connect HOST:PORT` | `localhost:7433` | Operator address. |
| `--api-key` | off | Connect a remote MCP server with an API key instead of a browser login. |
| `--header NAME` | none | Request header a remote MCP server expects its key in (implies `--api-key`); without it the key is sent as `Authorization: Bearer <key>`. A Connector declares its own header and refuses this option. An MCP server started with `command=` takes no account. |
| `--client-secret` | off | Ask for the secret of the client an MCP server's declaration names with `client_id=`. |
| `--no-browser` | off | Print the login address instead of opening a browser. |
| `--project NAME` | none | Local project of a built-in, for `ava disconnect` too. Needed when the flows of several projects use built-ins; without it the command is refused and lists them. |
| `--json` | off | Emit JSON instead of text. |

Without `NAME`, each row shows the integration's name, its kind (`connector` or
`mcp`), its account (`connected`, `not connected`, or `no account` when none is
required) and the steps that declare it. With `--json` each row also lists its
`login` kinds (`browser`, `api_key`), the default first. No key is ever printed.

With `NAME`, what happens depends on the integration's login:

- A Connector with `ava.ApiKey`, or an MCP server with `--api-key`: the key is
  read from a hidden prompt, or from one line of standard input when that is
  not a terminal.
- A Connector with `ava.OAuth2`: the client ID and client secret of the app
  registered with the service are asked for (two lines of standard input when
  it is not a terminal), then the service's consent page opens in the browser.
- A remote MCP server: the consent page of the login the server describes
  opens in the browser.

For a browser login the command prints the consent page's address on standard
error, waits until the login ends, and exits with status `1` when it fails. The
browser comes back to the operator at `http://127.0.0.1:7436/callback` (the
operator's `--login-port`). Keys and secrets are never command-line arguments,
and no key, token or secret is printed.

The operator stores the account of that integration, replacing the one it had,
and keeps it across restarts. A name no discovered workflow declares, a
Connector without `auth`, and an empty key are refused with status `1`. See
[integrations](../integrations.md).

## `ava webhooks list [--connect HOST:PORT]`

List discovered local webhook routes as JSON. Default connection is
`localhost:7433`.

## `ava webhooks get SELECTOR [--connect HOST:PORT]`

Look up a canonical workflow selector's webhook route as JSON. Default connection
is `localhost:7433`. These inspect configuration; they do not invoke the webhook.
Declare webhooks using `avalanche.Webhook` on `@workflow`; see
[workflow and webhook declarations](workflows.md).

## `ava schedule COMMAND [SELECTOR] [--connect HOST:PORT]`

Inspect and control cron schedules on a running operator. Default connection is
`localhost:7433`.

| Command | Output |
| --- | --- |
| `ava schedule list [--project NAME]` | JSON list of scheduled workflows: `selector`, `name`, `project`, `flow_name`, `cron`, `enabled`, `input` (`null` for the workflow's defaults), `next_run_at`, `last_run_at` (ISO 8601 UTC or `null`). |
| `ava schedule enable SELECTOR [--input JSON]` | Lets that workflow's cron schedule start runs; prints its JSON record. `--input` sets the JSON object each cron run starts with; without it the current input is kept. |
| `ava schedule disable SELECTOR` | Stops that workflow's cron schedule from starting runs; prints its JSON record. Also takes the ID of a stored schedule whose flow is gone; its `cron` is then `null`. |

Schedules start disabled, and a disabled schedule has no next run time. Whether a
schedule is enabled, and its input, are kept in the operator's state database
(`--state-db`): they survive rediscovery, source reload, and operator restarts. The
input is validated against the workflow's input model when each run starts. To run a scheduled
workflow by hand, use `ava run` as for any other workflow. Targeting a workflow without a cron expression, or an unknown selector,
prints the operator error to stderr and returns `1`.

## `ava state COMMAND [options] [--state-db PATH]`

Inspect and clear what the local operator keeps in its state database and the
folders next to it (`results/`, `input-files/`, `schedule-inputs/`, `step-outputs/`). The operator
never deletes any of it automatically. Every command takes `--state-db PATH`, with
the same default as `ava operator` (`.avalanche/operator/state.db` under the
current folder), and needs an existing database file. They do not run discovery,
so they work on a database whose workflows are gone or whose operator will not
start. Like the operator, they are unavailable on Windows, where the result store
reports "Secure workflow result storage is unavailable".

The commands refuse to run while an operator uses the database: they print an
error naming the database file and return `1`. Stop the operator first. While a
command runs, no operator can start on that database.

| Command | Effect |
| --- | --- |
| `ava state info` | Prints the database path and size, the number of runs by status, the number of schedules, and the number and size of stored results, staged input-file folders, schedule input-file folders and saved step outputs. Also lists leftovers: files nothing refers to anymore, such as those left by an interrupted delete, and a stored result whose bundle is missing. |
| `ava state delete RUN_ID...` | Deletes those runs with their steps, logs, agent and classifier events, traces, evaluations, result bundle, saved step outputs, and the input files only they used. An unknown run ID, or a run that did not finish before its operator stopped, refuses the whole command before anything is deleted. |
| `ava state prune --before DATE` | Deletes finished runs triggered before `DATE`, an ISO 8601 date or date-time such as `2026-11-01` or `2026-11-01T09:30`, read as local time unless it names a time zone. |
| `ava state prune --keep-last N` | Keeps the `N` most recent finished runs and deletes the other finished runs. |
| `ava state clear [--yes] [--include-schedules]` | Asks for confirmation, then deletes every run with everything that belongs to it, and every leftover file. `--yes` skips the question. Schedules (on/off state, input and its files) are kept unless `--include-schedules` is given. |

`prune` never deletes unfinished runs (requesting, pending or running) or schedules.
Runs that were unfinished when an operator stopped are marked failed the next time
an operator starts on the database. `clear` first stops any process such a run left
running, as an operator start does.

Each run is deleted in one database transaction, so an interruption never leaves
half a run. Its result bundle and input files are removed right after that
transaction; if this fails, the run is already gone and `ava state info` lists the
files left behind. Only `ava state clear` removes those leftovers.

After deleting, the commands write the database's pending changes back into the
file and say how its size changed. `clear` always rebuilds the file with SQLite's
`VACUUM` to return the freed space to the disk; `delete` and `prune` do so once at
least 25% of the file is free space, and otherwise leave the free space in the file
for new data.

## `ava table COMMAND [options] [--state-db PATH]`

List, show and drop the named tables runs write on the local operator (see
[Named tables](tables.md)). The commands read the table catalog in
`lake/tables/` beside the state database directly, so they work whether an
operator is running on it or not. Every command takes `--state-db PATH`, with the
same default as `ava operator`, and `--json` to print one JSON object instead of
text. An unknown table, a version above the latest, or a missing state database
prints `error: ...` to stderr and returns `1`.

| Command | Effect |
| --- | --- |
| `ava table ls` | One line per table: name, latest version, rows, bytes, data files, holds and the time of the last commit. Rows and bytes are those of the latest version. |
| `ava table show NAME [--version N] [--rows K]` | The table's id, schema digest and columns; the holds runs keep on its versions; every committed version with its operation, added rows, files, writer run, step and seq; the full commit record of version `N` (default: the latest); and the first `K` rows at that version (default 10, `--rows 0` shows none). Rows are read with a lazy scan, so only the first data files are opened. |
| `ava table drop NAME [--force]` | Deletes the table's catalog rows, its Delta log and data files under `lake/tables/<table id>/`, and its name, then prints the versions, files and bytes freed. Refused while a run holds a version of the table: it prints the holding runs and returns `1`, and nothing is deleted. |
| `ava table cleanup [--now ISO]` | Deletes the data files of replaced versions that were replaced 7 days ago and that no held version lists, and prints the files and bytes deleted and the past-due files a hold keeps. The operator runs the same sweep at start and every 10 minutes. Files are found from catalog rows, never by listing folders. `--now` (dev loop only) sweeps as if it were that UTC time, to fast-forward the wait. Appended tables are never replaced, so they keep every file. |

A run holds the version it first read, so a rerun reads the same rows. Deleting
the run (`ava state delete RUN_ID`) releases its holds; `drop --force` releases
them and drops the table now, and a later rerun of such a run that reads the table
then fails with `TableNotFoundError`. Using the name again creates a new table,
starting at version 0.

## `ava storage usage [--json] [--state-db PATH]`

Report the bytes the local operator keeps in `lake/` beside the state database:
the total, the bytes by kind, and the bytes of each named table. The numbers come
from the operator's own records (the frame index and the table catalog), never
from listing the lake's folders, so the command takes about the same time
whatever the lake holds, and it works whether an operator is running on the
database or not. `--json` prints one JSON object instead of text; a missing state
database prints `error: ...` to stderr and returns `1`.

| Kind | What counts |
| --- | --- |
| `frames` | Every data frame a step returned and its run still keeps: each chunk once per run (two frames of one run that share a chunk share its file) plus each manifest. |
| `tables` | For each table: the data files its commits added, every Delta Lake log entry (version 0 included), its checkpoints and `_last_checkpoint`, and its `table.json`. |
| `other` | Bookkeeping: the table catalog (`lake/tables/catalog.db`), the frame index (`lake/runs/_frames.db`) and the table name records. |

What does not count: data files no commit lists (a write killed before its
commit) and chunks no manifest lists (a frame write that never finished), which
stay on disk until their table is dropped or their run deleted; metadata the
optional Iceberg extra writes. Run results, saved step outputs, input files and
directories live outside the lake: `ava state info` reports them.

Deleting a run (`ava state delete`, `prune`, `clear`) removes its frames from the
count; dropping a table (`ava table drop`) removes the table. The frame index is
built once, by the operator's first start or this command, from the frames of a
lake written by an older release.

## `ava tui [FLOW[/NODE]] [options]`

Launch the Textual terminal UI. Without `--connect`, use the mock provider; with
it, connect to an operator. The optional positional selector deep-links a workflow
and optionally a node.

| Option | Default | Meaning |
| --- | --- | --- |
| `--connect HOST:PORT` | Omitted | Select connected rather than mock mode. |
| `--flow SELECTOR` | Omitted | Canonical workflow selector; do not combine with the positional flow. |
| `--run ID` | Omitted | Inspect a run; reject a conflicting workflow link. |
| `--node ID` | Omitted | Inspect a node within the selected workflow/run. |
| `--read-only` | Off | Disable start/cancel in the UI and provider boundary; downloads remain explicit reads. |
| `--token` | `AVALANCHE_TUI_GRPC_TOKEN`, otherwise omitted | Client bearer token for a server/proxy that understands it. |
| `--tls` | `AVALANCHE_TUI_GRPC_TLS`, otherwise off | Enable TLS; environment values `1`, `true`, and `yes` enable it case-insensitively. |
| `--insecure` | Off | Override `--tls` and the TLS environment setting to disable TLS, unless an explicit `--tls-ca-cert` is supplied. |
| `--tls-ca-cert PATH` | `AVALANCHE_TUI_GRPC_TLS_CA_CERT`, otherwise omitted | CA certificate for verification. An explicit flag enables TLS even with `--insecure`, regardless of argument order. |

With `--connect`, press `R` on a selected step to [rerun from it](reruns.md#from-the-tui).

Connected operators expose workflow JSON input schemas with a catalog declaration
version. Start opens JSON-valued fields, previews the exact input and requires
confirmation. The selected version is checked again on start. Operator versions
are current declaration revisions, not durable deployments or source archives.

The command palette includes bounded, revision-pinned run history, artifact and
schedule panels. Artifact pages contain existing File references, never file
bodies. To download, open Artifacts, then choose Download artifact, supply the
row ID and an explicit destination, preview and confirm. The download streams
from the operator, verifies size and SHA-256 and refuses to overwrite an existing
path. Local File references use the framework's host binder; unavailable or
expired references fail explicitly. Directory-directory export remains available
through `ava result --output-dir`, rather than a simulated TUI directory download.
Schedules show real cron, enabled, next and last observations. For the selected
workflow, the schedules panel offers enable or disable (`1`) after confirmation;
enabling a workflow that declares input opens its input form, prefilled with the
schedule's current input or the field defaults;
the run history header marks a disabled schedule. There is no
wait-resolution action. There is no production permission service in local mode.

Logs retain real node/channel/attempt identity where captured by the worker,
including stdout/stderr before a step exits. Capture retains at most 10,000
records / 4 MiB per coordinator, with an explicit truncation
marker; individual records are bounded to 8 KiB. Search covers the loaded window,
not an unbounded server log archive. Direct OS file-descriptor writes and detached
child processes are not captured by the Python stream adapter.

Reachability is cached from the transport. An idle UI sends no health/run polling
requests; reconnect uses bounded backoff and the existing baseline/reset/ACK
handshake. After the local operator restarts, clients reload the history it kept in
its state database; runs that were unfinished are shown failed, never resumed.

These are client transport options, not evidence that the local operator provides
a production authentication service. Do not expose a local operator solely on
the assumption that a CLI token flag secures the server.
