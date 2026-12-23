import type { OperatorUiFrameProps } from "@avalanche-run/operator-ui";
import { ChevronRight } from "lucide-react";
import { useEffect } from "react";

import {
  goTo,
  pageAt,
  projectAddress,
  projectOf,
  PROJECTS_ADDRESS,
  useAddress,
  workspacesAddress,
} from "./address";

interface Crumb {
  key: string;
  label: string;
  title?: string;
  /** Absent for the page's own name when it has nowhere to go. */
  onOpen?: () => void;
}

function crumbsFor(
  { catalog, flow, run, screen, onSelect }: OperatorUiFrameProps,
  address: string,
): Crumb[] {
  if (screen)
    return [
      { key: "screen", label: screen.kind === "integrations" ? "Integrations" : "Data flows" },
    ];
  const projects = {
    key: "projects",
    label: "All projects",
    onOpen: () => goTo(PROJECTS_ADDRESS, { replace: false }),
  };
  const projectCrumb = (project: string): Crumb => ({
    key: "project",
    label: project,
    onOpen: () => goTo(projectAddress(project), { replace: false }),
  });
  if (!flow) {
    const page = pageAt(address);
    if (page.kind === "activity") return [{ key: "activity", label: "Activity" }];
    if (page.kind === "workspaces") {
      const all = {
        key: "workspaces",
        label: "All workspaces",
        onOpen: () => goTo(workspacesAddress(), { replace: false }),
      };
      return page.slug === undefined ? [all] : [all, { key: "workspace", label: page.slug }];
    }
    return page.kind === "project" &&
      catalog.workflows.some((item) => item.project === page.project)
      ? [projects, projectCrumb(page.project)]
      : [projects];
  }
  const crumbs: Crumb[] = [
    projects,
    projectCrumb(projectOf(flow)),
    {
      key: "flow",
      label: flow.displayName,
      onOpen: () => onSelect({ kind: "workflow", workflowId: flow.workflowId }),
    },
  ];
  if (run)
    crumbs.push({
      key: "run",
      // A keyed run reads by its key label first.
      label: `${run.label ? `${run.label} · ` : ""}${run.runId}${run.expired ? " · expired" : ""}`,
      title: run.runId,
    });
  return crumbs;
}

/** All projects / project / flow / run, as in the cloud console. */
export function LocalBreadcrumb(props: OperatorUiFrameProps) {
  const crumbs = crumbsFor(props, useAddress());
  const named = crumbs.length > 1 ? crumbs.slice(1) : crumbs;
  const title = [...named.map((crumb) => crumb.label).reverse(), "Avalanche"].join(" · ");
  // Tabs and history entries then say which page they are.
  useEffect(() => {
    document.title = title;
  }, [title]);
  return (
    <nav className="breadcrumb shell-breadcrumb" aria-label="Location">
      <ol>
        {crumbs.map(({ key, label, title, onOpen }, index) => {
          const current = index === crumbs.length - 1 && key !== "projects";
          return (
            <li key={key}>
              {index > 0 && <ChevronRight aria-hidden="true" />}
              {onOpen ? (
                <button
                  type="button"
                  data-crumb={key}
                  aria-current={current ? "page" : undefined}
                  onClick={onOpen}
                >
                  {label}
                </button>
              ) : (
                <span data-crumb={key} title={title} aria-current="page">
                  {label}
                </span>
              )}
            </li>
          );
        })}
      </ol>
    </nav>
  );
}
