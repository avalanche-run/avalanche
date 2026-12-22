import {
  compareNewestRun,
  describeCron,
  formatElapsedSeconds,
  runStatusLive,
  RunStatus,
  TimeAgo,
  type FlowInfoMsg,
  type OperatorUiHostPageProps,
  type RunSummaryMsg,
} from "@avalanche-run/operator-ui";
import {
  Activity,
  CalendarClock,
  LayoutList,
  RefreshCcwDot,
  Workflow,
  type LucideIcon,
} from "lucide-react";
import { useMemo, useState, type ReactNode } from "react";

import { goTo, projectAddress, type ProjectTab, type ProjectView } from "./address";
import "./project.css";

const TABS: { tab: ProjectTab; label: string; icon: LucideIcon }[] = [
  { tab: "flows", label: "Overview", icon: LayoutList },
  { tab: "runs", label: "Runs", icon: Activity },
  { tab: "schedules", label: "Schedules", icon: CalendarClock },
];
const RUNS_SHOWN = 50;

interface ProjectPageProps extends OperatorUiHostPageProps, ProjectView {
  project: string;
  /** The project's flows; never empty. */
  flows: readonly FlowInfoMsg[];
}

type SectionProps = Pick<ProjectPageProps, "flows" | "onSelect"> & {
  /** The project's runs, newest first. */
  runs: readonly RunSummaryMsg[];
};

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div>
      <dt className="shell-label">{label}</dt>
      <dd>{children}</dd>
    </div>
  );
}

function Panel({ label, children }: { label: string; children: ReactNode }) {
  return (
    <section className="project-panel" aria-label={label}>
      <h2 className="shell-label">{label}</h2>
      {children}
    </section>
  );
}

function FlowName({
  flow,
  onSelect,
}: {
  flow: FlowInfoMsg;
  onSelect: SectionProps["onSelect"];
}) {
  const Icon = flow.machineSpec ? RefreshCcwDot : Workflow;
  return (
    <div className="project-flow">
      <Icon aria-label={flow.machineSpec ? "State machine" : undefined} />
      <div>
        <button
          type="button"
          onClick={() => onSelect({ kind: "workflow", workflowId: flow.workflowId })}
        >
          {flow.displayName}
        </button>
        <small>{flow.relativeFile}</small>
      </div>
    </div>
  );
}

function Triggers({ flow }: { flow: FlowInfoMsg }) {
  if (!flow.cron && !flow.webhookPath) return <span className="project-quiet">Manual</span>;
  return (
    <div className="project-triggers">
      {flow.cron && (
        <span title={describeCron(flow.cron)}>
          cron {flow.cron}
          {!flow.scheduleEnabled && " · off"}
        </span>
      )}
      {flow.webhookPath && <span>webhook</span>}
    </div>
  );
}

function RunButton({
  run,
  onSelect,
  children,
}: {
  run: RunSummaryMsg;
  onSelect: SectionProps["onSelect"];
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

function Overview({ flows, runs, onSelect }: SectionProps) {
  const newest = new Map<string, RunSummaryMsg>();
  for (const run of runs) if (!newest.has(run.workflowId)) newest.set(run.workflowId, run);
  const scheduled = flows.filter((flow) => flow.cron);
  return (
    <>
      <dl className="project-facts">
        <Fact label="Flows">{flows.length}</Fact>
        <Fact label="Schedules on">
          {scheduled.filter((flow) => flow.scheduleEnabled).length} of {scheduled.length}
        </Fact>
        <Fact label="Runs now">{runs.filter((run) => runStatusLive(run.status)).length}</Fact>
      </dl>
      <Panel label="Flows">
        <table aria-label="Flows">
          <thead>
            <tr>
              <th scope="col">Flow</th>
              <th scope="col">Trigger</th>
              <th scope="col">Newest run</th>
            </tr>
          </thead>
          <tbody>
            {flows.map((flow) => {
              const run = newest.get(flow.workflowId);
              return (
                <tr key={flow.workflowId}>
                  <td>
                    <FlowName flow={flow} onSelect={onSelect} />
                  </td>
                  <td>
                    <Triggers flow={flow} />
                  </td>
                  <td>
                    {run ? (
                      <RunButton run={run} onSelect={onSelect}>
                        <RunStatus status={run.status} />
                        <TimeAgo className="project-quiet" at={run.triggeredAt * 1000} />
                      </RunButton>
                    ) : (
                      <span className="project-quiet">No runs yet</span>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </Panel>
    </>
  );
}

function Runs({
  flows,
  runs,
  onSelect,
  status,
  onStatus,
}: SectionProps & { status?: string; onStatus: (status: string | undefined) => void }) {
  const [shown, setShown] = useState(RUNS_SHOWN);
  const names = new Map(flows.map((flow) => [flow.workflowId, flow.displayName]));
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
          <p>{runs.length === 0 ? "No runs yet" : `No run is ${status} now`}</p>
        ) : (
          <table aria-label="Runs">
            <thead>
              <tr>
                <th scope="col">Run</th>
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
                  <td>{names.get(run.workflowId)}</td>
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

function ScheduleRow({
  flow,
  onSelect,
  setScheduleEnabled,
}: { flow: FlowInfoMsg } & Pick<ProjectPageProps, "onSelect" | "setScheduleEnabled">) {
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string>();
  const enabled = flow.scheduleEnabled;
  const words = describeCron(flow.cron);
  const toggle = async () => {
    setSaving(true);
    setError(undefined);
    try {
      await setScheduleEnabled(flow.workflowId, !enabled);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "The operator refused the change");
    } finally {
      setSaving(false);
    }
  };
  return (
    <tr>
      <td>
        <FlowName flow={flow} onSelect={onSelect} />
      </td>
      <td>
        {words && <span>{words}</span>}
        <code>{flow.cron}</code>
      </td>
      <td>
        {enabled && flow.nextRunAt > 0 ? (
          <time dateTime={new Date(flow.nextRunAt * 1000).toISOString()}>
            {new Date(flow.nextRunAt * 1000).toLocaleString()}
          </time>
        ) : (
          "—"
        )}
      </td>
      <td>
        <button
          type="button"
          role="switch"
          className="project-switch"
          aria-checked={enabled}
          aria-label={`Schedule of ${flow.displayName}`}
          disabled={saving}
          onClick={() => void toggle()}
        >
          <span aria-hidden="true" />
          {enabled ? "On" : "Off"}
        </button>
        {error && <p role="alert">{error}</p>}
      </td>
    </tr>
  );
}

function Schedules({
  flows,
  ...controls
}: Pick<ProjectPageProps, "flows" | "onSelect" | "setScheduleEnabled">) {
  const scheduled = flows.filter((flow) => flow.cron);
  return (
    <Panel label="Schedules">
      {scheduled.length === 0 ? (
        <p>
          No flow of this project has a schedule. Add <code>cron=</code> to a flow to run it on
          one.
        </p>
      ) : (
        <table aria-label="Schedules">
          <thead>
            <tr>
              <th scope="col">Flow</th>
              <th scope="col">Cron</th>
              <th scope="col">Next run</th>
              <th scope="col">Schedule</th>
            </tr>
          </thead>
          <tbody>
            {scheduled.map((flow) => (
              <ScheduleRow key={flow.workflowId} flow={flow} {...controls} />
            ))}
          </tbody>
        </table>
      )}
    </Panel>
  );
}

/** One project, with the cloud console's tabs. The address holds the tab and the filter. */
export function ProjectPage({
  project,
  tab,
  status,
  flows,
  runs,
  onSelect,
  setScheduleEnabled,
}: ProjectPageProps) {
  const listed = useMemo(
    () => [...flows].sort((a, b) => a.displayName.localeCompare(b.displayName)),
    [flows],
  );
  const projectRuns = useMemo(() => {
    const served = new Set(flows.map((flow) => flow.workflowId));
    return Object.values(runs)
      .filter((run) => served.has(run.workflowId))
      .sort(compareNewestRun);
  }, [flows, runs]);
  const show = (view: ProjectView) => goTo(projectAddress(project, view), { replace: false });
  return (
    <div key={project} className="project-page" data-project-page={project}>
      <h1 className="sr-only">{project}</h1>
      <nav className="project-tabs" aria-label="Project sections">
        {TABS.map(({ tab: value, label, icon: Icon }) => (
          <button
            key={value}
            type="button"
            aria-current={value === tab ? "page" : undefined}
            onClick={() => show({ tab: value })}
          >
            <Icon aria-hidden="true" />
            {label}
          </button>
        ))}
      </nav>
      {tab === "flows" && <Overview flows={listed} runs={projectRuns} onSelect={onSelect} />}
      {tab === "runs" && (
        <Runs
          flows={listed}
          runs={projectRuns}
          onSelect={onSelect}
          status={status}
          onStatus={(next) => show({ tab, status: next })}
        />
      )}
      {tab === "schedules" && (
        <Schedules flows={listed} onSelect={onSelect} setScheduleEnabled={setScheduleEnabled} />
      )}
    </div>
  );
}
