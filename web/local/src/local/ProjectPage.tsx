import {
  DataflowsScreen,
  describeCron,
  runStatusLive,
  RunStatus,
  TimeAgo,
  type FlowInfoMsg,
  type GrpcWebOperatorApi,
  type OperatorUiHostPageProps,
  type RunSummaryMsg,
} from "@avalanche-run/operator-ui";
import {
  Activity,
  CalendarClock,
  LayoutList,
  RefreshCcwDot,
  Rocket,
  Settings,
  Table2,
  Workflow,
  type LucideIcon,
} from "lucide-react";
import { useMemo, useState, type ReactNode } from "react";

import { goTo, projectAddress, type ProjectTab, type ProjectView } from "./address";
import { HOSTING_GUIDE } from "./brand";
import { ProjectSettings } from "./ProjectSettings";
import { Panel, RunButton, runsOf, RunsTable } from "./RunsTable";
import "./project.css";

const TABS: { tab: ProjectTab; label: string; icon: LucideIcon }[] = [
  { tab: "flows", label: "Overview", icon: LayoutList },
  { tab: "runs", label: "Runs", icon: Activity },
  { tab: "schedules", label: "Schedules", icon: CalendarClock },
  { tab: "dataflows", label: "Data flows", icon: Table2 },
  { tab: "deployments", label: "Deployments", icon: Rocket },
  { tab: "settings", label: "Settings", icon: Settings },
];

interface ProjectPageProps extends OperatorUiHostPageProps, ProjectView {
  api: GrpcWebOperatorApi;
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

function Overview({ flows, runs, onSelect }: SectionProps) {
  const newest = new Map<string, RunSummaryMsg>();
  for (const run of runs) if (!newest.has(run.workflowId)) newest.set(run.workflowId, run);
  const scheduled = flows.filter((flow) => flow.cron);
  return (
    <>
      <dl className="project-facts">
        <Fact label="Flows">{flows.length}</Fact>
        <Fact label="Schedules on">
          {scheduled.length === 0
            ? "—"
            : `${scheduled.filter((flow) => flow.scheduleEnabled).length} of ${scheduled.length}`}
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

function Deployments() {
  return (
    <Panel label="Deployments">
      <p>
        Runs on this operator use the code in the project&apos;s folder: save a file, and the
        next run uses it. There is nothing to deploy here. A deployment is a copy of the project
        on Avalanche Cloud, which <code>delta deploy</code> makes.{" "}
        <a href={HOSTING_GUIDE} target="_blank" rel="noreferrer">
          Host on Avalanche Cloud
        </a>
      </p>
    </Panel>
  );
}

/** One project, with the cloud console's tabs. The address holds the tab and its view. */
export function ProjectPage({
  api,
  project,
  tab,
  status,
  section = "integrations",
  flows,
  catalog,
  integrationAccountsEventUlid,
  runs,
  onSelect,
  setScheduleEnabled,
}: ProjectPageProps) {
  const listed = useMemo(
    () => [...flows].sort((a, b) => a.displayName.localeCompare(b.displayName)),
    [flows],
  );
  const served = useMemo(() => new Set(flows.map((flow) => flow.workflowId)), [flows]);
  const projectRuns = useMemo(() => runsOf(flows, runs), [flows, runs]);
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
            onClick={() =>
              show({ tab: value, section: value === "settings" ? "integrations" : undefined })
            }
          >
            <Icon aria-hidden="true" />
            {label}
          </button>
        ))}
      </nav>
      {tab === "flows" && <Overview flows={listed} runs={projectRuns} onSelect={onSelect} />}
      {tab === "runs" && (
        <RunsTable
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
      {tab === "dataflows" && (
        <DataflowsScreen
          api={api}
          workflowIds={served}
          onOpenRun={(runId, workflowId) => onSelect({ kind: "run", workflowId, runId })}
        />
      )}
      {tab === "deployments" && <Deployments />}
      {tab === "settings" && (
        <ProjectSettings
          api={api}
          project={project}
          catalog={catalog}
          flows={listed}
          integrationAccountsEventUlid={integrationAccountsEventUlid}
          section={section}
          onSection={(next) => show({ tab, section: next })}
        />
      )}
    </div>
  );
}
