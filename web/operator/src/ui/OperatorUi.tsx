import { type CSSProperties, useCallback, useEffect, useMemo, useState } from "react";
import { LoaderCircle, PanelLeft } from "lucide-react";

import { DataflowsScreen } from "../Dataflows";
import { Explorer } from "../Explorer";
import { IntegrationsScreen } from "../Integrations";
import { IntegrationsProvider } from "../integrationsView";
import { useExplorerPinned } from "../useExplorerPinned";
import { WorkflowWorkspaceSurface } from "../WorkflowWorkspace";
import { WorkspaceDivider } from "../WorkspaceDivider";
import { useOperatorProjection } from "../state";
import type { OperatorUiProps, OperatorUiScreen, OperatorUiSelection } from "./types";

const EXPLORER_MIN_WIDTH = 220;
const EXPLORER_MAX_WIDTH = 420;
const EXPLORER_DEFAULT_WIDTH = 280;
const EXPLORER_RAIL_WIDTH = 48;

/** The same object while the selection stays the same, however often the runs change. */
function useStableSelection(
  selection: OperatorUiSelection | undefined,
): OperatorUiSelection | undefined {
  const workflowId = selection?.workflowId;
  const runId = selection?.kind === "run" ? selection.runId : undefined;
  return useMemo(() => {
    if (workflowId === undefined) return undefined;
    return runId === undefined
      ? { kind: "workflow", workflowId }
      : { kind: "run", workflowId, runId };
  }, [runId, workflowId]);
}

export function OperatorUi({ host, navigation, pages, frame: Frame }: OperatorUiProps) {
  const { api, presentation } = host;
  const { state, startRun, cancelRun, selectRun, setScheduleEnabled } =
    useOperatorProjection(api);
  const [localSelection, setLocalSelection] = useState<OperatorUiSelection>();
  const page = useMemo(
    () =>
      pages && state.catalog
        ? pages.pageFor({ catalog: state.catalog, runs: state.runs })
        : undefined,
    [pages, state.catalog, state.runs],
  );
  const pageSelection = useStableSelection(page?.selection);
  const selection = pages ? pageSelection : navigation ? navigation.selection : localSelection;
  const workflow = state.catalog?.workflows.find(
    (item) => item.workflowId === selection?.workflowId,
  );
  const setSelection = useCallback(
    (next: OperatorUiSelection | undefined, options = { replace: false }) => {
      if (pages) {
        const flow = state.catalog?.workflows.find(
          (item) => item.workflowId === next?.workflowId,
        );
        if (flow) pages.onOpen(flow, next?.kind === "run" ? next.runId : undefined, options);
        return;
      }
      if (navigation) {
        navigation.onSelectionChange(next);
        return;
      }
      setLocalSelection(next);
    },
    [navigation, pages, state.catalog],
  );
  const [explorerOpen, setExplorerOpen] = useState(false);
  // The integrations and data flows screens take the workspace's place; the workflow
  // and run selection stay as they were for the way back.
  const [localScreen, setLocalScreen] = useState<OperatorUiScreen>();
  const screen = pages ? page?.screen : localScreen;
  const integrations = screen?.kind === "integrations" ? screen : undefined;
  const dataflows = screen?.kind === "dataflows";
  const notice = page?.notice;
  const renderPage = page?.render;
  // Something else takes the workspace's place.
  const replaced = Boolean(screen || notice || renderPage);
  const showScreen = useCallback(
    (next: OperatorUiScreen | undefined) => {
      if (pages) pages.onScreenChange(next);
      else setLocalScreen(next);
    },
    [pages],
  );
  const openIntegrations = useCallback(
    (focusName?: string) => {
      showScreen({ kind: "integrations", focusName });
      setExplorerOpen(false);
    },
    [showScreen],
  );
  const openDataflows = useCallback(() => {
    showScreen({ kind: "dataflows" });
    setExplorerOpen(false);
  }, [showScreen]);
  const closeScreen = useCallback(() => showScreen(undefined), [showScreen]);
  const [explorerPinned, setExplorerPinned] = useExplorerPinned();
  const [explorerHovered, setExplorerHovered] = useState(false);
  const [explorerWidth, setExplorerWidth] = useState(EXPLORER_DEFAULT_WIDTH);
  const shownRunId = selection?.kind === "run" ? selection.runId : undefined;
  useEffect(() => {
    if (workflow) pages?.onShown(workflow, shownRunId);
  }, [pages, shownRunId, workflow]);
  useEffect(() => {
    if (!state.catalog || pages) return;
    if (
      selection &&
      state.catalog.workflows.some((item) => item.workflowId === selection.workflowId)
    )
      return;
    const first = state.catalog.workflows[0];
    if (first) setSelection({ kind: "workflow", workflowId: first.workflowId });
    else if (selection) setSelection(undefined);
  }, [pages, selection, setSelection, state.catalog]);

  const toggleExplorerPin = useCallback(() => {
    setExplorerPinned((pinned) => !pinned);
    setExplorerHovered(false);
  }, [setExplorerPinned]);
  const previewExplorer = useCallback(() => {
    if (!explorerPinned) setExplorerHovered(true);
  }, [explorerPinned]);
  const closeExplorerPreview = useCallback(() => {
    if (!explorerPinned) setExplorerHovered(false);
  }, [explorerPinned]);
  // Where a hook's workflow link was followed from (a machine's run or page), for the way back.
  const [hookReturn, setHookReturn] = useState<{
    workflowId: string;
    from: OperatorUiSelection;
  }>();
  const select = useCallback(
    (next: OperatorUiSelection) => {
      if (next.workflowId !== selection?.workflowId) void selectRun(undefined);
      setSelection(next);
      setHookReturn(undefined);
      setLocalScreen(undefined);
      setExplorerOpen(false);
    },
    [selectRun, selection?.workflowId, setSelection],
  );
  const selectWorkflowRun = useCallback(
    (runId: string | undefined) => {
      if (!workflow) return;
      setLocalScreen(undefined);
      setSelection(
        runId
          ? { kind: "run", workflowId: workflow.workflowId, runId }
          : { kind: "workflow", workflowId: workflow.workflowId },
      );
    },
    [setSelection, workflow],
  );
  // From the workflow's page to a new run is a step to come back from; from one followed
  // run to the next is not.
  const followWorkflowRun = useCallback(
    (runId: string) => {
      if (!workflow) return;
      setSelection(
        { kind: "run", workflowId: workflow.workflowId, runId },
        { replace: selection?.kind === "run" },
      );
    },
    [selection?.kind, setSelection, workflow],
  );
  // A run tree row or a call node's child run: that run's page, in its own flow or machine.
  const openRun = useCallback(
    (runId: string, workflowId: string) => select({ kind: "run", workflowId, runId }),
    [select],
  );
  // A hook's workflow, linked from a state machine's state: its page, as the sidebar opens it.
  const openWorkflow = useCallback(
    (workflowId: string) => {
      const from = selection;
      select({ kind: "workflow", workflowId });
      if (from) setHookReturn({ workflowId, from });
    },
    [select, selection],
  );
  const returnFrom =
    hookReturn && selection?.workflowId === hookReturn.workflowId ? hookReturn.from : undefined;
  const returnWorkflow = state.catalog?.workflows.find(
    (item) => item.workflowId === returnFrom?.workflowId,
  );
  const returnTo =
    returnFrom && returnWorkflow
      ? {
          label:
            returnFrom.kind === "run"
              ? `${returnWorkflow.displayName} · ${state.runs[returnFrom.runId]?.label || returnFrom.runId}`
              : returnWorkflow.displayName,
          onReturn: () => select(returnFrom),
        }
      : undefined;
  const explorerExpanded = explorerPinned || explorerHovered;
  const workspaceStyle = {
    "--workspace-explorer-width": `${explorerWidth}px`,
    "--workspace-explorer-visible-width": explorerExpanded
      ? `${explorerWidth}px`
      : `${EXPLORER_RAIL_WIDTH}px`,
    "--workspace-explorer-column-width": explorerPinned
      ? `${explorerWidth}px`
      : `${EXPLORER_RAIL_WIDTH}px`,
    "--workspace-explorer-divider-width": "0px",
  } as CSSProperties;
  if (!state.catalog) {
    return (
      <div className="avalanche-operator-ui">
        <main
          className="operator-connection-screen grid min-h-screen w-full place-items-center bg-canvas p-6 text-center"
          role="status"
          aria-live="polite"
        >
          <div className="grid justify-items-center gap-4">
            <LoaderCircle
              aria-hidden="true"
              className="size-7 animate-spin text-acid motion-reduce:animate-none"
            />
            <div>
              <h1 className="text-lg font-semibold tracking-[-0.02em] text-ink">
                Reconnecting...
              </h1>
              <p className="mt-2 text-sm text-muted">{presentation.unavailableDescription}</p>
            </div>
          </div>
        </main>
      </div>
    );
  }

  const paneClass = Frame ? "" : "col-start-3 max-[700px]:col-start-1";
  const connectionError = state.error && (
    <div
      className="connection-error border-b border-error-line bg-error-surface px-[18px] py-2 text-xs text-error-ink"
      title={state.error}
    >
      {(state.connection === "reconnecting" && presentation.disconnectedDescription) ||
        state.error}
    </div>
  );
  const content = (
    <>
      {integrations && (
        <IntegrationsScreen
          focusName={integrations.focusName}
          description={
            presentation.integrationsCatalogComingSoon
              ? "The outside services the flows declare. Stored credentials are never shown."
              : `The outside services the flows declare${presentation.integrationsAccount === undefined ? "" : ", then the catalog you can connect"}. Built-ins can have named shared or per-user connections, assigned to this operator. Stored credentials are never shown.`
          }
          onClose={closeScreen}
          className={paneClass}
          catalogComingSoon={presentation.integrationsCatalogComingSoon}
        />
      )}
      {dataflows && (
        <DataflowsScreen
          api={api}
          onOpenRun={openRun}
          onClose={closeScreen}
          className={paneClass}
        />
      )}
      {renderPage?.({
        catalog: state.catalog,
        runs: state.runs,
        integrationAccountsEventUlid: state.integrationAccountsEventUlid,
        onSelect: select,
        setScheduleEnabled,
      })}
      {notice && (
        <section
          role="status"
          className={`page-notice grid min-h-0 min-w-0 place-content-center gap-2 bg-canvas p-6 text-center ${paneClass}`}
        >
          <h1 className="m-0 text-lg font-semibold tracking-[-0.02em] text-ink">
            {notice.title}
          </h1>
          <p className="m-0 max-w-[32rem] text-sm text-muted [overflow-wrap:anywhere]">
            {notice.description}
          </p>
        </section>
      )}
      {!replaced && (workflow || state.catalog.workflows.length === 0) && (
        <WorkflowWorkspaceSurface
          api={api}
          state={state}
          workflowId={selection?.workflowId}
          workflow={workflow}
          selectedRunId={selection?.kind === "run" ? selection.runId : undefined}
          onSelectRun={selectWorkflowRun}
          onFollowRun={followWorkflowRun}
          flowNamedByHost={Frame !== undefined}
          onOpenRun={openRun}
          onOpenWorkflow={openWorkflow}
          returnTo={returnTo}
          selectRun={selectRun}
          startRun={startRun}
          cancelRun={cancelRun}
          setScheduleEnabled={setScheduleEnabled}
          workflowReloadDescription={presentation.workflowReloadDescription}
          definitionLabel={presentation.definitionLabel}
          className={paneClass}
        />
      )}
    </>
  );
  if (Frame) {
    const shown = screen || notice ? undefined : workflow;
    const run = shownRunId === undefined ? undefined : state.runs[shownRunId];
    return (
      <IntegrationsProvider
        api={api}
        catalog={state.catalog}
        accountsEventUlid={state.integrationAccountsEventUlid}
        catalogAccount={presentation.integrationsAccount}
        offersShown={integrations !== undefined}
        flowProject={workflow?.project}
        openIntegrations={openIntegrations}
      >
        <div className="avalanche-operator-ui">
          <Frame
            catalog={state.catalog}
            connection={state.connection}
            flow={shown}
            run={
              shown && shownRunId !== undefined
                ? {
                    runId: shownRunId,
                    label: run?.label || undefined,
                    expired: run?.expired ?? false,
                  }
                : undefined
            }
            screen={screen}
            hostingLink={presentation.hostingLink}
            dataflows={api.listDataflows !== undefined}
            onSelect={select}
          >
            {connectionError}
            <main className="workspace relative grid min-h-0 w-full flex-1 grid-cols-[minmax(0,1fr)] overflow-hidden">
              {content}
            </main>
          </Frame>
        </div>
      </IntegrationsProvider>
    );
  }

  return (
    <IntegrationsProvider
      api={api}
      catalog={state.catalog}
      accountsEventUlid={state.integrationAccountsEventUlid}
      openIntegrations={openIntegrations}
    >
      <div className="avalanche-operator-ui">
        <div
          className={`app-shell flex h-full flex-col ${explorerOpen ? "explorer-open" : ""} ${
            explorerPinned ? "explorer-pinned" : "explorer-unpinned"
          } ${explorerExpanded ? "explorer-expanded" : "explorer-collapsed"}`}
        >
          <header className="topbar relative z-10 grid min-h-[58px] grid-cols-[minmax(max-content,1fr)_minmax(0,max-content)_minmax(max-content,1fr)] items-center gap-x-4 border-b border-line bg-panel px-5 shadow-[0_1px_2px_var(--color-shadow-8)] max-[700px]:grid-cols-[auto_minmax(0,1fr)_auto] max-[700px]:gap-2 max-[700px]:px-2.5">
            <div className="brand flex items-center gap-[11px]">
              <img
                className="brand-mark size-[30px] object-contain"
                src={presentation.brandImageUrl}
                alt=""
              />
              <div className="flex items-baseline gap-[7px]">
                <strong className="text-[15px] tracking-[-0.02em]">Avalanche</strong>
                <span className="font-mono text-[11px] text-muted uppercase">Operator</span>
              </div>
            </div>
            <div
              className="breadcrumb min-w-0 truncate py-1 text-left text-xs text-muted [direction:rtl] max-[700px]:hidden [&_i]:mx-[9px] [&_i]:opacity-40 [&_strong]:font-semibold [&_strong]:text-breadcrumb"
              title={workflow?.rootAlias || presentation.rootLabel}
            >
              <bdi dir="ltr">
                <span>{workflow?.rootAlias || presentation.rootLabel}</span>
                {workflow && !integrations && !dataflows && (
                  <>
                    <i>/</i>
                    <button
                      type="button"
                      aria-label={`View current state for ${workflow.displayName}`}
                      aria-current={
                        !integrations && selection?.kind === "workflow" ? "page" : undefined
                      }
                      className="cursor-pointer border-0 bg-transparent p-0 text-inherit hover:underline focus-visible:rounded focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-acid"
                      onClick={() => selectWorkflowRun(undefined)}
                    >
                      <strong>{workflow.displayName}</strong>
                    </button>
                  </>
                )}
                {integrations && (
                  <>
                    <i>/</i>
                    <strong>Integrations</strong>
                  </>
                )}
                {dataflows && (
                  <>
                    <i>/</i>
                    <strong>Data flows</strong>
                  </>
                )}
                {!integrations && !dataflows && selection?.kind === "run" && (
                  <>
                    <i>/</i>
                    {/* A keyed run (machine or flow) reads by its key label first. */}
                    {state.runs[selection.runId]?.label && (
                      <span>{state.runs[selection.runId].label} · </span>
                    )}
                    <strong>{selection.runId}</strong>
                    {state.runs[selection.runId]?.expired && <span> · expired</span>}
                  </>
                )}
              </bdi>
            </div>
            <div
              className={`connection flex items-center justify-self-end gap-2 font-mono text-[11px] whitespace-nowrap capitalize [&>span]:size-[7px] [&>span]:rounded-full ${state.connection === "live" ? "[&>span]:bg-mint" : "[&>span]:bg-amber"} connection-${state.connection}`}
            >
              <span />
              {state.connection === "live" ? "Live" : state.connection}
            </div>
            <button
              type="button"
              className="explorer-toggle hidden size-8 cursor-pointer items-center justify-center rounded border-0 bg-transparent text-muted hover:bg-canvas hover:text-ink focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-acid max-[700px]:flex"
              aria-label="Toggle workflows"
              aria-controls="operator-explorer"
              aria-expanded={explorerOpen}
              onClick={() => setExplorerOpen((open) => !open)}
            >
              <PanelLeft aria-hidden="true" className="size-4" />
            </button>
          </header>
          {connectionError}
          <main
            className="workspace relative grid min-h-0 w-full flex-1 overflow-hidden grid-cols-[var(--workspace-explorer-column-width)_var(--workspace-explorer-divider-width)_minmax(0,1fr)] max-[700px]:grid-cols-[minmax(0,1fr)]"
            style={workspaceStyle}
          >
            <Explorer
              catalog={state.catalog}
              selection={selection}
              onSelect={select}
              pinned={explorerPinned}
              expanded={explorerExpanded}
              open={explorerOpen}
              onTogglePin={toggleExplorerPin}
              onHoverStart={previewExplorer}
              onHoverEnd={closeExplorerPreview}
              integrationsSelected={integrations !== undefined}
              onOpenIntegrations={openIntegrations}
              dataflowsSelected={dataflows}
              onOpenDataflows={api.listDataflows ? openDataflows : undefined}
              hostingLink={presentation.hostingLink}
            />
            {explorerPinned && (
              <WorkspaceDivider
                className="workspace-explorer-divider col-start-2 z-[5] w-4 -translate-x-1/2 max-[700px]:hidden"
                label="Resize Explorer"
                controls="operator-explorer"
                value={explorerWidth}
                min={EXPLORER_MIN_WIDTH}
                max={EXPLORER_MAX_WIDTH}
                pointerDirection={1}
                onChange={setExplorerWidth}
              />
            )}
            {content}
          </main>
        </div>
      </div>
    </IntegrationsProvider>
  );
}
