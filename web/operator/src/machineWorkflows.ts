import type { FlowInfoMsg } from "./model";

/** A flow's Python name: hosts may send a `file::name` selector as its name. */
function flowShortName(flow: FlowInfoMsg): string {
  const separator = flow.name.lastIndexOf("::");
  return separator < 0 ? flow.name : flow.name.slice(separator + 2);
}

/**
 * The catalog workflow each of a machine's work graphs runs, by work name: the
 * workflow of that name in the same root, preferring the machine's own file (as the
 * sidebar lists them). A hook that is a single step has no catalog workflow.
 */
export function machineHookWorkflows(
  machine: FlowInfoMsg,
  catalog: readonly FlowInfoMsg[],
): Map<string, FlowInfoMsg> {
  const found = new Map<string, FlowInfoMsg>();
  for (const work of Object.keys(machine.machineSpec?.work_graphs ?? {})) {
    const named = catalog.filter(
      (flow) =>
        !flow.machineSpec &&
        flowShortName(flow) === work &&
        flow.rootAlias === machine.rootAlias,
    );
    const match =
      named.find((flow) => flow.filePath === machine.filePath) ??
      (named.length === 1 ? named[0] : undefined);
    if (match) found.set(work, match);
  }
  return found;
}
