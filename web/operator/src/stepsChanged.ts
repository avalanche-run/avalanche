import type { FlowInfoMsg, RunSnapshotMsg } from "./model";

/** The steps, their order and their kinds: what a flow's graph is drawn from. */
export type FlowSteps = Pick<FlowInfoMsg, "nodeIds" | "graph" | "nodeTypes">;

function stepList({ nodeIds, graph, nodeTypes }: FlowSteps): string {
  return JSON.stringify(
    [...nodeIds]
      .sort()
      .map((id) => [id, nodeTypes[id] ?? "", [...(graph[id]?.children ?? [])].sort()]),
  );
}

/**
 * Whether a run's steps or their order differ from the flow's current ones. False when
 * that is not known: a state machine, a run whose definition the host does not have, or a
 * change only to the code inside the steps.
 */
export function stepsChanged(
  run: RunSnapshotMsg | undefined,
  workflow: FlowInfoMsg | undefined,
  current: FlowSteps | undefined = workflow,
): boolean {
  const ran = run?.topology;
  if (!ran || !current || !workflow || workflow.machineSpec) return false;
  // Without its definition a host still lists the run's steps, but not their order or kinds.
  if (Object.keys(ran.nodeTypes).length === 0) return false;
  // A map's items are steps of the run only.
  const items = new Set(run.nodes.filter((node) => node.mapParent).map((node) => node.nodeId));
  const nodeIds = ran.nodeIds.filter((id) => !items.has(id));
  return stepList({ ...ran, nodeIds }) !== stepList(current);
}
