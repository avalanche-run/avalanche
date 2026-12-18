import { useEffect, useMemo, useState } from "react";

import { capText } from "./capText";

/** One file of a workspace version (immutable: path, size and SHA-256 never change). */
export interface WorkspaceFileEntry {
  path: string;
  sizeBytes: number;
  sha256: string;
  executable: boolean;
}

/** One version of a workspace: a run step's snapshot, or a workspace's version. */
export interface WorkspaceVersion {
  id: string;
  /** Short name shown in the version list (a step name, "v3"). */
  label: string;
  /** Secondary text: snapshot ID, author run, time. */
  detail?: string;
  /** The run step that wrote this version, when it is a run step's snapshot. */
  stepId?: string;
}

/**
 * Where a workspace's versions and files come from. A run's directory and a named
 * workspace are both sources; the browser does not know which one it shows.
 */
export interface WorkspaceSource {
  /** Changes when the source changes (another run, another workspace). */
  key: string;
  listVersions(signal?: AbortSignal): Promise<WorkspaceVersion[]>;
  listFiles(versionId: string, signal?: AbortSignal): Promise<WorkspaceFileEntry[]>;
  /** The verified bytes of one file at one version. */
  readFile(versionId: string, path: string, signal?: AbortSignal): Promise<Blob>;
}

const PREVIEW_LIMIT = 256 * 1024;
const IMAGE = /\.(png|jpe?g|gif|webp|svg)$/i;

type Tree = { dirs: Map<string, Tree>; files: WorkspaceFileEntry[] };

function buildTree(files: WorkspaceFileEntry[]): Tree {
  const root: Tree = { dirs: new Map(), files: [] };
  for (const file of files) {
    const parts = file.path.split("/");
    let node = root;
    for (const part of parts.slice(0, -1)) {
      let next = node.dirs.get(part);
      if (!next) node.dirs.set(part, (next = { dirs: new Map(), files: [] }));
      node = next;
    }
    node.files.push(file);
  }
  return root;
}

export function formatBytes(size: number) {
  if (size < 1024) return `${size} B`;
  const units = ["KiB", "MiB", "GiB"];
  let value = size / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(value < 10 ? 1 : 0)} ${units[unit]}`;
}

function TreeView({
  tree,
  depth,
  selected,
  onSelect,
}: {
  tree: Tree;
  depth: number;
  selected?: string;
  onSelect: (file: WorkspaceFileEntry) => void;
}) {
  const [closed, setClosed] = useState<Set<string>>(new Set());
  const dirs = [...tree.dirs.entries()]
    .map(([name, child]): [string, Tree] => {
      // Show a chain of single-directory levels as one row: "a/b/c/".
      let label = name;
      let node = child;
      while (node.files.length === 0 && node.dirs.size === 1) {
        const [next, inner] = [...node.dirs.entries()][0]!;
        label = `${label}/${next}`;
        node = inner;
      }
      return [label, node];
    })
    .sort(([a], [b]) => a.localeCompare(b));
  const files = [...tree.files].sort((a, b) => a.path.localeCompare(b.path));
  const pad = { paddingLeft: 8 + depth * 12 };
  return (
    <ul className="m-0 list-none p-0" role={depth === 0 ? "tree" : "group"}>
      {dirs.map(([name, child]) => {
        const open = !closed.has(name);
        return (
          <li key={`d:${name}`} role="treeitem" aria-expanded={open}>
            <button
              type="button"
              className="flex w-full cursor-pointer items-center gap-1.5 border-0 bg-transparent py-1 text-left font-mono text-[10px] text-secondary hover:text-ink"
              style={pad}
              onClick={() =>
                setClosed((prev) => {
                  const next = new Set(prev);
                  if (open) next.add(name);
                  else next.delete(name);
                  return next;
                })
              }
            >
              <span aria-hidden>{open ? "▾" : "▸"}</span>
              {name}/
            </button>
            {open && (
              <TreeView
                tree={child}
                depth={depth + 1}
                selected={selected}
                onSelect={onSelect}
              />
            )}
          </li>
        );
      })}
      {files.map((file) => (
        <li key={`f:${file.path}`} role="treeitem" aria-selected={selected === file.path}>
          <button
            type="button"
            data-path={file.path}
            className={`workspace-file flex w-full cursor-pointer items-center justify-between gap-2 border-0 py-1 pr-2 text-left font-mono text-[10px] hover:text-ink ${selected === file.path ? "bg-history-surface text-acid" : "bg-transparent text-secondary"}`}
            style={{ paddingLeft: pad.paddingLeft + 14 }}
            onClick={() => onSelect(file)}
          >
            <span className="truncate">{file.path.split("/").pop()}</span>
            <span className="shrink-0 text-muted">{formatBytes(file.sizeBytes)}</span>
          </button>
        </li>
      ))}
    </ul>
  );
}

type Preview =
  | { state: "loading" }
  | { state: "error"; message: string }
  | { state: "text"; text: string; blob: Blob }
  | { state: "image"; url: string; blob: Blob }
  | { state: "binary"; blob: Blob };

function download(blob: Blob, path: string) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = path.split("/").pop() ?? "file";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/**
 * A workspace's version view: version list -> file tree -> preview/download. Renders
 * inside any host panel; it owns no placement.
 */
export function WorkspaceBrowser({
  source,
  className,
  initialVersionId,
  kind = "Directory",
}: {
  source: WorkspaceSource;
  className?: string;
  /** What the versions belong to, for the section labels: a run's Directory or an org Workspace. */
  kind?: "Directory" | "Workspace";
  /** Version selected first when present (a step's own snapshot); else the newest. */
  initialVersionId?: string;
}) {
  const [versions, setVersions] = useState<{
    key: string;
    list?: WorkspaceVersion[];
    error?: string;
  }>();
  const [versionId, setVersionId] = useState<string>();
  const [files, setFiles] = useState<{
    scope: string;
    list?: WorkspaceFileEntry[];
    error?: string;
  }>();
  const [selected, setSelected] = useState<WorkspaceFileEntry>();
  const [preview, setPreview] = useState<Preview>();

  useEffect(() => {
    const controller = new AbortController();
    source.listVersions(controller.signal).then(
      (list) => {
        if (controller.signal.aborted) return;
        setVersions({ key: source.key, list });
        setVersionId((current) =>
          current && list.some((v) => v.id === current)
            ? current
            : ([...list]
                .reverse()
                .find((v) => v.id === initialVersionId || v.stepId === initialVersionId)?.id ??
              list[list.length - 1]?.id),
        );
      },
      (error: unknown) => {
        if (!controller.signal.aborted)
          setVersions({
            key: source.key,
            error: error instanceof Error ? error.message : "Versions unavailable",
          });
      },
    );
    return () => controller.abort();
  }, [source, initialVersionId]);

  const scope = `${source.key}\0${versionId ?? ""}`;
  useEffect(() => {
    if (!versionId) return;
    const controller = new AbortController();
    source.listFiles(versionId, controller.signal).then(
      (list) => !controller.signal.aborted && setFiles({ scope, list }),
      (error: unknown) =>
        !controller.signal.aborted &&
        setFiles({
          scope,
          error: error instanceof Error ? error.message : "Files unavailable",
        }),
    );
    return () => controller.abort();
  }, [source, versionId, scope]);

  const shownFiles = files?.scope === scope ? files : undefined;
  const tree = useMemo(
    () => (shownFiles?.list ? buildTree(shownFiles.list) : undefined),
    [shownFiles],
  );
  const shownSelected =
    selected && shownFiles?.list?.some((f) => f.path === selected.path) ? selected : undefined;

  useEffect(() => {
    if (!versionId || !shownSelected) return;
    const controller = new AbortController();
    let objectUrl: string | undefined;
    setPreview({ state: "loading" });
    source.readFile(versionId, shownSelected.path, controller.signal).then(
      async (blob) => {
        if (controller.signal.aborted) return;
        if (IMAGE.test(shownSelected.path)) {
          objectUrl = URL.createObjectURL(blob);
          setPreview({ state: "image", url: objectUrl, blob });
          return;
        }
        if (blob.size <= PREVIEW_LIMIT) {
          try {
            const text = new TextDecoder("utf-8", { fatal: true }).decode(
              await blob.arrayBuffer(),
            );
            if (!controller.signal.aborted) setPreview({ state: "text", text, blob });
            return;
          } catch {
            /* not UTF-8: offer download only */
          }
        }
        if (!controller.signal.aborted) setPreview({ state: "binary", blob });
      },
      (error: unknown) =>
        !controller.signal.aborted &&
        setPreview({
          state: "error",
          message: error instanceof Error ? error.message : "Download failed",
        }),
    );
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [source, versionId, shownSelected]);

  const shownVersions = versions?.key === source.key ? versions : undefined;
  return (
    <div
      data-testid="workspace-browser"
      className={`grid min-h-0 min-w-0 gap-3 ${className ?? ""}`}
    >
      <section aria-label={`${kind} versions`} className="min-w-0">
        <h3 className="inspector-section-title">Versions</h3>
        {!shownVersions ? (
          <p role="status" className="text-[11px] text-muted">
            Loading versions
          </p>
        ) : shownVersions.error ? (
          <p role="alert" className="text-[11px] text-run-status-failed">
            {shownVersions.error}
          </p>
        ) : !shownVersions.list?.length ? (
          <p className="text-[11px] text-muted">No directory versions yet.</p>
        ) : (
          <ol className="m-0 grid list-none gap-1 p-0" reversed>
            {[...shownVersions.list].reverse().map((version) => (
              <li key={version.id}>
                <button
                  type="button"
                  data-version-id={version.id}
                  aria-pressed={version.id === versionId}
                  className={`workspace-version w-full cursor-pointer rounded border px-2 py-1.5 text-left ${version.id === versionId ? "border-acid text-ink" : "border-line text-secondary hover:text-ink"} bg-transparent`}
                  onClick={() => {
                    setVersionId(version.id);
                    setPreview(undefined);
                  }}
                >
                  <strong className="block truncate font-mono text-[10px]">
                    {capText(<>{version.label}</>)}
                  </strong>
                  {version.detail && (
                    <span className="block truncate font-mono text-[8px] text-muted">
                      {version.detail}
                    </span>
                  )}
                </button>
              </li>
            ))}
          </ol>
        )}
      </section>
      {versionId && (
        <section aria-label={`${kind} files`} className="min-w-0">
          <h3 className="inspector-section-title">Files</h3>
          {!shownFiles ? (
            <p role="status" className="text-[11px] text-muted">
              Loading files
            </p>
          ) : shownFiles.error ? (
            <p role="alert" className="text-[11px] text-run-status-failed">
              {shownFiles.error}
            </p>
          ) : !tree || !shownFiles.list?.length ? (
            <p className="text-[11px] text-muted">This version has no files.</p>
          ) : (
            <TreeView
              tree={tree}
              depth={0}
              selected={shownSelected?.path}
              onSelect={setSelected}
            />
          )}
        </section>
      )}
      {shownSelected && preview && (
        <section aria-label="File preview" className="min-w-0">
          <div className="mb-2 flex items-center justify-between gap-2">
            <h3
              className="m-0 truncate font-mono text-[10px] text-ink"
              title={shownSelected.path}
            >
              {shownSelected.path}
            </h3>
            {"blob" in preview && (
              <button
                type="button"
                className="shrink-0 cursor-pointer rounded border border-line bg-transparent px-2 py-1 font-mono text-[9px] text-ink uppercase hover:border-acid"
                onClick={() => download(preview.blob, shownSelected.path)}
              >
                Download
              </button>
            )}
          </div>
          <p className="m-0 mb-2 font-mono text-[8px] text-muted [overflow-wrap:anywhere]">
            {formatBytes(shownSelected.sizeBytes)} · sha256 {shownSelected.sha256.slice(0, 16)}…
          </p>
          {preview.state === "loading" ? (
            <p role="status" className="text-[11px] text-muted">
              Loading file
            </p>
          ) : preview.state === "error" ? (
            <p role="alert" className="text-[11px] text-run-status-failed">
              {preview.message}
            </p>
          ) : preview.state === "text" ? (
            <pre
              data-testid="workspace-preview"
              className="m-0 max-h-[360px] overflow-auto rounded border border-line p-2 font-mono text-[10px] whitespace-pre-wrap text-secondary"
            >
              {preview.text}
            </pre>
          ) : preview.state === "image" ? (
            <img
              src={preview.url}
              alt={shownSelected.path}
              className="max-h-[360px] max-w-full rounded border border-line"
            />
          ) : (
            <p className="text-[11px] text-muted">No preview for this file; download it.</p>
          )}
        </section>
      )}
    </div>
  );
}

/** The directory of one run, from the host's optional run-directory reads. */
export function runDirectorySource(
  api: {
    listRunDirectoryVersions?(runId: string, signal?: AbortSignal): Promise<WorkspaceVersion[]>;
    listRunDirectoryFiles?(
      runId: string,
      versionId: string,
      signal?: AbortSignal,
    ): Promise<WorkspaceFileEntry[]>;
    readRunDirectoryFile?(
      runId: string,
      versionId: string,
      path: string,
      signal?: AbortSignal,
    ): Promise<Blob>;
  },
  runId: string,
  revision = "",
): WorkspaceSource | undefined {
  const { listRunDirectoryVersions, listRunDirectoryFiles, readRunDirectoryFile } = api;
  if (!listRunDirectoryVersions || !listRunDirectoryFiles || !readRunDirectoryFile)
    return undefined;
  return {
    key: `run:${runId}@${revision}`,
    listVersions: (signal) => listRunDirectoryVersions.call(api, runId, signal),
    listFiles: (versionId, signal) => listRunDirectoryFiles.call(api, runId, versionId, signal),
    readFile: (versionId, path, signal) =>
      readRunDirectoryFile.call(api, runId, versionId, path, signal),
  };
}

/**
 * The Inspector's Directory section: the run's directory versions, opened on the
 * inspected step's snapshot. The single mount point of the browser in the run view.
 */
export function RunDirectorySection({
  api,
  runId,
  revision,
  nodeId,
}: {
  api: Parameters<typeof runDirectorySource>[0];
  runId: string;
  revision?: string | number;
  nodeId?: string;
}) {
  const source = useMemo(
    () => runDirectorySource(api, runId, String(revision ?? "")),
    [api, runId, revision],
  );
  if (!source) return null;
  return (
    <details
      data-testid="run-directory-section"
      className="run-directory-section shrink-0 border-b border-line px-5 py-2"
    >
      <summary className="cursor-pointer font-mono text-[9px] tracking-[.08em] text-muted uppercase">
        Directory
      </summary>
      <div className="max-h-[50vh] overflow-auto pt-2">
        <WorkspaceBrowser source={source} initialVersionId={nodeId} />
      </div>
    </details>
  );
}
