// The operator's workspace answers (runtime/operator/workspace_routes.py), as this UI reads them.

export interface Workspace {
  slug: string;
  head_version: number;
}

export interface Version {
  version: number;
  parent_version: number | null;
  size_bytes: number;
  file_count: number;
  merged: boolean;
  created_at: string;
  created_by: Readonly<Record<string, string>>;
}

export interface WorkspaceFile {
  path: string;
  size_bytes: number;
  sha256: string;
  executable: boolean;
}

async function get(path: string, signal?: AbortSignal): Promise<Response> {
  const reply = await fetch("/api/v1/workspaces" + path, { signal });
  if (!reply.ok) throw new Error("The operator answered " + reply.status);
  return reply;
}

const versionsOf = (slug: string) => "/" + encodeURIComponent(slug) + "/versions";

export async function listWorkspaces(signal?: AbortSignal): Promise<Workspace[]> {
  const body = (await (await get("", signal)).json()) as { workspaces: Workspace[] };
  return body.workspaces.toSorted((a, b) => a.slug.localeCompare(b.slug));
}

/** Newest first. */
export async function listVersions(slug: string, signal?: AbortSignal): Promise<Version[]> {
  const body = (await (await get(versionsOf(slug), signal)).json()) as { versions: Version[] };
  return body.versions.toSorted((a, b) => b.version - a.version);
}

export async function listFiles(
  slug: string,
  version: number,
  signal?: AbortSignal,
): Promise<WorkspaceFile[]> {
  const reply = await get(versionsOf(slug) + "/" + version + "/files", signal);
  return ((await reply.json()) as { files: WorkspaceFile[] }).files;
}

export function fileUrl(slug: string, version: number, path: string): string {
  const file = path.split("/").map(encodeURIComponent).join("/");
  return "/api/v1/workspaces" + versionsOf(slug) + "/" + version + "/files/" + file;
}

export async function readFile(
  slug: string,
  version: number,
  path: string,
  signal?: AbortSignal,
): Promise<Blob> {
  const reply = await fetch(fileUrl(slug, version, path), { signal });
  if (!reply.ok) throw new Error("The operator answered " + reply.status);
  return reply.blob();
}
