import type { FlowInfoMsg, OperatorUiScreen } from "@avalanche-run/operator-ui";
import { useSyncExternalStore } from "react";

/** The page an address names, before the catalog says whether it exists. */
export type Page =
  | { kind: "home" }
  | { kind: "project"; project: string }
  | { kind: "flow"; project: string; flowName: string }
  | { kind: "run"; project: string; runId: string }
  | { kind: "screen"; screen: OperatorUiScreen }
  | { kind: "unknown" };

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
  if (area === "projects" && project !== undefined) {
    if (segments.length === 2) return { kind: "project", project };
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

export function projectAddress(project: string): string {
  return `/projects/${encodeURIComponent(project)}`;
}

export function flowAddress(project: string, flowName: string): string {
  return `${projectAddress(project)}/flows/${encodeURIComponent(flowName)}`;
}

export function runAddress(project: string, runId: string): string {
  return `${projectAddress(project)}/runs/${encodeURIComponent(runId)}`;
}

export function screenAddress(screen: OperatorUiScreen): string {
  if (screen.kind === "dataflows") return "/dataflows";
  return screen.focusName === undefined
    ? "/integrations"
    : `/integrations?${new URLSearchParams({ integration: screen.focusName }).toString()}`;
}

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
