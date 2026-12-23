import type {
  FlowInfoMsg,
  OperatorUiHostPageProps,
  RunSummaryMsg,
} from "@avalanche-run/operator-ui";
import { Activity, ArrowRight, FolderTree } from "lucide-react";
import { useEffect } from "react";

import { activityAddress, goTo, projectAddress, type ProjectView } from "./address";
import { projectTree } from "./projects";
import { LoadCounts, OpenLink, Panel, runsOf, StatusCounts } from "./RunsTable";

function OpenProject({ project }: { project: string }) {
  useEffect(() => goTo(projectAddress(project), { replace: true }), [project]);
  return null;
}

function NoFlows({ failed }: { failed: boolean }) {
  return (
    <div className="project-page" data-page={failed ? "nothing-loaded" : "no-flows"}>
      <h1 className="shell-page-title">
        {failed ? "No flow could be loaded" : "This project has no flows yet"}
      </h1>
      <p className="project-quiet">
        {failed
          ? "The sidebar says why. A fixed flow shows up here by itself, without a restart."
          : "Add one to a folder that avalanche.toml lists under flows. It shows up here by itself, without a restart."}
      </p>
    </div>
  );
}

function ProjectRow({
  project,
  flows,
  runs,
}: {
  project: string;
  flows: readonly FlowInfoMsg[];
  runs: readonly RunSummaryMsg[];
}) {
  const open = (view?: ProjectView) => goTo(projectAddress(project, view), { replace: false });
  const openRuns = (status: string) => open({ tab: "runs", status });
  return (
    <tr
      data-project-row={project}
      className="project-row project-list-row"
      onClick={() => open()}
    >
      <td className="project-entity">
        <button
          type="button"
          onClick={(event) => {
            event.stopPropagation();
            open();
          }}
        >
          {project}
        </button>
      </td>
      <td>
        <span className="project-flow-count">
          <span>{flows.length}</span> {flows.length === 1 ? "flow" : "flows"}
        </span>
      </td>
      <td>
        <StatusCounts runs={runs} onOpen={openRuns} />
      </td>
      <td>
        <LoadCounts runs={runs} onOpen={openRuns} />
      </td>
      <td className="project-end">
        <OpenLink label={`Open project ${project}`} onOpen={() => open()} />
      </td>
    </tr>
  );
}

/** The projects, or how to create the first one. The root opens an only project itself. */
export function HomePage({
  catalog,
  runs,
  list,
}: OperatorUiHostPageProps & {
  /** The list was asked for, so it is shown for one project too. */
  list: boolean;
}) {
  const projects = projectTree(catalog.workflows);
  const [first, second] = projects;
  if (!first) return <NoFlows failed={catalog.diagnostics.length > 0} />;
  if (!second && !list) return <OpenProject project={first[0]} />;
  return (
    <div className="project-page" data-page="projects">
      <Panel label="All projects" icon={FolderTree}>
        <table aria-label="Projects">
          <tbody>
            {projects.map(([project, flows]) => (
              <ProjectRow
                key={project}
                project={project}
                flows={flows}
                runs={runsOf(flows, runs)}
              />
            ))}
          </tbody>
        </table>
      </Panel>
      <div className="project-activity-link">
        <span>
          <Activity aria-hidden="true" />
          Looking across projects?
        </span>
        <button type="button" onClick={() => goTo(activityAddress(), { replace: false })}>
          Open Activity
          <ArrowRight aria-hidden="true" />
        </button>
      </div>
    </div>
  );
}
