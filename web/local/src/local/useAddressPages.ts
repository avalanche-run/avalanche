import type {
  CatalogSnapshotMsg,
  FlowInfoMsg,
  OperatorUiPage,
  OperatorUiPages,
} from "@avalanche-run/operator-ui";
import { createElement, useEffect, useMemo, useRef } from "react";

import { ActivityPage } from "./ActivityPage";
import {
  flowAddress,
  goTo,
  pageAt,
  projectOf,
  runAddress,
  screenAddress,
  useAddress,
  type Page,
} from "./address";
import { ProjectPage } from "./ProjectPage";
import { WorkspacesPage } from "./WorkspacesPage";

/** The pages this UI draws beside the flows; a closed screen returns to them. */
const DRAWN: readonly Page["kind"][] = ["project", "activity", "workspaces"];

/** The address of a flow's page, or of one of its runs. */
function addressOf(flow: FlowInfoMsg, runId: string | undefined): string {
  if (flow.flowName === undefined)
    throw new Error(`The operator sent no flow name for ${flow.workflowId}`);
  const project = projectOf(flow);
  return runId === undefined ? flowAddress(project, flow.flowName) : runAddress(project, runId);
}

function notFound(subject: string, description: string): OperatorUiPage {
  return { notice: { title: `${subject} not found`, description } };
}

function runPage(
  runId: string,
  workflowId: string | undefined,
  catalog: CatalogSnapshotMsg,
): OperatorUiPage {
  if (workflowId === undefined) return notFound("Run", `This operator has no run ${runId}.`);
  // The run's own flow decides, not the address's project: a project can be renamed.
  return catalog.workflows.some((flow) => flow.workflowId === workflowId)
    ? { selection: { kind: "run", workflowId, runId } }
    : notFound(
        "Flow",
        `Run ${runId} is of ${workflowId}, which this operator does not serve now.`,
      );
}

/** The projects list does not exist yet: the first flow stands in. */
function homePage(catalog: CatalogSnapshotMsg): OperatorUiPage {
  const flow = catalog.workflows.at(0);
  if (flow) return { selection: { kind: "workflow", workflowId: flow.workflowId } };
  return {
    notice: {
      title: "No flows yet",
      description: "Flows appear here as the operator finds them in your projects.",
    },
  };
}

function projectPage(
  page: Extract<Page, { kind: "project" | "flow" }>,
  catalog: CatalogSnapshotMsg,
): OperatorUiPage {
  const flows = catalog.workflows.filter((flow) => flow.project === page.project);
  if (flows.length === 0)
    return notFound("Project", `This operator serves no project named ${page.project}.`);
  if (page.kind === "project")
    return { render: (props) => createElement(ProjectPage, { ...props, ...page, flows }) };
  const flow = flows.find((item) => item.flowName === page.flowName);
  return flow
    ? { selection: { kind: "workflow", workflowId: flow.workflowId } }
    : notFound("Flow", `Project ${page.project} has no flow named ${page.flowName}.`);
}

/** Keeps the page in the address, so reload, back, forward and a shared link work. */
export function useAddressPages(): OperatorUiPages {
  const address = useAddress();
  // A run just started can open before the operator's update that lists it.
  const openedRuns = useRef(new Map<string, string>());
  // Closing a screen returns to the page it was opened from.
  const lastPage = useRef("/");
  useEffect(() => {
    if (DRAWN.includes(pageAt(address).kind)) lastPage.current = address;
  }, [address]);
  return useMemo(() => {
    const page = pageAt(address);
    return {
      pageFor: ({ catalog, runs }) => {
        if (page.kind === "screen") return { screen: page.screen };
        if (page.kind === "unknown")
          return notFound("Page", "This address names no page. Pick a flow in the sidebar.");
        if (page.kind === "home") return homePage(catalog);
        if (page.kind === "activity")
          return { render: (props) => createElement(ActivityPage, { ...props, ...page }) };
        if (page.kind === "workspaces")
          return { render: (props) => createElement(WorkspacesPage, { ...props, ...page }) };
        if (page.kind !== "run") return projectPage(page, catalog);
        const workflowId = runs[page.runId]?.workflowId ?? openedRuns.current.get(page.runId);
        return runPage(page.runId, workflowId, catalog);
      },
      onOpen: (flow, runId, { replace }) => {
        if (runId !== undefined) openedRuns.current.set(runId, flow.workflowId);
        goTo(addressOf(flow, runId), { replace });
      },
      onShown: (flow, runId) => {
        lastPage.current = addressOf(flow, runId);
        goTo(lastPage.current, { replace: true });
      },
      onScreenChange: (screen) =>
        goTo(screen ? screenAddress(screen) : lastPage.current, { replace: false }),
    };
  }, [address]);
}
