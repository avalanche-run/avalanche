# Cloud account

The local operator's web UI can connect to a cloud account. It is optional: every
flow, run and page works without one, and nothing leaves your machine until you
connect.

These pages are in preview: the web UI shows the account, **Link** and **Deploy** only when
the operator starts with `AVALANCHE_CLOUD_UI=1`, as in `AVALANCHE_CLOUD_UI=1 ava dev`. The
`delta` command deploys without it; see [Avalanche Cloud](../skills/avalanche/references/run/cloud.md).

## Connect

Avalanche ships no cloud account of its own. A plug-in brings it; for Avalanche Cloud
that is `trampoline-delta`. Add it to your project, beside Avalanche, and start
`ava dev` again:

```sh
uv add --dev trampoline-delta
```

A copy installed on its own, for example with `uv tool install`, is in another
environment, and the operator does not find it.

The foot of the sidebar is the account. Signed out, **Sign in to Avalanche Cloud** opens
the sign-in page in a new tab, where you choose the organization; a project's **Deploy**
button does the same when it needs a sign-in. Without the plug-in they show the command
above.

Once connected, the foot of the sidebar shows the organization's name. Select it to sign
out or to switch organization. The `delta` command uses the same sign-in.

The operator offers the account only on its own machine: open the UI at `localhost`.

## The integrations catalog

The catalog of built-in integrations is coming soon to the local web UI. The
**Integrations** page lists your custom connectors and MCP servers on its first tab; its
**Catalog** tab says so and names the built-ins your flows already use. A project's
**Settings** lists the integrations its flows use, with whether each is connected. See
[integrations](integrations.md).

## Link a project

The project's page has **Linked** beside **Deploy** when it is linked to a cloud project.
When you are connected, a project without a link has **Link** there: choose one of the
organization's projects, or create one with the project's name. The link is written to
`[cloud]` in the project's `avalanche.toml`, a file you commit. Linking deploys nothing.

## Deploy a project

A deploy copies the project to the cloud, where it runs without your machine. Open the
project's page and select **Deploy**, beside its tabs. If you are not connected, or the project
has no link, it asks for that first. Then one screen says what the deploy will do:

- the cloud project and the flows;
- the names the flows list under `[env]` in `avalanche.toml` that have no value in the cloud
  yet. A deploy sends names, never a value: runs of a flow that lists a missing one fail
  until you set it there;
- the schedules that turn on. Switch them off here if they should run in one place only.

Nothing is sent before you confirm. The same dialog then shows the progress, or where the
deploy stopped and why. The deploy continues if you close the dialog or leave the page: the
button says **Deploying…**, also when you come back, and opens the progress again.

The dialog also shows when the project was last deployed, by anyone, with **Open in
cloud** and **Set env values**. Runs on this machine keep using the code in the folder.

## Write a plug-in

A plug-in is a class or function without arguments, registered in the Python entry-point
group `avalanche.cloud_accounts`, that returns an object with the methods of
`avalanche.cloud_account.CloudAccount`:

```toml
[project.entry-points."avalanche.cloud_accounts"]
acme = "acme_cloud.account:AcmeAccount"
```

| Method | What it does |
| --- | --- |
| `status()` | Whether a person is signed in, and the organization. No request. |
| `start_sign_in()`, `sign_in(id)` | Start a browser sign-in and give its page; say how far it is. |
| `sign_out()` | Remove the stored sign-in. |
| `projects()` | The organization's projects. |
| `link_project(root, name, project_id)` | Link the folder `root` to a project, created when no ID is given. |
| `linked_project(root)` | The project the folder is linked to. No request. |
| `preview_deploy(root, name)` | What a deploy would do, changing nothing. |
| `start_deploy(root, name)`, `deploy(id)` | Start a deploy without waiting; say how far it is. |
| `last_deployment(root)` | The linked project's newest deployment. |

The operator loads the plug-in on first use and keeps that one object until it stops.
Calls are synchronous and may come from several threads. The plug-in stores the
sign-in itself, and never gives the operator a token.

Report a failure with an error of the same module, such as
`CloudAccountSignedOutError`, `CloudAccountRefusedError` or
`CloudAccountUnavailableError`: its message is shown to the person. The text of any
other exception is hidden, because it may hold a credential or a path. With two plug-ins
installed, the operator uses neither and names both.
