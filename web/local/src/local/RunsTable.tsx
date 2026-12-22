import {
  compareNewestRun,
  formatElapsedSeconds,
  RunStatus,
  TimeAgo,
  type FlowInfoMsg,
  type OperatorUiHostPageProps,
  type RunSummaryMsg,
} from "@avalanche-run/operator-ui";
import { useState, type ReactNode } from "react";

import "./project.css";

const RUNS_SHOWN = 50;

type OnSelect = OperatorUiHostPageProps["onSelect"];

/** The runs of these flows, newest first. */
export function runsOf(
  flows: readonly FlowInfoMsg[],
  runs: OperatorUiHostPageProps["runs"],
): RunSummaryMsg[] {
  const served = new Set(flows.map((flow) => flow.workflowId));
  return Object.values(runs)
    .filter((run) => served.has(run.workflowId))
    .sort(compareNewestRun);
}

export function Panel({ label, children }: { label: string; children: ReactNode }) {
  return (
    <section className="project-panel" aria-label={label}>
      <h2 className="shell-label">{label}</h2>
      {children}
    </section>
  );
}

export function RunButton({
  run,
  onSelect,
  children,
}: {
  run: RunSummaryMsg;
  onSelect: OnSelect;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      title={run.runId}
      onClick={() => onSelect({ kind: "run", workflowId: run.workflowId, runId: run.runId })}
    >
      {children}
    </button>
  );
}

interface RunsTableProps {
  /** The flows of the runs, for their names. */
  flows: readonly FlowInfoMsg[];
  /** Newest first. */
  runs: readonly RunSummaryMsg[];
  onSelect: OnSelect;
  status?: string;
  onStatus: (status: string | undefined) => void;
  /** Says which project each run is of. */
  showProject?: boolean;
}

/** Runs with a status filter, for one project or for all of them. */
export function RunsTable({
  flows,
  runs,
  onSelect,
  status,
  onStatus,
  showProject = false,
}: RunsTableProps) {
  const [shown, setShown] = useState(RUNS_SHOWN);
  const byId = new Map(flows.map((flow) => [flow.workflowId, flow]));
  const counts = new Map<string, number>();
  for (const run of runs) counts.set(run.status, (counts.get(run.status) ?? 0) + 1);
  // The filter in the address stays removable when no run has it.
  if (status !== undefined && !counts.has(status)) counts.set(status, 0);
  const matching = status === undefined ? runs : runs.filter((run) => run.status === status);
  const filters: [string | undefined, string, number][] = [
    [undefined, "All", runs.length],
    ...[...counts]
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([name, count]): [string, string, number] => [name, name, count]),
  ];
  return (
    <>
      <div className="project-filters" role="group" aria-label="Status">
        {filters.map(([value, label, count]) => (
          <button
            key={label}
            type="button"
            aria-pressed={value === status}
            onClick={() => {
              setShown(RUNS_SHOWN);
              onStatus(value);
            }}
          >
            {label} <span>{count}</span>
          </button>
        ))}
      </div>
      <Panel label="Runs">
        {matching.length === 0 ? (
          <p>
            {runs.length > 0
              ? `No run is ${status} now`
              : flows.length > 0
                ? "No runs yet. Open a flow and press Run."
                : "No runs yet"}
          </p>
        ) : (
          <table aria-label="Runs">
            <thead>
              <tr>
                <th scope="col">Run</th>
                {showProject && <th scope="col">Project</th>}
                <th scope="col">Flow</th>
                <th scope="col">Status</th>
                <th scope="col">Started</th>
                <th scope="col">Duration</th>
              </tr>
            </thead>
            <tbody>
              {matching.slice(0, shown).map((run) => (
                <tr key={run.runId} data-run={run.runId}>
                  <td>
                    <RunButton run={run} onSelect={onSelect}>
                      {run.label && <span>{run.label}</span>}
                      <code>{run.runId}</code>
                    </RunButton>
                  </td>
                  {showProject && <td>{byId.get(run.workflowId)?.project}</td>}
                  <td>{byId.get(run.workflowId)?.displayName}</td>
                  <td>
                    <RunStatus status={run.status} />
                  </td>
                  <td>
                    <TimeAgo at={run.triggeredAt * 1000} />
                  </td>
                  <td>
                    {run.startedAt && run.endedAt
                      ? formatElapsedSeconds(Math.max(0, run.endedAt - run.startedAt))
                      : "—"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {matching.length > shown && (
          <button
            type="button"
            className="project-more"
            onClick={() => setShown(shown + RUNS_SHOWN)}
          >
            Show more runs ({matching.length - shown})
          </button>
        )}
      </Panel>
    </>
  );
}
