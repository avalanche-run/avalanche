import { capText } from "./capText";
import { memo, useEffect, useState } from "react";
import { ArrowUpRight, Clock, Cloud, Folder, PanelLeft, Plug, Table2, X } from "lucide-react";

import { integrationAccountState } from "./integrationAccounts";
import { useIntegrationsView } from "./integrationsView";

import type { CatalogSnapshotMsg, FlowInfoMsg } from "./model";
import type { OperatorUiSelection } from "./ui/types";

interface ExplorerProps {
  catalog?: CatalogSnapshotMsg;
  selection?: OperatorUiSelection;
  onSelect: (selection: OperatorUiSelection) => void;
  onTogglePin?: () => void;
  onHoverStart?: () => void;
  onHoverEnd?: () => void;
  open?: boolean;
  pinned?: boolean;
  expanded?: boolean;
  /** The integrations screen is showing. */
  integrationsSelected?: boolean;
  /** Adds the Integrations entry when the workflows declare any. */
  onOpenIntegrations?: () => void;
  /** The data flows screen is showing. */
  dataflowsSelected?: boolean;
  /** Adds the Data flows entry (hosts that list data flows). */
  onOpenDataflows?: () => void;
  /** A link at the foot of the sidebar to where these workflows can be hosted. */
  hostingLink?: { label: string; href: string };
}

/** The sidebar's entry to the integrations screen, with what still needs an account. */
function IntegrationsEntry({
  compact,
  selected,
  onOpen,
}: {
  compact: boolean;
  selected: boolean;
  onOpen: () => void;
}) {
  const view = useIntegrationsView();
  if (view.statuses.length === 0) return null;
  const missing = view.statuses.filter(
    (status) => status.requires_account && integrationAccountState(status) === "missing",
  ).length;
  const summary = `${view.statuses.length} declared${missing ? `, ${missing} not connected` : ""}`;
  return (
    <section className="shrink-0 border-t border-line p-2" aria-label="Integrations">
      <button
        type="button"
        className={`tree-select flex h-12 w-full min-w-0 cursor-pointer items-center gap-2 rounded-none border-0 p-0 text-left text-sm transition-colors hover:bg-canvas focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-sidebar-primary ${
          selected
            ? "active font-medium text-sidebar-primary"
            : "bg-transparent text-muted hover:text-ink"
        }`}
        aria-label={compact ? `Integrations, ${summary}` : undefined}
        aria-current={selected ? "page" : undefined}
        title={`Integrations\n${summary}`}
        data-missing-accounts={missing}
        onClick={onOpen}
      >
        <span
          aria-hidden="true"
          className="relative grid size-8 shrink-0 place-items-center rounded border border-icon-line"
        >
          {capText(
            <>
              <Plug className="size-4" />
              {compact && missing > 0 && (
                <span className="absolute -top-1 -right-1 size-2 rounded-full bg-amber" />
              )}
            </>,
          )}
        </span>
        {!compact && (
          <span className="min-w-0 flex-1">
            <span className="block truncate leading-5">Integrations</span>
            <small
              className={`block truncate text-[10px] leading-3 font-normal ${missing ? "text-amber" : "text-secondary"}`}
            >
              {summary}
            </small>
          </span>
        )}
      </button>
    </section>
  );
}

interface WorkflowRowProps {
  workflow: FlowInfoMsg;
  selected: boolean;
  compact: boolean;
  onSelect: (selection: OperatorUiSelection) => void;
}

function scheduleLabel(workflow: FlowInfoMsg): string {
  return `Scheduled: ${workflow.cron}${workflow.scheduleEnabled ? "" : " (disabled)"}`;
}

function ScheduleBadge({ workflow }: { workflow: FlowInfoMsg }) {
  const label = scheduleLabel(workflow);
  return (
    <span
      role="img"
      aria-label={label}
      title={label}
      className={`schedule-badge grid size-4 shrink-0 place-items-center rounded-full ${
        workflow.scheduleEnabled ? "text-acid" : "text-amber"
      }`}
      data-schedule-enabled={workflow.scheduleEnabled}
    >
      <Clock aria-hidden="true" className="size-3" strokeWidth={2} />
    </span>
  );
}

const WorkflowRow = memo(function WorkflowRow({
  workflow,
  selected,
  compact,
  onSelect,
}: WorkflowRowProps) {
  return (
    <button
      type="button"
      className={`tree-select flex h-12 w-full min-w-0 cursor-pointer items-center gap-2 rounded-none border-0 p-0 text-left text-sm transition-colors hover:bg-canvas focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-sidebar-primary ${
        selected
          ? "active font-medium text-sidebar-primary"
          : "bg-transparent text-muted hover:text-ink"
      }`}
      aria-label={
        compact
          ? workflow.cron
            ? `${workflow.displayName}, ${scheduleLabel(workflow)}`
            : workflow.displayName
          : undefined
      }
      aria-current={selected ? "true" : undefined}
      title={`${workflow.displayName}\n${workflow.relativeFile}${
        workflow.cron ? `\n${scheduleLabel(workflow)}` : ""
      }`}
      onClick={() => onSelect({ kind: "workflow", workflowId: workflow.workflowId })}
    >
      <span
        aria-hidden="true"
        className="relative grid size-8 shrink-0 place-items-center rounded border border-icon-line text-sm font-medium"
      >
        {capText(
          <>
            {workflow.displayName.slice(0, 1).toUpperCase() +
              workflow.displayName.slice(1, 2).toLowerCase()}
            {compact && workflow.cron && (
              <Clock
                className={`absolute -right-1 -bottom-1 size-3 rounded-full bg-panel ${
                  workflow.scheduleEnabled ? "text-acid" : "text-amber"
                }`}
                strokeWidth={2.5}
              />
            )}
          </>,
        )}
      </span>
      {!compact && (
        <span className="min-w-0 flex-1">
          <span className="block truncate leading-5">{workflow.displayName}</span>
          <small className="block truncate text-[10px] leading-3 font-normal text-secondary">
            {workflow.relativeFile}
          </small>
        </span>
      )}
      {!compact && workflow.cron && <ScheduleBadge workflow={workflow} />}
    </button>
  );
});

function diagnosticKey(catalog: CatalogSnapshotMsg): string {
  return catalog.diagnostics
    .filter((diagnostic) => diagnostic.kind !== "skipped")
    .map(
      (diagnostic) => `${diagnostic.kind}\u0000${diagnostic.path}\u0000${diagnostic.message}`,
    )
    .join("\u0001");
}

function ExplorerView({
  catalog,
  selection,
  onSelect,
  onTogglePin,
  onHoverStart,
  onHoverEnd,
  open = false,
  pinned = true,
  expanded = true,
  integrationsSelected = false,
  onOpenIntegrations,
  dataflowsSelected = false,
  onOpenDataflows,
  hostingLink,
}: ExplorerProps) {
  const [dismissedDiagnosticKey, setDismissedDiagnosticKey] = useState<string>();
  const visibleDiagnostics =
    catalog?.diagnostics.filter((diagnostic) => diagnostic.kind !== "skipped") ?? [];
  const currentDiagnosticKey = catalog ? diagnosticKey(catalog) : "";
  const diagnosticsDismissed = dismissedDiagnosticKey === currentDiagnosticKey;
  const contentVisible = expanded || open;
  const scanTarget = catalog?.scanTargets.length === 1 ? catalog.scanTargets[0] : undefined;
  const scanTargetLabel = scanTarget
    ? scanTarget.targetPath
        .replace(/[\\/]+$/, "")
        .split(/[\\/]/)
        .pop() ||
      scanTarget.alias ||
      "Scan target"
    : undefined;

  useEffect(() => {
    if (!currentDiagnosticKey) {
      setDismissedDiagnosticKey(undefined);
    }
  }, [currentDiagnosticKey]);

  return (
    <aside
      id="operator-explorer"
      className={`explorer relative col-start-1 row-start-1 flex h-full w-[var(--workspace-explorer-visible-width)] min-w-0 flex-col overflow-hidden border-r border-line bg-panel transition-[width,box-shadow] duration-200 ease-out motion-reduce:transition-none ${
        !pinned ? "z-30" : "z-20"
      } ${expanded && !pinned ? "shadow-[18px_0_45px_var(--color-shadow-1)]" : ""} max-[700px]:fixed max-[700px]:top-[58px] max-[700px]:bottom-0 max-[700px]:h-auto max-[700px]:left-0 max-[700px]:z-[31] max-[700px]:w-[min(320px,100vw)] max-[700px]:shadow-[18px_0_45px_var(--color-shadow-1)] ${
        open ? "max-[700px]:flex" : "max-[700px]:hidden"
      }`}
      aria-label="Explorer"
      onMouseEnter={onHoverStart}
      onMouseLeave={onHoverEnd}
    >
      {catalog ? (
        <div
          className={`min-h-0 flex-1 overflow-auto ${contentVisible ? "min-w-[var(--workspace-explorer-width)]" : "w-full"}`}
        >
          {contentVisible && visibleDiagnostics.length > 0 && !diagnosticsDismissed && (
            <details
              className="diagnostics relative m-2 rounded border border-warning-line bg-warning-surface p-[9px] text-[10px] [&>summary]:cursor-pointer [&>summary]:pr-6 [&>summary]:text-amber [&>div]:mt-[9px] [&>div]:border-t [&>div]:border-warning-line [&>div]:pt-2 [&_strong]:block [&_span]:block [&_span]:overflow-hidden [&_span]:text-ellipsis [&_span]:font-mono [&_span]:text-[8px] [&_span]:text-warning-muted [&_p]:mt-1 [&_p]:mb-0 [&_p]:text-warning-ink"
              open
            >
              <summary>
                {visibleDiagnostics.length} reload issue
                {visibleDiagnostics.length === 1 ? "" : "s"}
              </summary>
              <button
                type="button"
                className="absolute top-1.5 right-1.5 grid size-5 cursor-pointer place-items-center rounded text-amber hover:bg-warning-hover focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-amber"
                aria-label="Dismiss reload issues"
                onClick={() => setDismissedDiagnosticKey(currentDiagnosticKey)}
              >
                <X aria-hidden="true" className="size-3" strokeWidth={2} />
              </button>
              {visibleDiagnostics.map((diagnostic) => (
                <div key={`${diagnostic.path}-${diagnostic.kind}`}>
                  <strong>{diagnostic.kind.replaceAll("_", " ")}</strong>
                  <span>{diagnostic.path}</span>
                  <p>{diagnostic.message}</p>
                </div>
              ))}
            </details>
          )}
          <section className="p-2" aria-label={scanTargetLabel ?? "Workflows"}>
            {contentVisible && scanTarget && (
              <div
                className="flex h-8 min-w-0 items-center gap-2 px-2 text-sm text-muted"
                title={scanTarget.targetPath}
              >
                {capText(
                  <>
                    <Folder aria-hidden="true" className="size-4 shrink-0" />
                    <span className="truncate">{scanTargetLabel}</span>
                  </>,
                )}
              </div>
            )}
            <ul
              className={`workflow-list flex min-w-0 flex-col gap-2 ${
                contentVisible && scanTarget ? "ml-4 pl-2" : ""
              }`}
            >
              {catalog.workflows.map((workflow) => (
                <li
                  key={workflow.workflowId}
                  className={`relative min-w-0 ${
                    contentVisible && scanTarget
                      ? "before:pointer-events-none before:absolute before:-left-2 before:top-[18px] before:w-2 before:-translate-y-1/2 before:border-t before:border-line after:pointer-events-none after:absolute after:-bottom-2 after:-left-2 after:top-0 after:border-l after:border-line first:after:-top-2 last:after:bottom-[calc(100%-18px)]"
                      : ""
                  }`}
                >
                  <WorkflowRow
                    workflow={workflow}
                    compact={!contentVisible}
                    selected={
                      !integrationsSelected && selection?.workflowId === workflow.workflowId
                    }
                    onSelect={onSelect}
                  />
                </li>
              ))}
            </ul>
            {contentVisible && catalog.workflows.length === 0 && (
              <p className="workflow-list-empty px-2 py-2.5 text-sm text-muted">
                No workflows scanned
              </p>
            )}
          </section>
        </div>
      ) : contentVisible ? (
        <div className="skeleton min-w-[var(--workspace-explorer-width)] flex-1 overflow-auto p-2 [&>div]:mb-2 [&>div]:h-12 [&>div]:animate-pulse [&>div]:bg-canvas motion-reduce:[&>div]:animate-none">
          <div />
          <div />
          <div />
        </div>
      ) : null}
      {catalog && onOpenIntegrations && (
        <IntegrationsEntry
          compact={!contentVisible}
          selected={integrationsSelected}
          onOpen={onOpenIntegrations}
        />
      )}
      {catalog && onOpenDataflows && (
        <section className="shrink-0 border-t border-line p-2" aria-label="Data flows">
          <button
            type="button"
            className={`tree-select flex h-12 w-full min-w-0 cursor-pointer items-center gap-2 rounded-none border-0 p-0 text-left text-sm transition-colors hover:bg-canvas focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-sidebar-primary ${
              dataflowsSelected
                ? "active font-medium text-sidebar-primary"
                : "bg-transparent text-muted hover:text-ink"
            }`}
            aria-label={contentVisible ? undefined : "Data flows"}
            aria-current={dataflowsSelected ? "page" : undefined}
            title="Data flows"
            onClick={onOpenDataflows}
          >
            <span
              aria-hidden="true"
              className="relative grid size-8 shrink-0 place-items-center rounded border border-icon-line"
            >
              {capText(<Table2 className="size-4" />)}
            </span>
            {contentVisible && <span className="block truncate leading-5">Data flows</span>}
          </button>
        </section>
      )}
      {catalog && hostingLink && contentVisible && (
        <a
          href={hostingLink.href}
          target="_blank"
          rel="noreferrer"
          data-testid="hosting-link"
          className="flex h-10 shrink-0 items-center gap-2 border-t border-line px-4 text-sm text-muted no-underline transition-colors hover:bg-canvas hover:text-ink focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-sidebar-primary"
        >
          {capText(
            <>
              <Cloud aria-hidden="true" className="size-4 shrink-0" />
              <span className="min-w-0 flex-1 truncate">{hostingLink.label}</span>
              <ArrowUpRight aria-hidden="true" className="size-3.5 shrink-0" />
            </>,
          )}
        </a>
      )}
      {onTogglePin && (
        <footer className="flex h-12 shrink-0 items-center justify-start bg-panel px-2 max-[700px]:hidden">
          <button
            type="button"
            className={`flex h-8 cursor-pointer items-center rounded border-0 bg-transparent text-muted transition-colors hover:bg-canvas hover:text-ink focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-acid ${
              pinned ? "w-8 justify-center p-0" : "w-full justify-start gap-2 px-2"
            }`}
            aria-label={pinned ? "Collapse Explorer" : "Pin Explorer open"}
            aria-controls="operator-explorer"
            aria-expanded={pinned}
            onClick={onTogglePin}
          >
            {capText(
              <>
                <PanelLeft aria-hidden="true" className="size-4 shrink-0" />
                {!pinned && (
                  <span
                    className={`whitespace-nowrap text-sm transition-opacity duration-150 ${
                      expanded ? "opacity-100 delay-200" : "opacity-0 delay-0"
                    }`}
                  >
                    Pin open
                  </span>
                )}
              </>,
            )}
          </button>
        </footer>
      )}
    </aside>
  );
}

export const Explorer = memo(ExplorerView);
