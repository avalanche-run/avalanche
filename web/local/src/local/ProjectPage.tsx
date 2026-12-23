import {
  DataflowsScreen,
  describeCron,
  type FlowInfoMsg,
  type GrpcWebOperatorApi,
  type OperatorUiHostPageProps,
  type RunSummaryMsg,
} from "@avalanche-run/operator-ui";
import {
  Activity,
  CalendarClock,
  LayoutList,
  Settings,
  Table2,
  Workflow,
  type LucideIcon,
} from "lucide-react";
import { useMemo, useState } from "react";

import { goTo, projectAddress, type ProjectTab, type ProjectView } from "./address";
import { CLOUD_UI } from "./cloud";
import { DeployButton, LinkButton } from "./DeployButton";
import { ProjectSettings } from "./ProjectSettings";
import { IdText, LoadCounts, OpenLink, Panel, runsOf, StatusCounts } from "./RunsTable";
import { RunList } from "./runList";
import "./project.css";

const TABS: { tab: ProjectTab; label: string; icon: LucideIcon }[] = [
  { tab: "flows", label: "Overview", icon: LayoutList },
  { tab: "runs", label: "Runs", icon: Activity },
  { tab: "schedules", label: "Schedules", icon: CalendarClock },
  { tab: "dataflows", label: "Data flows", icon: Table2 },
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

function FlowName({
  flow,
  onSelect,
}: {
  flow: FlowInfoMsg;
  onSelect: SectionProps["onSelect"];
}) {
  return (
    <div className="project-flow">
      <button
        type="button"
        title={flow.relativeFile}
        onClick={(event) => {
          event.stopPropagation();
          onSelect({ kind: "workflow", workflowId: flow.workflowId });
        }}
      >
        {flow.displayName}
      </button>
      <IdText value={flow.flowName ?? flow.displayName} />
    </div>
  );
}

function Triggers({ flow }: { flow: FlowInfoMsg }) {
  if (!flow.cron && !flow.webhookPath) return <span className="project-quiet">Manual</span>;
  return (
    <div className="project-triggers">
      {flow.cron && (
        <span
          title={describeCron(flow.cron)}
          data-off={flow.scheduleEnabled ? undefined : true}
        >
          cron {flow.cron}
        </span>
      )}
      {flow.webhookPath && <span>webhook</span>}
    </div>
  );
}

function Overview({
  flows,
  runs,
  onSelect,
  onRuns,
}: SectionProps & { onRuns: (status: string) => void }) {
  const byFlow = new Map<string, RunSummaryMsg[]>();
  for (const run of runs)
    byFlow.set(run.workflowId, [...(byFlow.get(run.workflowId) ?? []), run]);
  const enabled = flows.filter((flow) => flow.cron && flow.scheduleEnabled).length;
  return (
    <section className="project-overview">
      <dl className="project-facts">
        <div>
          <dt className="shell-label">Flows</dt>
          <dd>{flows.length}</dd>
        </div>
        <div>
          <dt className="shell-label">Enabled schedules</dt>
          <dd>{enabled}</dd>
        </div>
        <div>
          <dt className="shell-label">Runs now</dt>
          <dd>
            <LoadCounts runs={runs} onOpen={onRuns} />
          </dd>
        </div>
      </dl>
      <Panel label="Flows" icon={Workflow}>
        <table aria-label="Flows">
          <tbody>
            {flows.map((flow) => {
              const open = () => onSelect({ kind: "workflow", workflowId: flow.workflowId });
              const flowRuns = byFlow.get(flow.workflowId) ?? [];
              return (
                <tr key={flow.workflowId} className="project-row" onClick={open}>
                  <td>
                    <FlowName flow={flow} onSelect={onSelect} />
                  </td>
                  <td>
                    <Triggers flow={flow} />
                  </td>
                  <td>
                    <StatusCounts runs={flowRuns} onOpen={open} />
                  </td>
                  <td>{flowRuns.length > 0 && <LoadCounts runs={flowRuns} onOpen={open} />}</td>
                  <td className="project-end">
                    <OpenLink label={`Open flow ${flow.displayName}`} onOpen={open} />
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </Panel>
    </section>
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
        <code data-off={enabled ? undefined : true}>{flow.cron}</code>
        {words && <span className="project-quiet">{words}</span>}
      </td>
      <td>
        <span className="project-state" data-on={enabled ? true : undefined}>
          {enabled ? "Enabled" : "Disabled"}
        </span>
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
        </button>
        {error && <p role="alert">{error}</p>}
      </td>
      <td className="project-quiet">
        {enabled && flow.nextRunAt > 0 ? (
          <time dateTime={new Date(flow.nextRunAt * 1000).toISOString()}>
            {new Date(flow.nextRunAt * 1000).toLocaleString()}
          </time>
        ) : (
          "—"
        )}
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
    <Panel label="Schedules" icon={CalendarClock}>
      {scheduled.length === 0 ? (
        <p className="project-empty">
          No flow of this project has a schedule. Add <code>cron=</code> to a flow to run it on
          one.
        </p>
      ) : (
        <table aria-label="Schedules">
          <thead>
            <tr>
              <th scope="col">Flow</th>
              <th scope="col">Cron</th>
              <th scope="col">State</th>
              <th scope="col">Next run</th>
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

/** One project: the cloud console's tabs and Deploy. The address holds the tab and its view. */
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
      <div className="project-header">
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
        {CLOUD_UI && (
          <div className="project-actions">
            <LinkButton project={project} />
            <DeployButton api={api} project={project} />
          </div>
        )}
      </div>
      {tab === "flows" && (
        <Overview
          flows={listed}
          runs={projectRuns}
          onSelect={onSelect}
          onRuns={(next) => show({ tab: "runs", status: next })}
        />
      )}
      {tab === "runs" && (
        <RunList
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
