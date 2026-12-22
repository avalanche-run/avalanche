import type {
  CatalogSnapshotMsg,
  FlowInfoMsg,
  OperatorUiPage,
  OperatorUiPages,
} from "@avalanche-run/operator-ui";
import { useMemo, useRef } from "react";

import {
  flowAddress,
  goTo,
  pageAt,
  runAddress,
  screenAddress,
  useAddress,
  type Page,
} from "./address";

/** The address of a flow's page, or of one of its runs. */
function addressOf(flow: FlowInfoMsg, runId: string | undefined): string {
  if (flow.project === undefined || flow.flowName === undefined)
    throw new Error(`The operator sent no project for ${flow.workflowId}`);
  return runId === undefined
    ? flowAddress(flow.project, flow.flowName)
    : runAddress(flow.project, runId);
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
        "Workflow",
        `Run ${runId} is of ${workflowId}, which this operator does not serve now.`,
      );
}

function flowPage(
  page: Extract<Page, { kind: "home" | "project" | "flow" }>,
  catalog: CatalogSnapshotMsg,
): OperatorUiPage {
  const flows =
    page.kind === "home"
      ? catalog.workflows
      : catalog.workflows.filter((flow) => flow.project === page.project);
  if (page.kind !== "home" && flows.length === 0)
    return notFound("Project", `This operator serves no project named ${page.project}.`);
  // The projects list and the project page do not exist yet: their first flow stands in.
  const flow =
    page.kind === "flow" ? flows.find((item) => item.flowName === page.flowName) : flows.at(0);
  if (flow) return { selection: { kind: "workflow", workflowId: flow.workflowId } };
  return page.kind === "flow"
    ? notFound("Workflow", `Project ${page.project} has no workflow named ${page.flowName}.`)
    : {};
}

/** Keeps the page in the address, so reload, back, forward and a shared link work. */
export function useAddressPages(): OperatorUiPages {
  const address = useAddress();
  // A run just started can open before the operator's update that lists it.
  const openedRuns = useRef(new Map<string, string>());
  // Closing a screen returns to the page it was opened from.
  const lastPage = useRef("/");
  return useMemo(() => {
    const page = pageAt(address);
    return {
      pageFor: ({ catalog, runs }) => {
        if (page.kind === "screen") return { screen: page.screen };
        if (page.kind === "unknown")
          return notFound(
            "Page",
            "This address names no page. Pick a workflow in the sidebar.",
          );
        if (page.kind !== "run") return flowPage(page, catalog);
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
