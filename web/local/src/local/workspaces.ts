import type { WorkspaceSource } from "@avalanche-run/operator-ui";

// The parts of the operator's workspace answers this UI reads (workspace_routes.py).
export interface Workspace {
  slug: string;
  head_version: number;
}

interface Version {
  version: number;
  file_count: number;
  merged: boolean;
  created_at: string;
  created_by: Readonly<Record<string, string>>;
}

interface File {
  path: string;
  size_bytes: number;
  sha256: string;
  executable: boolean;
}

async function get(path: string, signal?: AbortSignal): Promise<Response> {
  const reply = await fetch(`/api/v1/workspaces${path}`, { signal });
  if (!reply.ok) throw new Error(`The operator answered ${reply.status}`);
  return reply;
}

export async function listWorkspaces(signal?: AbortSignal): Promise<Workspace[]> {
  const body = (await (await get("", signal)).json()) as { workspaces: Workspace[] };
  return body.workspaces;
}

function describe({ created_by: by, file_count: files, merged, created_at }: Version): string {
  const author = by.kind === "run" ? `${by.run_id} · ${by.step}` : by.subject;
  return [
    author,
    `${files} file${files === 1 ? "" : "s"}`,
    ...(merged ? ["merge"] : []),
    new Date(created_at).toLocaleString(),
  ].join(" · ");
}

/** One workspace. `head` makes a source with a new version a new source. */
export function workspaceSource(slug: string, head: number): WorkspaceSource {
  const versions = `/${encodeURIComponent(slug)}/versions`;
  return {
    key: `${slug}@${head}`,
    async listVersions(signal) {
      const body = (await (await get(versions, signal)).json()) as { versions: Version[] };
      return body.versions
        .toSorted((a, b) => a.version - b.version)
        .map((item) => ({
          id: String(item.version),
          label: `v${item.version}`,
          detail: describe(item),
        }));
    },
    async listFiles(version, signal) {
      const reply = await get(`${versions}/${version}/files`, signal);
      const body = (await reply.json()) as { files: File[] };
      return body.files.map((file) => ({
        path: file.path,
        sizeBytes: file.size_bytes,
        sha256: file.sha256,
        executable: file.executable,
      }));
    },
    async readFile(version, path, signal) {
      const file = path.split("/").map(encodeURIComponent).join("/");
      return (await get(`${versions}/${version}/files/${file}`, signal)).blob();
    },
  };
}
