import {
  compareNewestRun,
  formatElapsedSeconds,
  RunStatus,
  TimeAgo,
  type FlowInfoMsg,
  type OperatorUiHostPageProps,
  type RunSummaryMsg,
} from "@avalanche-run/operator-ui";
import { Activity, ArrowRight, Check, Copy, type LucideIcon } from "lucide-react";
import { useState, type ReactNode } from "react";

import "./project.css";

const RUNS_SHOWN = 50;

type OnSelect = OperatorUiHostPageProps["onSelect"];

/** Below this, a time is a monotonic reading from before 0.20: no clock time is known. */
const CLOCK_TIME_FLOOR = 1_000_000_000;

function ClockTime({ at }: { at?: number }) {
  if (!at || at < CLOCK_TIME_FLOOR) return <>—</>;
  return <TimeAgo at={at * 1000} />;
}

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

/** The console's panel: a header with the icon on an accent square, then the body. */
export function Panel({
  label,
  icon: Icon,
  note,
  action,
  children,
}: {
  label: string;
  icon?: LucideIcon;
  note?: ReactNode;
  action?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section className="project-panel" aria-label={label}>
      <header>
        {Icon && (
          <span className="project-panel-icon" aria-hidden="true">
            <Icon />
          </span>
        )}
        <h2 className="shell-label">{label}</h2>
        {note && <span className="project-quiet">{note}</span>}
        {action && <div className="project-panel-action">{action}</div>}
      </header>
      {children}
    </section>
  );
}

/** A value in mono with a button that copies it, as the console shows IDs. */
export function IdText({ value }: { value: string }) {
  return (
    <span className="project-id">
      <span title={value}>{value}</span>
      <CopyButton value={value} />
    </span>
  );
}

export function CopyButton({ value }: { value: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <span className="project-copy">
      <button
        type="button"
        aria-label={`Copy ${value}`}
        onClick={(event) => {
          event.stopPropagation();
          void navigator.clipboard?.writeText(value).then(() => {
            setCopied(true);
            setTimeout(() => setCopied(false), 1200);
          });
        }}
      >
        {copied ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}
      </button>
      {copied && <span role="status">Copied</span>}
    </span>
  );
}

type Tone = "danger" | "active" | "waiting" | "success" | "neutral";

function toneOf(status: string): Tone {
  if (status === "failed") return "danger";
  if (status === "running") return "active";
  if (status === "queued" || status === "waiting") return "waiting";
  if (status === "succeeded") return "success";
  return "neutral";
}

/** A count of runs with one status, which opens them. */
export function StatusChip({
  tone,
  onOpen,
  children,
}: {
  tone: Tone;
  onOpen: () => void;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      className="project-chip"
      data-tone={tone}
      onClick={(event) => {
        event.stopPropagation();
        onOpen();
      }}
    >
      {children}
    </button>
  );
}

const STATUS_ORDER = [
  "failed",
  "running",
  "queued",
  "waiting",
  "succeeded",
  "cancelled",
  "unknown",
];

/** How many runs have each status, failures first, as in the console. */
export function StatusCounts({
  runs,
  onOpen,
}: {
  runs: readonly RunSummaryMsg[];
  onOpen: (status: string) => void;
}) {
  if (runs.length === 0) return <span className="project-quiet">No runs yet</span>;
  const counts = new Map<string, number>();
  for (const run of runs) counts.set(run.status, (counts.get(run.status) ?? 0) + 1);
  const rank = (status: string) => STATUS_ORDER.indexOf(status) + 1 || 99;
  return (
    <span className="project-chips">
      {[...counts]
        .sort(([a], [b]) => rank(a) - rank(b))
        .map(([status, count]) => (
          <StatusChip key={status} tone={toneOf(status)} onOpen={() => onOpen(status)}>
            {count} {status}
          </StatusChip>
        ))}
    </span>
  );
}

/** Runs going on now: active, then queued. */
export function LoadCounts({
  runs,
  onOpen,
}: {
  runs: readonly RunSummaryMsg[];
  onOpen: (status: string) => void;
}) {
  const active = runs.filter(
    (run) => run.status === "running" || run.status === "waiting",
  ).length;
  const queued = runs.filter((run) => run.status === "queued").length;
  return (
    <span className="project-chips">
      <StatusChip tone={active ? "active" : "neutral"} onOpen={() => onOpen("running")}>
        {active} active
      </StatusChip>
      <StatusChip tone={queued ? "waiting" : "neutral"} onOpen={() => onOpen("queued")}>
        {queued} queued
      </StatusChip>
    </span>
  );
}

export function OpenLink({ label, onOpen }: { label: string; onOpen: () => void }) {
  return (
    <button
      type="button"
      className="project-open"
      aria-label={label}
      onClick={(event) => {
        event.stopPropagation();
        onOpen();
      }}
    >
      Open
      <ArrowRight aria-hidden="true" />
    </button>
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
      onClick={(event) => {
        event.stopPropagation();
        onSelect({ kind: "run", workflowId: run.workflowId, runId: run.runId });
      }}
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
      <Panel label="Runs" icon={Activity}>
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
                <th scope="col">Created</th>
                <th scope="col">Started</th>
                <th scope="col">Ended</th>
                <th scope="col">Duration</th>
              </tr>
            </thead>
            <tbody>
              {matching.slice(0, shown).map((run) => (
                <tr key={run.runId} data-run={run.runId}>
                  <td>
                    <span className="project-run-cell">
                      <RunButton run={run} onSelect={onSelect}>
                        {run.label && <span>{run.label}</span>}
                        <code>{run.runId}</code>
                      </RunButton>
                      <CopyButton value={run.runId} />
                    </span>
                  </td>
                  {showProject && <td>{byId.get(run.workflowId)?.project}</td>}
                  <td>
                    <code>{byId.get(run.workflowId)?.flowName}</code>
                  </td>
                  <td>
                    <RunStatus status={run.status} />
                  </td>
                  <td className="project-quiet">
                    <TimeAgo at={run.triggeredAt * 1000} />
                  </td>
                  <td className="project-quiet">
                    <ClockTime at={run.startedAt} />
                  </td>
                  <td className="project-quiet">
                    <ClockTime at={run.endedAt} />
                  </td>
                  <td className="project-quiet">
                    {run.startedAt && run.endedAt
                      ? formatElapsedSeconds(Math.max(0, run.endedAt - run.startedAt))
                      : "—"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        <footer className="project-coverage">
          {matching.length < runs.length && `${matching.length} of `}
          {runs.length} {runs.length === 1 ? "run" : "runs"}
        </footer>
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
