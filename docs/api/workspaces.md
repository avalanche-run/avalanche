# Workspaces

A workspace is a versioned folder that an organization's runs share. Step code
loads one by name, reads and writes its files, and a step that succeeds after
changing it publishes the next version. A workspace is shared state, never a
value: to pass files between steps and runs, use
[`ava.Directory`](files-directories.md).

```python
import avalanche as ava


@ava.step
def remember(note: str) -> int:
    memory = ava.Workspace.load("agent-memory", create=True)
    log = memory.path / "notes.txt"
    previous = log.read_text() if log.exists() else ""
    log.write_text(previous + note + "\n")
    return memory.version
```

## `ava.Workspace.load`

```python
ava.Workspace.load(
    slug: str,
    *,
    version: int | None = None,
    create: bool = False,
    expire_after: timedelta | Literal["never"] | None = None,
) -> ava.Workspace
```

Call it inside step code only.

| Parameter | Meaning |
| --- | --- |
| `slug` | The workspace name: lowercase letters, digits, `-` and `_`, starting with a letter, at most 64 characters. Another name raises `ValueError`. |
| `version` | Load this version read-only. Omitted: load the latest version for writing. |
| `create` | Create the workspace (version 0, empty) if it does not exist. Cannot be combined with `version`. |
| `expire_after` | Delete the workspace once nothing has loaded or saved it for this long. See [Expiry](#expiry). Cannot be combined with `version`. |

The returned handle has:

| Field | Meaning |
| --- | --- |
| `path` | The mounted folder for this step attempt. |
| `version` | The version loaded. |
| `slug` | The workspace name. |
| `read_only` | `True` when a version was pinned. |

When the step succeeds, its changes to a writable workspace publish the next
version. Changes from a failed attempt are discarded. Two steps that change
the same workspace at the same time are merged path by path. When both changed
the same path, the second publish fails.

## Keyed workspaces

The name is an ordinary string, so it can be computed while the run executes:
from a run input, a previous step's output or any logic in the step. With
`create=True`, the first load of a new name creates it, so one flow keeps a
separate workspace per customer, user or ticket without creating them ahead of
time.

```python
import avalanche as ava


@ava.step
def answer(customer_id: str, question: str) -> str:
    slug = ava.workspace_slug(customer_id, prefix="customer")
    memory = ava.Workspace.load(slug, create=True)
    notes = memory.path / "notes.md"
    history = notes.read_text() if notes.exists() else ""
    notes.write_text(history + f"- {question}\n")
    return f"{memory.slug} v{memory.version}"
```

- `ava.workspace_slug` turns any key into a valid name (see
  [below](#avaworkspace_slug)). A name you compute yourself follows the same
  rule as a literal one: an invalid name raises `ValueError` before anything is
  loaded.
- Names are one namespace per organization: two flows that load
  `customer-acme` share the same workspace.
- Runs for the same key at the same time merge as usual: changes to
  different files merge into the next version; changes to the same file fail
  the later step with `workspace_conflict`; a publish that loses 8 attempts
  fails with `workspace_contended`, which a retry can resolve.

### `ava.workspace_slug`

```python
ava.workspace_slug(*parts: str | int | UUID, prefix: str | None = None) -> str
```

Returns a valid workspace name for a key, and always the same name for the same
call, on any machine and Python version.

| Call | Name |
| --- | --- |
| `workspace_slug("acme", prefix="customer")` | `customer-acme` |
| `workspace_slug("acme-corp", prefix="customer")` | `customer-acme-corp` |
| `workspace_slug("ACME Corp", prefix="customer")` | `customer-acme-corp-2a9eeadb6208db05` |
| `workspace_slug("ana@example.com", prefix="user")` | `user-ana-example-com-d85ead668f26c212` |
| `workspace_slug("acme", 42, prefix="ticket")` | `ticket-acme-42` |

- A key that is already valid is kept as it is. When the key has to change or be
  cut to fit 64 characters, a hash of the original key is appended, so two keys
  never share a name.
- Different keys get different names when they are passed the same way: the same
  `prefix` and the same number of parts. Use a different prefix for each kind of
  key.
- `prefix` starts with a letter and has at most 32 characters. It also groups
  the names: every customer's workspace starts with `customer-`.
- An empty key raises `ValueError`. Another type (`float`, `bool`, `None`)
  raises `TypeError`.

## Errors

| Error | `code` | When |
| --- | --- | --- |
| `ava.WorkspaceNotFound` | `workspace_not_found` | The workspace, or the pinned version, does not exist and `create` is not set, or the workspace was deleted while the step ran. |
| `ava.WorkspaceConflictError` | `workspace_conflict` | Publishing would overwrite a concurrent change to the same path. |
| `ava.WorkspaceContendedError` | `workspace_contended` | Too many concurrent writers: the publish lost every retry. |

## Not an input or output type

`ava.Workspace` cannot be a step parameter, a return type, a run input field or
a field nested inside one. Declaring it raises `TypeError` when the step or
input is defined. `ava.Workspace()` raises `TypeError`: the run's own files are
`ava.Directory()`.

## List and delete by prefix

Names that share a prefix are listed and deleted together:

```bash
ava workspaces list --prefix customer-
ava workspaces delete --prefix customer-   # shows the names, then asks
ava workspaces delete customer-acme        # one workspace
```

- A delete removes the workspace with every version and cannot be undone. It
  shows what it will delete and asks first. `--yes` skips the question; without a
  terminal, `--yes` is required.
- The name is free at once: loading it with `create=True` starts a new, empty
  workspace at version 0.
- A step that loaded the workspace before the delete cannot save into it. The
  attempt fails with `workspace_not_found` and publishes nothing, even if the
  name was created again since. A retry loads the name again.
- The operator's REST API has `GET /api/v1/workspaces?prefix=`,
  `DELETE /api/v1/workspaces/{slug}` and `POST /api/v1/workspace-deletions` with
  `{"prefix": "customer-"}`. The last one only lists the matching names unless
  the body also has `"confirm": true`.
- The operator frees the disk space of deleted files about an hour later.

On Delta, `delta workspaces list` and `delta workspaces delete` take the same
options. The API has `GET /v1/orgs/{org}/workspaces?prefix=`,
`DELETE /v1/orgs/{org}/workspaces/{slug}` and
`POST /v1/orgs/{org}/workspace-deletions`; the MCP tools are `workspace_delete` and
`workspaces_delete`. Deleting needs storage write access. One difference: the name
of a deleted workspace is free again within about a minute, not at once. Until then
creating it answers `409 workspace_deleting`, and a step that loads it with
`create=True` waits.

## Expiry

A flow that keeps a workspace per customer or ticket can have the unused ones
deleted:

```python
from datetime import timedelta

memory = ava.Workspace.load(slug, create=True, expire_after=timedelta(days=90))
```

- Every load and every save starts the period again. Nothing is deleted before the
  whole period has passed without either. Listing or downloading does not count.
- The setting is kept with the workspace. A load without `expire_after` leaves it as
  it is, another value replaces it, and `expire_after="never"` clears it. A
  workspace that never had one is never deleted.
- An expired workspace is deleted with every version, as `workspaces delete` does.
  Loading its name with `create=True` starts a new, empty one.
- Use a period longer than your longest step. A step that holds a workspace past
  its period cannot save into it, and its attempt fails with `workspace_not_found`.
- The shortest period is 1 minute, the longest 10 years. Deletion follows within about
  ten minutes locally. On Delta it follows within a minute plus a tenth of the
  period, at most an hour.

`ava workspaces list` shows when each workspace expires.

## Inspecting workspaces

Locally, `ava workspaces list|create|versions|files|download|delete` uses the
operator's store, `workspaces/workspaces/` beside its state database. On Delta,
use `delta workspaces` with the same subcommands, the `workspace_*` MCP tools,
or the console's Workspaces page.
