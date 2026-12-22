import type { FlowInfoMsg } from "@avalanche-run/operator-ui";

import { projectOf } from "./address";

function byName(a: string, b: string): number {
  return a.localeCompare(b, undefined, { sensitivity: "base", numeric: true });
}

/** The projects by name, each with its flows. */
export function projectTree(flows: readonly FlowInfoMsg[]): [string, FlowInfoMsg[]][] {
  const projects = new Map<string, FlowInfoMsg[]>();
  for (const flow of flows) {
    const project = projectOf(flow);
    const listed = projects.get(project);
    if (listed) listed.push(flow);
    else projects.set(project, [flow]);
  }
  for (const listed of projects.values())
    listed.sort((a, b) => byName(a.displayName, b.displayName));
  return [...projects].sort(([a], [b]) => byName(a, b));
}
