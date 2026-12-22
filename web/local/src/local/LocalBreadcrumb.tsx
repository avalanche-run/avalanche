import type { OperatorUiFrameProps } from "@avalanche-run/operator-ui";
import { ChevronRight } from "lucide-react";
import type { ReactNode } from "react";

import { goTo, projectAddress, projectOf } from "./address";

interface Crumb {
  key: string;
  label: ReactNode;
  title?: string;
  /** Absent for the page's own name when it has nowhere to go. */
  onOpen?: () => void;
}

function crumbsFor({ flow, run, screen, onSelect }: OperatorUiFrameProps): Crumb[] {
  if (screen)
    return [
      { key: "screen", label: screen.kind === "integrations" ? "Integrations" : "Data flows" },
    ];
  const projects = {
    key: "projects",
    label: "All projects",
    onOpen: () => goTo("/", { replace: false }),
  };
  if (!flow) return [projects];
  const project = projectOf(flow);
  const crumbs: Crumb[] = [
    projects,
    {
      key: "project",
      label: project,
      onOpen: () => goTo(projectAddress(project), { replace: false }),
    },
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
  const crumbs = crumbsFor(props);
  return (
    <nav className="breadcrumb shell-breadcrumb" aria-label="Location">
      <ol>
        {crumbs.map(({ key, label, title, onOpen }, index) => {
          const current = index === crumbs.length - 1 && (props.flow || props.screen);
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
