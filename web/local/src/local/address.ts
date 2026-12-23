import type { FlowInfoMsg, OperatorUiScreen } from "@avalanche-run/operator-ui";
import { useSyncExternalStore } from "react";

/** The console's names for the tabs this UI has; Overview is `flows`. */
export const PROJECT_TABS = ["flows", "runs", "schedules", "dataflows", "settings"] as const;
export type ProjectTab = (typeof PROJECT_TABS)[number];
export type SettingsSection = "integrations" | "env";

/** What the project page shows: `status` filters the runs, `section` is of Settings. */
export interface ProjectView {
  tab: ProjectTab;
  status?: string;
  section?: SettingsSection;
}

/** What the workspaces page shows: a workspace, one of its versions (else the newest) and a file. */
export interface WorkspaceView {
  slug?: string;
  version?: number;
  path?: string;
}

/** The page an address names, before the catalog says whether it exists. */
export type Page =
  | { kind: "home" }
  | { kind: "projects" }
  | ({ kind: "project"; project: string } & ProjectView)
  | { kind: "flow"; project: string; flowName: string }
  | { kind: "run"; project: string; runId: string }
  | { kind: "activity"; status?: string }
  | ({ kind: "workspaces" } & WorkspaceView)
  | { kind: "screen"; screen: OperatorUiScreen }
  | { kind: "unknown" };

function projectView(query: URLSearchParams): ProjectView {
  // An unknown tab opens Overview, as in the console.
  const tab = PROJECT_TABS.find((item) => item === query.get("tab")) ?? "flows";
  if (tab === "settings")
    return { tab, section: query.get("section") === "env" ? "env" : "integrations" };
  return { tab, status: (tab === "runs" && query.get("status")) || undefined };
}

function workspaceView(query: URLSearchParams): WorkspaceView {
  const version = Number(query.get("version") ?? "");
  return {
    slug: query.get("workspace") || undefined,
    version:
      query.get("version") && Number.isInteger(version) && version >= 0 ? version : undefined,
    path: query.get("path") || undefined,
  };
}

function decodeSegment(segment: string): string {
  try {
    return decodeURIComponent(segment);
  } catch {
    // A malformed escape (`/projects/%E0`) names no page; it must not blank the UI.
    return segment;
  }
}

/** Reads an address. The shapes are the cloud console's. */
export function pageAt(address: string): Page {
  const url = new URL(address, "http://operator.local");
  const segments = url.pathname.split("/").filter(Boolean).map(decodeSegment);
  const [area, project, section, name] = segments;
  // The file's own name opened the UI before its pages had addresses.
  if (area === undefined || (area === "index.html" && segments.length === 1))
    return { kind: "home" };
  if (area === "integrations" && segments.length === 1) {
    const focusName = url.searchParams.get("integration") ?? undefined;
    return { kind: "screen", screen: { kind: "integrations", focusName } };
  }
  if (area === "dataflows" && segments.length === 1)
    return { kind: "screen", screen: { kind: "dataflows" } };
  if (area === "activity" && segments.length === 1)
    return { kind: "activity", status: url.searchParams.get("status") || undefined };
  if (area === "workspaces" && segments.length === 1)
    return { kind: "workspaces", ...workspaceView(url.searchParams) };
  if (area === "projects" && segments.length === 1) return { kind: "projects" };
  if (area === "projects" && project !== undefined) {
    if (segments.length === 2)
      return { kind: "project", project, ...projectView(url.searchParams) };
    if (segments.length === 4 && section === "flows")
      return { kind: "flow", project, flowName: name };
    if (segments.length === 4 && section === "runs")
      return { kind: "run", project, runId: name };
  }
  return { kind: "unknown" };
}

/** The operator puts every flow in a project. */
export function projectOf(flow: FlowInfoMsg): string {
  if (flow.project === undefined)
    throw new Error(`The operator sent no project for ${flow.workflowId}`);
  return flow.project;
}

export function projectAddress(project: string, view: ProjectView = { tab: "flows" }): string {
  const query = new URLSearchParams();
  if (view.tab !== "flows") query.set("tab", view.tab);
  if (view.section !== undefined) query.set("section", view.section);
  if (view.status !== undefined) query.set("status", view.status);
  const search = query.toString();
  return `/projects/${encodeURIComponent(project)}${search && `?${search}`}`;
}

export function flowAddress(project: string, flowName: string): string {
  return `${projectAddress(project)}/flows/${encodeURIComponent(flowName)}`;
}

export function runAddress(project: string, runId: string): string {
  return `${projectAddress(project)}/runs/${encodeURIComponent(runId)}`;
}

export function activityAddress(status?: string): string {
  return status === undefined
    ? "/activity"
    : `/activity?${new URLSearchParams({ status }).toString()}`;
}

export function workspacesAddress(view: WorkspaceView = {}): string {
  const query = new URLSearchParams();
  if (view.slug !== undefined) query.set("workspace", view.slug);
  if (view.version !== undefined) query.set("version", String(view.version));
  if (view.path !== undefined) query.set("path", view.path);
  const search = query.toString();
  return search ? "/workspaces?" + search : "/workspaces";
}

export function screenAddress(screen: OperatorUiScreen): string {
  if (screen.kind === "dataflows") return "/dataflows";
  return screen.focusName === undefined
    ? "/integrations"
    : `/integrations?${new URLSearchParams({ integration: screen.focusName }).toString()}`;
}

/** The projects list, which `/` opens as the project itself. */
export const PROJECTS_ADDRESS = "/projects";

const listeners = new Set<() => void>();

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  window.addEventListener("popstate", listener);
  return () => {
    listeners.delete(listener);
    window.removeEventListener("popstate", listener);
  };
}

function currentAddress(): string {
  return window.location.pathname + window.location.search;
}

export function useAddress(): string {
  return useSyncExternalStore(subscribe, currentAddress);
}

/** Goes to an address. `replace` leaves no way back to the current one. */
export function goTo(address: string, { replace }: { replace: boolean }): void {
  if (address === currentAddress()) return;
  if (replace) window.history.replaceState(null, "", address);
  else window.history.pushState(null, "", address);
  for (const listener of listeners) listener();
}
