import {
  RunStatus,
  runStatusLive,
  TimeAgo,
  type FlowInfoMsg,
  type OperatorUiHostPageProps,
  type RunSummaryMsg,
} from "@avalanche-run/operator-ui";
import { FolderTree } from "lucide-react";
import { useEffect } from "react";

import { goTo, projectAddress } from "./address";
import { FirstProject } from "./FirstProject";
import { projectTree } from "./projects";
import { RunButton, runsOf } from "./RunsTable";

function OpenProject({ project }: { project: string }) {
  useEffect(() => goTo(projectAddress(project), { replace: true }), [project]);
  return null;
}

function NothingLoaded() {
  return (
    <div className="project-page" data-page="nothing-loaded">
      <h1 className="shell-page-title">No flow could be loaded</h1>
      <p className="project-quiet">
        The sidebar says why. A fixed project shows up here by itself, without a restart.
      </p>
    </div>
  );
}

function ProjectRow({
  project,
  flows,
  runs,
  onSelect,
}: {
  project: string;
  flows: readonly FlowInfoMsg[];
  runs: readonly RunSummaryMsg[];
  onSelect: OperatorUiHostPageProps["onSelect"];
}) {
  const scheduled = flows.filter((flow) => flow.cron);
  const newest = runs.at(0);
  return (
    <tr data-project-row={project}>
      <td>
        <div className="project-flow">
          <FolderTree aria-hidden="true" />
          <button
            type="button"
            onClick={() => goTo(projectAddress(project), { replace: false })}
          >
            {project}
          </button>
        </div>
      </td>
      <td>{flows.length}</td>
      <td>
        {scheduled.length === 0
          ? "—"
          : `${scheduled.filter((flow) => flow.scheduleEnabled).length} of ${scheduled.length} on`}
      </td>
      <td>{runs.filter((run) => runStatusLive(run.status)).length}</td>
      <td>
        {newest ? (
          <RunButton run={newest} onSelect={onSelect}>
            <RunStatus status={newest.status} />
            <TimeAgo className="project-quiet" at={newest.triggeredAt * 1000} />
          </RunButton>
        ) : (
          <span className="project-quiet">No runs yet</span>
        )}
      </td>
    </tr>
  );
}

/** The projects, or how to create the first one. The root opens an only project itself. */
export function HomePage({
  catalog,
  runs,
  onSelect,
  list,
}: OperatorUiHostPageProps & {
  /** The list was asked for, so it is shown for one project too. */
  list: boolean;
}) {
  const projects = projectTree(catalog.workflows);
  const [first, second] = projects;
  if (!first) return catalog.diagnostics.length > 0 ? <NothingLoaded /> : <FirstProject />;
  if (!second && !list) return <OpenProject project={first[0]} />;
  return (
    <div className="project-page" data-page="projects">
      <h1 className="shell-page-title">Projects</h1>
      {!second && catalog.startedIn !== undefined && (
        <p className="project-quiet">
          Showing one project: <code>ava dev</code> was started in{" "}
          <strong>{catalog.startedIn}</strong>. Start it in the folder above to see several.
        </p>
      )}
      <section className="project-panel" aria-label="Projects">
        <table aria-label="Projects">
          <thead>
            <tr>
              <th scope="col">Project</th>
              <th scope="col">Flows</th>
              <th scope="col">Schedules</th>
              <th scope="col">Runs now</th>
              <th scope="col">Newest run</th>
            </tr>
          </thead>
          <tbody>
            {projects.map(([project, flows]) => (
              <ProjectRow
                key={project}
                project={project}
                flows={flows}
                runs={runsOf(flows, runs)}
                onSelect={onSelect}
              />
            ))}
          </tbody>
        </table>
      </section>
    </div>
  );
}
