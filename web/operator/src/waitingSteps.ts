import { useEffect, useRef, useState } from "react";

import type { RunSnapshotMsg } from "./model";

export const WAITING_FOR_PLACE = "Waiting for a free place";
export const WAITING_FOR_PLACE_REASON = `${WAITING_FOR_PLACE}. This step starts by itself.`;

const RUN_GOING = ["running", "admitted"];
const DONE = ["success", "succeeded", "reused", "skipped"];
// Delta's "ready" is a step of a paused run, so it does not start by itself.
const NOT_STARTED = ["pending", "blocked", "intended"];
// Kinds of node that no worker runs, so they wait for something else than a place.
const NOT_WORK = ["wait", "run", "machine"];

/**
 * The steps that could run now but have not started: the run is going and every step
 * before them is done. Whether a map's `max_parallel`, the host's maximum of steps at
 * once or a machine that is still starting keeps them back, they start by themselves.
 * A mapped step is named by its items once it has them.
 */
export function waitingSteps(run: RunSnapshotMsg | undefined): string[] {
  const topology = run?.topology;
  if (!run || !topology || !RUN_GOING.includes(run.summary?.status ?? "")) return [];
  const status = new Map(run.nodes.map((node) => [node.nodeId, node.status]));
  const notReady = new Set<string>();
  for (const [nodeId, { children }] of Object.entries(topology.graph))
    if (!DONE.includes(status.get(nodeId) ?? ""))
      for (const child of children) notReady.add(child);
  const waits = (nodeId: string, step: string) =>
    !notReady.has(step) &&
    !NOT_WORK.includes(topology.nodeTypes[step] ?? "") &&
    NOT_STARTED.includes(status.get(nodeId) ?? "pending");
  // Every item counts, also one without a record yet: the local operator adds it on its start.
  return topology.nodeIds.flatMap((step) => {
    const count = run.expansions[step];
    const ids =
      count === undefined ? [step] : Array.from({ length: count }, (_, i) => `${step}[${i}]`);
    return ids.filter((nodeId) => waits(nodeId, step));
  });
}

/**
 * The status word beside a step's name. A step that only waits for a free place reads
 * "waiting", and a mapped step says what its items do: Delta keeps it "blocked" until they
 * all end.
 */
export function stepStatusLabel(
  run: Pick<RunSnapshotMsg, "nodes" | "expansions">,
  nodeId: string,
  status: string | undefined,
  waitingNodes: readonly string[],
): string | undefined {
  if (waitingNodes.includes(nodeId)) return "waiting";
  if (!run.expansions[nodeId] || !NOT_STARTED.includes(status ?? "pending")) return status;
  if (run.nodes.some((node) => node.mapParent === nodeId && node.status === "running"))
    return "running";
  return waitingNodes.some((id) => id.startsWith(`${nodeId}[`)) ? "waiting" : status;
}

const CARD_DELAY_MS = 3_000;

/**
 * Of `nodeIds`, those that have been in it for three seconds, one per line: a step that
 * starts at once never flashes a line on its card.
 */
export function useStillWaiting(nodeIds: readonly string[]): string {
  const key = nodeIds.join("\n");
  const since = useRef(new Map<string, number>());
  const [still, setStill] = useState("");
  useEffect(() => {
    const ids = key ? key.split("\n") : [];
    const now = Date.now();
    since.current = new Map(ids.map((id) => [id, since.current.get(id) ?? now]));
    const look = () =>
      setStill(
        ids.filter((id) => Date.now() - since.current.get(id)! >= CARD_DELAY_MS).join("\n"),
      );
    look();
    if (!ids.length) return;
    const timer = window.setInterval(look, 500);
    return () => window.clearInterval(timer);
  }, [key]);
  return still;
}
