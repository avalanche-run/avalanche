# The hosted connector (MCP)

The hosted connector is an MCP server at `https://mcp.avalanche.run/mcp`. It lets an
assistant that has an MCP client read, run and operate flows deployed on Avalanche Cloud, and
deploy a changed project, without a `delta login` session. It is not the same thing as the
connectors a workflow declares for its steps ([integrations.md](../connect/integrations.md)).

## When to use it

- Use it when you have no `delta` session and no `DELTA_TOKEN`, for example in an assistant's
  sandbox (ChatGPT, Codex cloud, Claude.ai, Claude Code cloud).
- With the project's repository and a `delta` session, use the CLI instead:
  [cloud.md](cloud.md).
- It never edits or builds code. You edit and build in your own shell; the hosted connector
  hands out links and registers the result.

## Interface

### Connect

| Way | How |
| --- | --- |
| Sign-in | Add the address as a connector; the client opens the sign-in page. The organization is the one picked at sign-in. A sign-in that names no organization: call `orgs_list` and pass `org_id`. |
| API key | Send `Authorization: Bearer <key>` and `X-Delta-Org: org_...` on the connection. |

Set `X-Delta-Project: proj_...` on the connection, or pass `project_id` to each tool; every
tool also takes `org_id`. With a project set, the tool list shows only the tools the
credential holds at least one permission for; the API still checks every call.

### Tools

| Group | Tool | Permission |
| --- | --- | --- |
| Find | `orgs_list`, `runtime_get`, `runtime_pins` | none |
| Find | `projects_list`, `templates_list` | `deployment:read` |
| Find | `project_capabilities` (the credential's permissions and limits) | `run:read` |
| Flows | `flows_list`, `flows_get`, `flows_current_get`, `deployments_list`, `deployments_get` | `deployment:read` |
| Flows | `flows_current_set` (promote or roll back) | `deployment:set-live` |
| Runs | `runs_get`, `runs_events`, `runs_outputs`, `runs_inputs`, `runs_summaries`, `runs_activity`, `runs_node_observation`, `project_events` | `run:read` |
| Runs | `runs_create` | `run:create` |
| Runs | `runs_cancel` | `run:cancel` or `run:cancel-own` |
| Files | `artifacts_list` | `run:read` |
| Files | `artifacts_download_link` | `storage:read` |
| Files | `artifacts_upload_prepare`, `artifacts_upload_finalize` | `run:create` |
| Triggers | `schedules_get` | `schedule:read` |
| Triggers | `schedules_set` (on also needs `run:create`), `schedules_disable` | `schedule:disable` |
| Triggers | `webhooks_list` | `webhook:read` |
| Connections | `connections_list` | `env:read` |
| Connections | `connection_person_disconnect` | `env:write`, organization admin |
| Variables | `env_list` | `env:read` |
| Variables | `env_set`, `env_unset` | `env:write` |
| Deploy | `project_download`, `bundle_upload_link`, `bundle_upload_status`, `projects_upsert` | `deployment:prepare` |
| Deploy | `bundle_deploy` | `deployment:prepare` and `deployment:finalize` |

### Run a flow

1. `flows_get` for the input schema.
2. `runs_create` once. On a timeout, call again with the same `request_id` (the answer
   returns the one it used).
3. Poll `runs_events` with `after=next_cursor` until `done`, then read `runs_outputs`. On a
   failure, `runs_get` gives each step's status and attempts.

### Change a deployed flow

1. `project_download`: a short-lived link to a zip of the project's source (default: its
   newest deployment; `deployment_id` for another). GET it with no auth header, check
   `sha256` and `size_bytes`, unzip. Skip this step if you already have the project's code.
2. Edit the code. Run `uv lock` if dependencies changed, then `uv sync --frozen`.
3. `runtime_pins`: write `pins_json` to `pins.json` byte for byte and check its `sha256`.
4. `uv run delta build --out bundle.zip --runtime-pins pins.json`: no sign-in and no call to
   the Delta API ([delta-cli.md](../reference/delta-cli.md)).
5. `bundle_upload_link` with the bundle's exact size and hex sha256. Upload with
   `curl -X PUT --data-binary @bundle.zip`, every header from `headers`, no auth header,
   before `expires_at`. Keep `upload_id`.
6. `bundle_deploy` with the `upload_id`. It returns the deployment, published the way
   `delta deploy` publishes one. Calling it again with the same `upload_id` returns the same
   deployment. Check what each flow now runs with `flows_current_get`.

To go back, `flows_current_get`, then `flows_current_set` with the deployment to restore and
the current one as `expected_deployment_id`. If another change won, the error carries
`actual_current_deployment_id`: read again and decide again.

### Start from a template

`templates_list` gives the published templates and the steps. In short: `project_download`
with `template_slug`, unzip, then `projects_upsert` with a name and no `project_id`; it
answers the new project's id. Build as above and pass that id as `project_id` to
`bundle_upload_link` and `bundle_deploy`. The zip's `delta.toml` names the template's own
project: never deploy there. Before running a flow, ask the user for each of the template's
`requirements` and set every name in `required_env`.

## Example

A changed flow deployed from a sandbox, after `project_download` and an edit:

```bash
uv sync --frozen
printf '%s' "$PINS_JSON" > pins.json            # pins_json from runtime_pins, unchanged
sha256sum pins.json                             # must equal runtime_pins' sha256
uv run delta build --out bundle.zip --runtime-pins pins.json
stat -c %s bundle.zip && sha256sum bundle.zip   # for bundle_upload_link
curl -X PUT --data-binary @bundle.zip "$UPLOAD_URL"   # add -H for every entry of headers
```

Then `bundle_deploy` with the `upload_id`, and `flows_current_get` for each flow.

## Limits

| Limit | Value | Error |
| --- | --- | --- |
| Bundle size | 96 MiB; a larger project deploys with `delta deploy` | refused at `bundle_upload_link` |
| Package list | The bundle must be built against the current `runtime_pins` | `bundle_pins_stale`: call `runtime_pins` again and rebuild |
| `avalanche-ai` source | From PyPI; a local or path source in `uv.lock` is refused | `avalanche_ai_not_from_registry` (from `delta build`) |
| Template source project | A project that serves a published template refuses bundle deploys | 409 `template_source_project` |
| Inline result | 256 KiB; above it, a preview with size, sha256 and a link | none |

## Rules

- Get the user's yes before every change: `bundle_deploy`, `flows_current_set`, `env_set`,
  `env_unset`, `schedules_set`, `schedules_disable`, `runs_cancel` and `projects_upsert`.
- A hosted-connector deploy does not touch the project's repository. Commit the same change
  there, or the next `delta deploy` from the repository replaces it.
- The sandbox must reach `mcp.avalanche.run`, `pypi.org` and `files.pythonhosted.org`. If a
  fetch is blocked, create nothing and give the user the network settings the tool's answer
  names.
- `delta build` needs the `trampoline-delta` package (in the dev group of a project made by
  `ava init`) and the project's `.venv` installed.
- Never paste a zip's content into the conversation.
- Variable values are write-only: `env_set` never echoes a value and `env_list` never returns
  a secret one. Projects, flows and runs cannot be deleted through the hosted connector.

## See also

- [cloud.md](cloud.md), [templates-and-sharing.md](templates-and-sharing.md).
- [../reference/delta-cli.md](../reference/delta-cli.md).
