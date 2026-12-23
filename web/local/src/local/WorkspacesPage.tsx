import {
  TimeAgo,
  type OperatorUiHostPageProps,
  runStatusLive,
} from "@avalanche-run/operator-ui";
import {
  ChevronDown,
  ChevronRight,
  Download,
  File,
  FileCode,
  FileImage,
  FileText,
  Folder,
  FolderOpen,
  Layers,
  Search,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";

import { goTo, workspacesAddress, type WorkspaceView } from "./address";
import { failureText } from "./cloud";
import { abbrevId } from "./runList";
import { CopyButton, OpenLink, Panel } from "./RunsTable";
import {
  fileUrl,
  listFiles,
  listVersions,
  listWorkspaces,
  readFile,
  type Version,
  type Workspace,
  type WorkspaceFile,
} from "./workspaces";
import "./workspaces.css";

type OnSelect = OperatorUiHostPageProps["onSelect"];
type Change = "added" | "changed";

// --- reads ------------------------------------------------------------------

/** Reads again when `key` changes; keeps the last answer while the next one comes. */
function useRead<T>(key: string | undefined, read: (signal: AbortSignal) => Promise<T>) {
  const [state, setState] = useState<{ key?: string; value?: T; error?: string }>({});
  useEffect(() => {
    if (key === undefined) return;
    const controller = new AbortController();
    read(controller.signal).then(
      (value) => setState({ key, value }),
      (failure: unknown) => {
        if (!controller.signal.aborted) setState({ key, error: failureText(failure) });
      },
    );
    return () => controller.abort();
  }, [key]);
  return state;
}

// --- formatting ---------------------------------------------------------------

function bytes(size: number): string {
  if (size < 1024) return size + " B";
  if (size < 1024 * 1024) return (size / 1024).toFixed(size < 10 * 1024 ? 1 : 0) + " KB";
  return (size / 1024 / 1024).toFixed(1) + " MB";
}

const plural = (count: number, noun: string) => count + " " + noun + (count === 1 ? "" : "s");

const IMAGE = /\.(png|jpe?g|gif|webp|svg|avif|bmp|ico)$/i;
const CODE = /\.(py|ts|tsx|js|jsx|json|ya?ml|toml|sh|sql|html|css|rs|go|java|rb|c|h|cpp)$/i;
const TEXT = /\.(md|txt|csv|tsv|log|rst)$/i;

function FileIcon({ path }: { path: string }) {
  const Icon = IMAGE.test(path)
    ? FileImage
    : CODE.test(path)
      ? FileCode
      : TEXT.test(path)
        ? FileText
        : File;
  return <Icon aria-hidden="true" />;
}

// --- the tree -----------------------------------------------------------------

interface Folder {
  name: string;
  path: string;
  folders: Folder[];
  files: WorkspaceFile[];
  size: number;
  count: number;
}

function treeOf(files: readonly WorkspaceFile[]): Folder {
  const root: Folder = { name: "", path: "", folders: [], files: [], size: 0, count: 0 };
  for (const file of files) {
    const parts = file.path.split("/");
    let folder = root;
    folder.size += file.size_bytes;
    folder.count += 1;
    for (const part of parts.slice(0, -1)) {
      const path = folder.path ? folder.path + "/" + part : part;
      let next = folder.folders.find((item) => item.name === part);
      if (!next) {
        next = { name: part, path, folders: [], files: [], size: 0, count: 0 };
        folder.folders.push(next);
      }
      folder = next;
      folder.size += file.size_bytes;
      folder.count += 1;
    }
    folder.files.push(file);
  }
  const sort = (folder: Folder) => {
    folder.folders.sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }));
    folder.files.sort((a, b) => a.path.localeCompare(b.path, undefined, { numeric: true }));
    folder.folders.forEach(sort);
  };
  sort(root);
  return root;
}

const nameOf = (path: string) => path.slice(path.lastIndexOf("/") + 1);

function Tree({
  folder,
  depth,
  selected,
  changes,
  closed,
  onToggle,
  onOpen,
}: {
  folder: Folder;
  depth: number;
  selected?: string;
  changes: ReadonlyMap<string, Change>;
  closed: ReadonlySet<string>;
  onToggle: (path: string) => void;
  onOpen: (path: string) => void;
}) {
  const indent = { paddingLeft: 12 + depth * 16 };
  return (
    <>
      {folder.folders.map((child) => {
        const open = !closed.has(child.path);
        const Chevron = open ? ChevronDown : ChevronRight;
        const Icon = open ? FolderOpen : Folder;
        return (
          <li key={"d:" + child.path} role="treeitem" aria-expanded={open}>
            <button
              type="button"
              className="ws-row"
              style={indent}
              onClick={() => onToggle(child.path)}
            >
              <Chevron aria-hidden="true" className="ws-chevron" />
              <Icon aria-hidden="true" className="ws-folder" />
              <span className="ws-name">{child.name}</span>
              <span className="ws-meta">{child.count}</span>
            </button>
            {open && (
              <ul role="group">
                <Tree
                  folder={child}
                  depth={depth + 1}
                  selected={selected}
                  changes={changes}
                  closed={closed}
                  onToggle={onToggle}
                  onOpen={onOpen}
                />
              </ul>
            )}
          </li>
        );
      })}
      {folder.files.map((file) => {
        const change = changes.get(file.path);
        return (
          <li key={"f:" + file.path} role="treeitem" aria-selected={file.path === selected}>
            <button
              type="button"
              className="ws-row"
              style={{ paddingLeft: 12 + depth * 16 + 18 }}
              aria-current={file.path === selected ? "true" : undefined}
              onClick={() => onOpen(file.path)}
            >
              <FileIcon path={file.path} />
              <span className="ws-name">{nameOf(file.path)}</span>
              {change && (
                <span
                  className="ws-change"
                  data-change={change}
                  title={
                    change === "added" ? "Added in this version" : "Changed in this version"
                  }
                >
                  {change === "added" ? "A" : "M"}
                </span>
              )}
              <span className="ws-meta">{bytes(file.size_bytes)}</span>
            </button>
          </li>
        );
      })}
    </>
  );
}

// --- the preview --------------------------------------------------------------

const SHOWN_BYTES = 512 * 1024;

function Preview({
  slug,
  version,
  file,
}: {
  slug: string;
  version: number;
  file: WorkspaceFile;
}) {
  const image = IMAGE.test(file.path);
  const key = slug + "@" + version + ":" + file.path + ":" + file.sha256;
  const read = useRead(
    image || file.size_bytes > SHOWN_BYTES ? undefined : key,
    async (signal) => {
      const text = await (await readFile(slug, version, file.path, signal)).text();
      return text.slice(0, 8000).includes(String.fromCharCode(0)) ? undefined : text;
    },
  );
  const url = fileUrl(slug, version, file.path);
  const parts = file.path.split("/");
  let body;
  if (image)
    body = (
      <div className="ws-image">
        <img src={url} alt={file.path} />
      </div>
    );
  else if (file.size_bytes > SHOWN_BYTES)
    body = (
      <p className="ws-note">
        This file is {bytes(file.size_bytes)}, too large to show here. Download it to read it.
      </p>
    );
  else if (read.key !== key && !read.error) body = <p className="ws-note">Loading…</p>;
  else if (read.error)
    body = (
      <p className="ws-note" role="alert">
        {read.error}
      </p>
    );
  else if (read.value === undefined)
    body = <p className="ws-note">Binary file. Download it to open it.</p>;
  else if (read.value === "") body = <p className="ws-note">Empty file.</p>;
  else {
    const lines = read.value.replace(/\n$/, "").split("\n");
    body = (
      <div className="ws-code" role="region" aria-label={"Contents of " + file.path}>
        <table>
          <tbody>
            {lines.map((line, index) => (
              <tr key={index}>
                <td className="ws-line" aria-hidden="true">
                  {index + 1}
                </td>
                <td>
                  <pre>{line || " "}</pre>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    );
  }
  return (
    <section className="ws-preview" aria-label="File">
      <header className="ws-preview-head">
        <nav aria-label="Path" className="ws-path">
          {parts.map((part, index) => (
            <span key={index} data-last={index === parts.length - 1 || undefined}>
              {part}
            </span>
          ))}
        </nav>
        <span className="ws-preview-meta">
          <span>{bytes(file.size_bytes)}</span>
          <span className="ws-sha" title={"sha256 " + file.sha256}>
            {file.sha256.slice(0, 8)}
            <CopyButton value={file.sha256} />
          </span>
          <a className="ws-download" href={url} download={nameOf(file.path)}>
            <Download aria-hidden="true" />
            Download
          </a>
        </span>
      </header>
      {body}
    </section>
  );
}

// --- the page -----------------------------------------------------------------

function Author({
  version,
  runs,
  onSelect,
}: {
  version: Version;
  runs: OperatorUiHostPageProps["runs"];
  onSelect: OnSelect;
}) {
  const by = version.created_by;
  if (by.kind !== "run") return <span>{by.subject ?? by.kind}</span>;
  const run = runs[by.run_id];
  return (
    <span className="ws-author">
      {run ? (
        <button
          type="button"
          title={by.run_id}
          onClick={() =>
            onSelect({ kind: "run", workflowId: run.workflowId, runId: by.run_id })
          }
        >
          {abbrevId(by.run_id)}
        </button>
      ) : (
        <code title={by.run_id}>{abbrevId(by.run_id)}</code>
      )}
      <span>·</span>
      <code>{by.step}</code>
    </span>
  );
}

/** One workspace's row: its newest version, what wrote it and when. */
function WorkspaceRow({
  workspace,
  runs,
  onSelect,
}: {
  workspace: Workspace;
  runs: OperatorUiHostPageProps["runs"];
  onSelect: OnSelect;
}) {
  const versions = useRead(workspace.slug + "@" + workspace.head_version, (signal) =>
    listVersions(workspace.slug, signal),
  );
  const head = versions.value?.[0];
  const open = () => goTo(workspacesAddress({ slug: workspace.slug }), { replace: false });
  return (
    <tr className="project-row project-list-row" data-workspace={workspace.slug} onClick={open}>
      <td className="project-entity">
        <button
          type="button"
          onClick={(event) => {
            event.stopPropagation();
            open();
          }}
        >
          {workspace.slug}
        </button>
      </td>
      <td>
        <span className="project-flow-count">
          <span>v{workspace.head_version}</span> latest
        </span>
      </td>
      <td>
        {head && (
          <span className="project-flow-count">
            <span>{head.file_count}</span> {head.file_count === 1 ? "file" : "files"} ·{" "}
            {bytes(head.size_bytes)}
          </span>
        )}
      </td>
      <td className="ws-list-author" onClick={(event) => event.stopPropagation()}>
        {head && <Author version={head} runs={runs} onSelect={onSelect} />}
      </td>
      <td className="run-time">{head && <TimeAgo at={Date.parse(head.created_at)} />}</td>
      <td className="project-end">
        <OpenLink label={"Open workspace " + workspace.slug} onOpen={open} />
      </td>
    </tr>
  );
}

function WorkspaceList({
  workspaces,
  runs,
  onSelect,
}: {
  workspaces?: Workspace[];
  runs: OperatorUiHostPageProps["runs"];
  onSelect: OnSelect;
}) {
  return (
    <div className="project-page" data-page="workspaces">
      <Panel label="All workspaces" icon={Layers}>
        {workspaces === undefined ? (
          <p className="ws-note">Loading…</p>
        ) : workspaces.length === 0 ? (
          <p className="ws-note">
            No workspaces yet. A step creates one the first time it loads it by name, with{" "}
            <code>ava.Workspace.load("name", create=True)</code>.
          </p>
        ) : (
          <table aria-label="Workspaces">
            <tbody>
              {workspaces.map((workspace) => (
                <WorkspaceRow
                  key={workspace.slug}
                  workspace={workspace}
                  runs={runs}
                  onSelect={onSelect}
                />
              ))}
            </tbody>
          </table>
        )}
      </Panel>
    </div>
  );
}

interface WorkspacesPageProps extends OperatorUiHostPageProps, WorkspaceView {}

/** A file explorer for the operator's workspaces: pick one, a version, then a file. */
export function WorkspacesPage({ slug, version, path, runs, onSelect }: WorkspacesPageProps) {
  // A step that changed a workspace publishes its next version before its run ends.
  const ended = Object.values(runs).filter((run) => !runStatusLive(run.status)).length;
  const [focus, setFocus] = useState(0);
  useEffect(() => {
    const again = () => setFocus((count) => count + 1);
    window.addEventListener("focus", again);
    return () => window.removeEventListener("focus", again);
  }, []);
  const list = useRead("list:" + ended + ":" + focus, (signal) => listWorkspaces(signal));
  const workspaces = list.value;
  const shown: Workspace | undefined = workspaces?.find((item) => item.slug === slug);
  const head = shown?.head_version;
  const versions = useRead(shown && shown.slug + "@" + head, (signal) =>
    listVersions(shown!.slug, signal),
  );
  const at = version ?? head;
  const current = versions.value?.find((item) => item.version === at);
  const parent = current?.parent_version ?? undefined;
  const files = useRead(
    shown && at !== undefined ? shown.slug + "@" + at : undefined,
    (signal) => listFiles(shown!.slug, at!, signal),
  );
  const before = useRead(
    shown && parent !== undefined ? shown.slug + "@" + parent : undefined,
    (signal) => listFiles(shown!.slug, parent!, signal),
  );
  const [filter, setFilter] = useState("");
  const [closed, setClosed] = useState<ReadonlySet<string>>(new Set());

  const go = (next: WorkspaceView) => goTo(workspacesAddress(next), { replace: false });
  const all = files.value ?? [];
  const changes = useMemo(() => {
    const map = new Map<string, Change>();
    if (parent === undefined || !before.value) return map;
    const old = new Map(before.value.map((file) => [file.path, file.sha256]));
    for (const file of all) {
      const sha = old.get(file.path);
      if (sha === undefined) map.set(file.path, "added");
      else if (sha !== file.sha256) map.set(file.path, "changed");
    }
    return map;
  }, [all, before.value, parent]);
  const removed = useMemo(() => {
    if (parent === undefined || !before.value) return [];
    const now = new Set(all.map((file) => file.path));
    return before.value.filter((file) => !now.has(file.path)).map((file) => file.path);
  }, [all, before.value, parent]);
  const needle = filter.trim().toLowerCase();
  const matched = needle ? all.filter((file) => file.path.toLowerCase().includes(needle)) : all;
  const tree = useMemo(() => treeOf(matched), [matched]);
  const selected = all.find((file) => file.path === path);
  // Opening a workspace shows a file at once: a README, else the first changed file, else the first.
  const fallback =
    all.find((file) => /^readme(\.|$)/i.test(file.path)) ??
    all.find((file) => changes.has(file.path)) ??
    tree.files[0] ??
    all[0];
  const open = selected ?? (path === undefined ? fallback : undefined);

  if (list.error)
    return (
      <div className="project-page">
        <p role="alert">{list.error}</p>
      </div>
    );
  if (slug === undefined)
    return <WorkspaceList workspaces={workspaces} runs={runs} onSelect={onSelect} />;
  if (workspaces && !shown)
    return (
      <div className="project-page ws-page" data-page="workspaces">
        <Panel label="Workspace" icon={FolderOpen}>
          <p className="ws-note">This operator has no workspace named {slug}.</p>
        </Panel>
      </div>
    );
  if (!shown) return null;
  return (
    <div className="project-page ws-page" data-page="workspace">
      <section className="project-panel ws-explorer" aria-label={"Workspace " + shown.slug}>
        <header className="ws-toolbar">
          <span className="project-panel-icon" aria-hidden="true">
            <FolderOpen />
          </span>
          <h2 className="shell-label">{shown.slug}</h2>
          <label className="ws-version">
            <span className="sr-only">Version</span>
            <select
              value={at}
              onChange={(event) => {
                const next = Number(event.target.value);
                go({ slug: shown.slug, version: next === head ? undefined : next, path });
              }}
            >
              {(
                versions.value ?? (head === undefined ? [] : [{ version: head } as Version])
              ).map((item) => (
                <option key={item.version} value={item.version}>
                  v{item.version}
                  {item.version === head ? " · latest" : ""}
                  {item.file_count !== undefined ? " · " + plural(item.file_count, "file") : ""}
                </option>
              ))}
            </select>
          </label>
          {current && (
            <span className="ws-version-meta">
              <Author version={current} runs={runs} onSelect={onSelect} />
              <span>·</span>
              <TimeAgo at={Date.parse(current.created_at)} />
              {current.merged && <span className="ws-tag">merge</span>}
            </span>
          )}
          {version !== undefined && version !== head && (
            <button
              type="button"
              className="ws-latest"
              onClick={() => go({ slug: shown.slug, path })}
            >
              Go to latest
            </button>
          )}
        </header>
        <div className="ws-body">
          <aside className="ws-files" aria-label="Files">
            <label className="ws-filter">
              <Search aria-hidden="true" />
              <input
                type="search"
                placeholder="Filter files"
                value={filter}
                onChange={(event) => setFilter(event.target.value)}
              />
            </label>
            {files.error ? (
              <p className="ws-note" role="alert">
                {files.error}
              </p>
            ) : files.value === undefined ? (
              <p className="ws-note">Loading…</p>
            ) : all.length === 0 ? (
              <p className="ws-note">No files in this version.</p>
            ) : matched.length === 0 ? (
              <p className="ws-note">No file matches “{filter}”.</p>
            ) : (
              <ul role="tree" className="ws-tree">
                <Tree
                  folder={tree}
                  depth={0}
                  selected={open?.path}
                  changes={changes}
                  closed={needle ? new Set() : closed}
                  onToggle={(folder) =>
                    setClosed((now) => {
                      const next = new Set(now);
                      if (!next.delete(folder)) next.add(folder);
                      return next;
                    })
                  }
                  onOpen={(file) => go({ slug: shown.slug, version, path: file })}
                />
              </ul>
            )}
            {removed.length > 0 && (
              <div className="ws-removed">
                <p>Removed in v{at}</p>
                <ul>
                  {removed.map((file) => (
                    <li key={file}>
                      <button
                        type="button"
                        title={"Open it in v" + parent}
                        onClick={() => go({ slug: shown.slug, version: parent, path: file })}
                      >
                        {file}
                      </button>
                    </li>
                  ))}
                </ul>
              </div>
            )}
            <footer className="ws-summary">
              {plural(all.length, "file")} ·{" "}
              {bytes(all.reduce((sum, file) => sum + file.size_bytes, 0))}
              {parent !== undefined && before.value && (
                <>
                  {" · "}
                  {changes.size + removed.length === 0
                    ? "no change from v" + parent
                    : plural(changes.size + removed.length, "change") + " from v" + parent}
                </>
              )}
            </footer>
          </aside>
          {open && at !== undefined ? (
            <Preview slug={shown.slug} version={at} file={open} />
          ) : (
            <section className="ws-preview" aria-label="File">
              <p className="ws-note">
                {path !== undefined && files.value
                  ? "v" + at + " has no file " + path + "."
                  : "Pick a file to read it."}
              </p>
            </section>
          )}
        </div>
      </section>
    </div>
  );
}
