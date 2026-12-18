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
ava.Workspace.load(slug: str, *, version: int | None = None, create: bool = False) -> ava.Workspace
```

Call it inside step code only.

| Parameter | Meaning |
| --- | --- |
| `slug` | The workspace name: lowercase letters, digits, `-` and `_`, starting with a letter, at most 64 characters. Another name raises `ValueError`. |
| `version` | Load this version read-only. Omitted: load the latest version for writing. |
| `create` | Create the workspace (version 0, empty) if it does not exist. Cannot be combined with `version`. |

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

## Errors

| Error | `code` | When |
| --- | --- | --- |
| `ava.WorkspaceNotFound` | `workspace_not_found` | The workspace, or the pinned version, does not exist and `create` is not set. |
| `ava.WorkspaceConflictError` | `workspace_conflict` | Publishing would overwrite a concurrent change to the same path. |
| `ava.WorkspaceContendedError` | `workspace_contended` | Too many concurrent writers: the publish lost every retry. |

## Not an input or output type

`ava.Workspace` cannot be a step parameter, a return type, a run input field or
a field nested inside one. Declaring it raises `TypeError` when the step or
input is defined. `ava.Workspace()` raises `TypeError`: the run's own files are
`ava.Directory()`.

## Inspecting workspaces

Locally, `ava workspaces list|create|versions|files|download` reads the
operator's store, `workspaces/workspaces/` beside its state database. On Delta,
use `delta workspaces` with the same subcommands, the `workspace_*` MCP tools,
or the console's Workspaces page.
