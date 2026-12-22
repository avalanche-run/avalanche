import { type ReactNode, useCallback, useEffect, useState } from "react";
import { RefreshCw, X } from "lucide-react";

import type { DataflowInfo, OperatorApi } from "./api";

const POLL_MS = 2000;
const DATA_FLOWS_GUIDE =
  "https://github.com/avalanche-run/avalanche/blob/main/docs/api/dataflows.md";

/** Every data flow with its triggers and refresh state, and a Refresh button each. */
export function DataflowsScreen({
  api,
  onOpenRun,
  onClose,
  workflowIds,
  triggerNote = (
    <>
      Schedule and on-commit triggers start disabled (<code>ava dataflow enable</code>).
    </>
  ),
  className = "",
}: {
  api: Pick<OperatorApi, "listDataflows" | "refreshDataflow">;
  /** How the host turns triggers on; the local operator's default names `ava dataflow enable`. */
  triggerNote?: ReactNode;
  onOpenRun: (runId: string, workflowId: string) => void;
  /** Without it the screen has no close button. */
  onClose?: () => void;
  /** Lists only these data flows, such as those of one project. */
  workflowIds?: ReadonlySet<string>;
  className?: string;
}) {
  const [listed, setFlows] = useState<DataflowInfo[]>();
  const flows = workflowIds
    ? listed?.filter((flow) => workflowIds.has(flow.workflowId))
    : listed;
  const [error, setError] = useState<string>();
  const [notice, setNotice] = useState<string>();
  const load = useCallback(
    async (signal?: AbortSignal) => {
      if (!api.listDataflows) return;
      try {
        setFlows(await api.listDataflows(signal));
        setError(undefined);
      } catch (cause) {
        if (!signal?.aborted) setError(cause instanceof Error ? cause.message : String(cause));
      }
    },
    [api],
  );
  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    // The list shows refreshes that triggers start on their own, so it follows them.
    const timer = window.setInterval(() => void load(controller.signal), POLL_MS);
    return () => {
      controller.abort();
      window.clearInterval(timer);
    };
  }, [load]);
  const refresh = async (name: string) => {
    if (!api.refreshDataflow) return;
    try {
      const answer = await api.refreshDataflow(name);
      setNotice(
        answer.queuedFollowUp
          ? `${name}: refresh ${answer.runId} is running; one follow-up refresh is queued after it`
          : `${name}: started refresh ${answer.runId}`,
      );
      await load();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    }
  };

  return (
    <section
      className={`dataflows-panel min-h-0 min-w-0 overflow-auto bg-canvas ${className}`}
      aria-label="Data flows"
    >
      <div className="mx-auto grid w-full max-w-[60rem] gap-4 px-6 py-6">
        <header className="flex items-start justify-between gap-4">
          <div className="min-w-0">
            <h1 className="m-0 text-lg font-semibold tracking-[-0.02em] text-ink">
              Data flows
            </h1>
            <p className="m-0 mt-1 text-xs text-secondary">
              Each refresh recomputes a data flow&apos;s tables in one run. One refresh runs at
              a time; a refresh asked for while one runs queues one follow-up. {triggerNote}
            </p>
          </div>
          {onClose && (
            <button
              type="button"
              className="icon-button grid size-[30px] shrink-0 cursor-pointer place-items-center rounded border border-line bg-panel p-0 text-secondary hover:border-secondary hover:text-ink focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-acid"
              aria-label="Close data flows"
              onClick={onClose}
            >
              <X aria-hidden="true" className="size-4" strokeWidth={1.8} />
            </button>
          )}
        </header>
        {error && (
          <p
            role="alert"
            className="m-0 rounded border border-error-line bg-error-surface px-3 py-2 text-xs text-error-ink"
          >
            Data flows could not be listed: {error}
          </p>
        )}
        {notice && (
          <p role="status" className="m-0 text-xs text-secondary">
            {notice}
          </p>
        )}
        {flows === undefined ? (
          <p role="status" className="m-0 text-xs text-muted">
            Loading data flows…
          </p>
        ) : flows.length === 0 ? (
          <p className="m-0 text-xs text-muted">
            No data flows yet. A data flow keeps tables up to date by recomputing them from other
            tables.{" "}
            <a
              className="text-secondary underline underline-offset-2 hover:text-ink"
              href={DATA_FLOWS_GUIDE}
              target="_blank"
              rel="noreferrer"
            >
              How to create one
            </a>
          </p>
        ) : (
          <table className="w-full border-collapse text-left text-xs">
            <thead className="text-muted">
              <tr>
                <th className="py-2 font-medium">Name</th>
                <th className="py-2 font-medium">Triggers</th>
                <th className="py-2 font-medium">Tables</th>
                <th className="py-2 font-medium">State</th>
                <th className="py-2 font-medium">Last refresh</th>
                <th className="py-2" />
              </tr>
            </thead>
            <tbody>
              {flows.map((flow) => {
                const last = flow.refreshes[0];
                return (
                  <tr key={flow.name} className="border-t border-line align-top">
                    <td className="py-2 font-medium text-ink">{flow.name}</td>
                    <td className="py-2 text-secondary">
                      {[flow.schedule && `cron ${flow.schedule}`, flow.onCommit && "on commit"]
                        .filter(Boolean)
                        .join(", ") || "manual only"}
                      <br />
                      {flow.enabled ? "enabled" : "disabled"}
                    </td>
                    <td className="py-2 text-secondary">
                      {flow.tables.map((table) => (
                        <div key={table.name}>
                          {table.name} v{table.latestVersion}
                        </div>
                      ))}
                    </td>
                    <td className="py-2 text-secondary">
                      {flow.runningRunId ? `running ${flow.runningRunId}` : "idle"}
                      {flow.followUp && (
                        <>
                          <br />
                          follow-up queued
                        </>
                      )}
                    </td>
                    <td className="py-2 text-secondary">
                      {last ? (
                        <button
                          type="button"
                          className="cursor-pointer border-0 bg-transparent p-0 text-left text-inherit underline underline-offset-2 hover:no-underline"
                          onClick={() => onOpenRun(last.runId, flow.workflowId)}
                        >
                          {last.runId} {last.status} ({last.trigger.replace("_", "-")})
                        </button>
                      ) : (
                        "none yet"
                      )}
                    </td>
                    <td className="py-2 text-right">
                      <button
                        type="button"
                        className="inline-flex cursor-pointer items-center gap-1.5 rounded border border-line bg-panel px-2.5 py-1 text-xs text-ink hover:border-secondary focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-acid"
                        aria-label={`Refresh ${flow.name}`}
                        onClick={() => void refresh(flow.name)}
                      >
                        <RefreshCw aria-hidden="true" className="size-3.5" />
                        Refresh
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </div>
    </section>
  );
}
