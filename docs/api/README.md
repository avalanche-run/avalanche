# Avalanche API reference

API reference for writing and running workflows with Avalanche 0.7.0. Each entry
lists the callable or value an author uses, its parameters/defaults, fields,
return value, errors, and behavioral constraints. This is not an inventory of
Python-importable implementation objects or a workflow-design guide.

```python
import avalanche as ava
```

## Reference

| Area | APIs |
| --- | --- |
| [Workflows](workflows.md) | `source`, `step`, `dest`, `workflow`; agent/classifier step entry points; graph operations; `cron` and `Webhook`. |
| [Runs](runs.md) | `Workflow.run`, `LocalExecutor`, and the returned run handle's result, status, and cancellation methods. |
| [Reruns](reruns.md) | `ava run --rerun-of`, the web UI and TUI: what is saved, what can be reused, and refusals. |
| [Inputs and context](inputs-context.md) | `BaseInput`, `BaseContext`, injected `RunContext`, `ava.input`, and `Logger`. |
| [Files and directories](files-directories.md) | `File` and `Directory` construction, fields, reads, and snapshots. |
| [Workspaces](workspaces.md) | `Workspace.load`, `workspace_slug`, versions, publishing, conflicts, and why a workspace is not an input or output. |
| [Data frames](frames.md) | Steps returning polars, pyarrow and dataframely frames; `Chunks`, lazy scans, storage. |
| [Named tables](tables.md) | `Table`, `append`, `writer(commit_every=)`, reads at the version a run holds, storage. |
| [Data flows](dataflows.md) | `@dataflow`, `@table`, refreshes, schedule and on_commit triggers, `ava dataflow`. |
| [Streaming tables](streaming-tables.md) | `@streaming_table` readers and sources, `NewCommit`, `Position`, `Batch`, agent calls. |
| [Agents](agents.md) | `agent_step`, `Signature`, `InputField`, `OutputField`, injected `Agent`, skills, agent files, and caller errors. |
| [Classifiers](classifiers.md) | `classifier_step`, injected `Classifier`, question fields, `ClassificationResult`, answer/usage fields, and caller errors. |
| [Integrations](../integrations.md) | `Connector`, `tool`, `ApiKey`, `OAuth2`, `Client`, `MCP`, `integrations=` on steps, accounts, browser login and `ava connect`. |
| [CLI](cli.md) | `ava` commands, arguments, options, outputs, and exit behavior. |

The workflow page lists every step primitive. Its agent and classifier entries
link to their dedicated references rather than repeating their full parameter
and result definitions. Other pages likewise link the APIs they accept or return.

## Reading entries

- `*` introduces keyword-only parameters. A field without a default is required;
  nullable and optional-to-supply are different properties.
- An **author-facing call form** deliberately shows the workflow-author subset of
  a callable, not extension hooks or every implementation-level argument.
- A decorated node call declares work; its deferred output is not a completed
  payload. A run handle is the object used to wait for execution.
- An injected argument is supplied by Avalanche when a step runs. Its declaration
  marker is not the value received by the step body.
- Standard Pydantic model methods and upstream Polars, Arrow, DSPy, and
  PredictRLM APIs are not reproduced here. Returned fields and methods needed to
  use Avalanche are documented with the API that produces them.

Python 3.13 is required. Agent and classifier support is included in the
base installation; Claude agent
steps (`ava.runtimes.ClaudeAgent`) need `uv add 'avalanche-ai[claude]'`, and OpenAI
agent steps (`ava.runtimes.OpenAIAgent`) need `uv add 'avalanche-ai[openai]'`, and the
Gemini Decision classifier (`ava.classifiers.GeminiDecision`) needs
`uv add 'avalanche-ai[gemini]'`. Avalanche
remains an early-release, local-development toolkit.

## Offline skill reference

The [Avalanche skill](../../skills/avalanche/SKILL.md) bundles its own reference for
coding agents under `skills/avalanche/references/reference/`. When an API entry changes,
update the matching skill file too.
