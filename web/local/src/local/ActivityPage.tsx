import type { OperatorUiHostPageProps } from "@avalanche-run/operator-ui";
import { useMemo } from "react";

import { activityAddress, goTo } from "./address";
import { runsOf, RunsTable } from "./RunsTable";

interface ActivityPageProps extends OperatorUiHostPageProps {
  status?: string;
}

/** The runs of every project. The address holds the filter. */
export function ActivityPage({ catalog, runs, status, onSelect }: ActivityPageProps) {
  const all = useMemo(() => runsOf(catalog.workflows, runs), [catalog, runs]);
  return (
    <div className="project-page" data-page="activity">
      <h1 className="shell-page-title">Activity</h1>
      <RunsTable
        showProject
        flows={catalog.workflows}
        runs={all}
        onSelect={onSelect}
        status={status}
        onStatus={(next) => goTo(activityAddress(next), { replace: false })}
      />
    </div>
  );
}
