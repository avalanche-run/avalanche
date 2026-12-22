import { capText } from "./capText";
import type { HookRun, MachineStateEntry, MachineTransition } from "./machine";
import {
  type CSSProperties,
  type ReactNode,
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { ArrowLeft, RefreshCcwDot, Workflow as WorkflowIcon } from "lucide-react";

import type { OperatorApi } from "./api";
import {
  MachineRunActions,
  MachineSendPanel,
  machineStateEntries,
  retriesFromState,
  useMachineHistory,
  useMachineInstance,
  useMachineExitRun,
  useMachineReactionRun,
  useMachineStateEntry,
  useMachineStateEntryDetails,
  useRunWaits,
} from "./MachineWorkspace";
import { machineStateWait, type MachineGraphView } from "./machineGraph";
import { GraphCanvas, type CanvasReserve } from "./GraphCanvas";
import { MachineStatePanel } from "./MachineStatePanel";
import { machineHookWorkflows } from "./machineWorkflows";
import { Inspector } from "./Inspector";
import { RerunDialog } from "./RerunDialog";
import { canRerunRun, type RerunRequest } from "./rerun";
import type { FlowInfoMsg, InputFileAttachment, RunSnapshotMsg } from "./model";
import {
  runCostLabel,
  runCostTitle,
  runSkipsNote,
  stepTimeLabel,
  stepUsageTitle,
  type RunStepUsage,
} from "./model";
import { RunLogPane, stateEntryStep } from "./RunLogPane";
import { stepScopeLabel } from "./ScopeChip";
import { RunControls, type RunsPaused } from "./RunControls";
import { DecisionForm, type WaitCard } from "./RunWaitPanel";
import { DecisionInspector } from "./DecisionInspector";
import {
  decisionOutcome,
  decisionRun,
  decisionSpec,
  decisionSpecs,
  latestDecisionCards,
  type DecisionRun,
} from "./decisionGate";
import { childRunsByNode, RunTree, runName, useRunLinks } from "./RunTree";
import { RunTimeline, type TimelineFocus } from "./RunTimeline";
import {
  entryHighlight,
  filterTimeline,
  flowPending,
  flowTimeline,
  machinePending,
  machineTimeline,
  type GraphHighlight,
  type PendingItem,
  type TimelineEntry,
} from "./timelineEntries";
import { useInputDraft } from "./useInputDraft";
import { compareNewestRun, RunListPanel } from "./RunListPanel";
import { stepsChanged, type FlowSteps } from "./stepsChanged";
import type { OperatorProjection } from "./state";
import { IntegrationsProvider } from "./integrationsView";
import { useOperatorProjection } from "./state";
import { WorkspaceDivider } from "./WorkspaceDivider";
import { useRunEvaluations } from "./useRunEvaluations";
import { INPUT_NODE_ID } from "./workflowInput";
import { TERMINAL_STATUSES, runStatusLive } from "./runStatus";

import {
  INSPECTOR_MIN_WIDTH,
  maximumInspectorWidth,
  useWorkspaceLayout,
} from "./useWorkspaceLayout";

/** A host-supplied deployment, ordered newest first within its workflow. */
export interface WorkspaceDeployment {
  /** Full deployment identifier, exposed in the row title and accessible name. */
  id: string;
  /** Visible row label; hosts may abbreviate the identifier here. */
  label: string;
  /** Creation time in epoch seconds, matching run timestamps. */
  createdAt: number;
  /** Marks the current deployment; at most one item should be current. */
  current: boolean;
}

/** Host-owned deployment data and actions; operator-ui renders the timeline. */
export interface WorkspaceDeployments {
  /** Newest-first deployments, already filtered to this workflow. */
  items: WorkspaceDeployment[];
  /** Whether another page is available. */
  hasMore: boolean;
  /** A page request is in progress; renders a loading row and blocks more requests. */
  loading: boolean;
  /** Requests a page near the bottom. Update loading/items when the request settles. */
  loadMore?: () => void;
  /** Inline loading error. Omitted when there is no error. */
  error?: string;
  /** Identifier to highlight; omitted when no deployment is selected. */
  selectedId?: string;
  /** Selects a deployment's definition; does not change the current deployment. */
  onSelect: (id: string) => void;
  /** Optional non-current-row action with a page-level confirmation modal. Absent: no action. */
  setCurrent?: {
    /** Action label, rendered lowercase. Default "set current". */
    label?: string;
    /** Modal title. Default "Set current deployment?". */
    confirmTitle?: string;
    /** Confirmation wording for the chosen deployment. */
    confirmText: (item: WorkspaceDeployment) => string;
    /** Moves the current pointer. Rejected Error messages are shown inside the modal. */
    onConfirm: (id: string) => Promise<void>;
  };
}

export interface WorkflowWorkspaceProps {
  /** Global panel-layout storage key. Default "avalanche-operator-ui.layout"; set to namespace a host. */
  layoutStorageKey?: string;
  /** Pinned Current row label. Default "Current definition". */
  currentLabel?: string;
  /** Whether the pinned Current row reads selected. Default: while no run is selected. */
  currentSelected?: boolean;
  /** Muted trailing text action. Omitted: no action and no caret. */
  currentRowAction?: { label: string; onClick: () => void };
  /** Render the pinned current row on the Overview tab. Default true; false hides it on every tab. */
  showCurrentRow?: boolean;
  /**
   * With no run selected (Current), select each run that arrives and follow it. Default true;
   * false keeps the page where it is, for a host whose Current row shows a definition.
   */
  followArrivals?: boolean;
  /** Enables Overview | Deployments tabs; omitted: the stock runs-only timeline. */
  deployments?: WorkspaceDeployments;
  /** Controlled timeline tab when set; otherwise internal state starts at "runs". */
  timelineView?: "runs" | "deployments";
  /** Observes tab requests in either mode; controlled hosts must update timelineView. */
  onTimelineViewChange?: (view: "runs" | "deployments") => void;
  api: OperatorApi;
  workflowId: string;
  className?: string;
  onSelectedRunChange?: (runId: string | undefined) => void;
  runActionsEnabled?: boolean;
  /** Set while the host refuses new runs: Run and the schedule switch read off and disabled. */
  runsPaused?: RunsPaused;
  /** The flow name / kind row above the graph. Default true; false when the host shows the flow in its own header. */
  showFlowHeader?: boolean;
  definitionLabel?: string;
  /** Overrides the graph actions panel; null hides it, undefined uses built-in controls. */
  bottomRightPanel?: ReactNode;
  /** Host loading surface used until the initial catalog is available. */
  loadingFallback?: ReactNode;
  /** Host-proven: this catalog definition is the exact definition used by this run. */
  definitionRunId?: string;
  /** The flow's steps now, for a host whose catalog holds the definition of the run it shows. */
  currentSteps?: FlowSteps;
  navigation?: {
    selectedRunId?: string;
    /** `nodeId` is the step to open with the run, when a link names one. */
    onSelectRun: (runId: string | undefined, nodeId?: string) => void;
  };
  /**
   * Opens a related run (a parent or child in the run tree, or a call node's child)
   * whose flow or machine may differ, for hosts that route their own run pages.
   * Omitted: only runs of this workflow open.
   */
  onOpenRun?: (runId: string, workflowId: string) => void;
  /**
   * Opens another workflow's page: a hook's workflow, linked from a state machine's
   * state. Omitted: hook workflows are named, not linked.
   */
  onOpenWorkflow?: (workflowId: string) => void;
  /**
   * Shows the host's integrations screen, on one integration when named. With
   * it, a step that failed for a missing account links to that screen.
   */
  onOpenIntegrations?: (name?: string) => void;
  /** The step open when this workspace mounts, for a host whose URL names one. */
  initialNodeId?: string;
}

interface WorkflowWorkspaceSurfaceProps extends Pick<
  WorkflowWorkspaceProps,
  | "layoutStorageKey"
  | "definitionRunId"
  | "currentSteps"
  | "currentLabel"
  | "currentSelected"
  | "currentRowAction"
  | "showCurrentRow"
  | "followArrivals"
  | "deployments"
  | "timelineView"
  | "onTimelineViewChange"
  | "onOpenWorkflow"
> {
  api: OperatorApi;
  state: OperatorProjection;
  workflowId?: string;
  workflow?: FlowInfoMsg;
  selectedRunId?: string;
  onSelectRun: (runId: string | undefined, nodeId?: string) => void;
  /** The page moved to a run that arrived, not a person. Omitted: `onSelectRun` tells it. */
  onFollowRun?: (runId: string) => void;
  /** The host names the flow: the row above the graph shows only the way back and the run cost. */
  flowNamedByHost?: boolean;
  initialNodeId?: string;
  selectRun: (runId?: string) => Promise<void>;
  startRun: (
    workflowSelector: string,
    input?: Record<string, unknown>,
    inputFiles?: InputFileAttachment[],
  ) => Promise<string>;
  cancelRun: (runId: string) => Promise<void>;
  setScheduleEnabled: (
    workflowSelector: string,
    enabled: boolean,
    input?: Record<string, unknown>,
    inputFiles?: InputFileAttachment[],
  ) => Promise<void>;
  workflowReloadDescription?: string;
  className?: string;
  runActionsEnabled?: boolean;
  /** Set while the host refuses new runs: Run and the schedule switch read off and disabled. */
  runsPaused?: RunsPaused;
  /** The flow name / kind row above the graph. Default true; false when the host shows the flow in its own header. */
  showFlowHeader?: boolean;
  definitionLabel?: string;
  bottomRightPanel?: ReactNode;
  /**
   * Opens a related run (a parent or child in the run tree, or a call node's child)
   * whose flow or machine may differ. Omitted: only runs of this workflow open.
   */
  onOpenRun?: (runId: string, workflowId: string) => void;
  /** The way back to the page a hook's workflow link was followed from, in the flow header. */
  returnTo?: { label: string; onReturn: () => void };
}

/** Both hosts share selection policy, graph, run controls, and the inspector column. */
/** Room left under the floating timeline for the canvas controls (zoom, fit, orientation). */
const TIMELINE_CONTROLS_CLEARANCE = 210;
const EMPTY_TRANSITIONS: MachineTransition[] = [];
const TIMELINE_MIN_HEIGHT = 160;
/**
 * Below this canvas width a run page folds the floating runs panel to a one-line
 * chip by default, so the graph is fitted into the whole canvas (the reader's own
 * choice, either way, is remembered).
 */
export const RUNS_FOLD_WIDTH = 900;
/** Machine state entries the run timeline lists at first; earlier ones load on request. */
const TIMELINE_STATE_ENTRIES = 10;
const EMPTY_WAITS: WaitCard[] = [];

const paneAction =
  "cursor-pointer rounded border border-line bg-panel px-1.5 py-0.5 font-mono text-[9px] text-acid";

/** "a", "a and b", "a, b and c", capitalised. */
/**
 * Whether a badge pinned to the canvas's top-right corner (the snapshot or expired
 * banner) clears the runs panel floating over its top-left corner. On a narrow
 * canvas they meet; the badge is then hidden rather than drawn under the panel.
 */
function useClearOfPanel(reserve: CanvasReserve | undefined) {
  const [element, setElement] = useState<HTMLElement | null>(null);
  const [clear, setClear] = useState(true);
  useEffect(() => {
    if (!element) return;
    const update = () =>
      setClear(
        reserve === undefined ||
          element.offsetLeft >= reserve.width + 8 ||
          element.offsetTop >= (reserve.height ?? Infinity),
      );
    update();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(update);
    observer.observe(element);
    if (element.parentElement) observer.observe(element.parentElement);
    return () => observer.disconnect();
  }, [element, reserve]);
  return [setElement, clear] as const;
}

function sentenceList(items: readonly string[]) {
  const text =
    items.length <= 1
      ? (items[0] ?? "")
      : `${items.slice(0, -1).join(", ")} and ${items.at(-1)}`;
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export function WorkflowWorkspaceSurface({
  api,
  state,
  workflowId,
  workflow,
  selectedRunId,
  onSelectRun,
  onFollowRun = onSelectRun,
  initialNodeId,
  selectRun,
  startRun,
  cancelRun,
  setScheduleEnabled,
  workflowReloadDescription = "Workflow change detected. Scanning...",
  className = "",
  runActionsEnabled = true,
  runsPaused,
  showFlowHeader = true,
  flowNamedByHost = false,
  definitionLabel,
  bottomRightPanel,
  definitionRunId,
  currentSteps,
  currentLabel,
  currentSelected,
  currentRowAction,
  showCurrentRow,
  followArrivals = true,
  deployments,
  timelineView,
  onTimelineViewChange,
  layoutStorageKey,
  onOpenRun,
  onOpenWorkflow,
  returnTo,
}: WorkflowWorkspaceSurfaceProps) {
  const [inspectedNode, setInspectedNode] = useState(initialNodeId);
  const [rerunStep, setRerunStep] = useState<{ runId: string; nodeId: string; slug: string }>();
  const {
    layout,
    setInspectorWidth,
    setTimelineExpanded,
    setLogHeight,
    setLogExpanded,
    setRunPaneTab,
    setRunsCollapsed,
  } = useWorkspaceLayout(layoutStorageKey);
  const { timelineExpanded, inspectorWidth } = layout;
  const timelineElement = useRef<HTMLDivElement>(null);
  // The timeline can mount after the first render (a host's loading fallback, the run
  // list appearing); its node is state so its sizing attaches whenever it mounts.
  const [timelineNode, setTimelineNode] = useState<HTMLDivElement | null>(null);
  const timelineRef = useCallback((node: HTMLDivElement | null) => {
    timelineElement.current = node;
    setTimelineNode(node);
  }, []);
  const timelineBounds = useRef<DOMRect | undefined>(undefined);
  const timelineAnimation = useRef<Animation | undefined>(undefined);
  const workspaceId = useId();
  const navigationGeneration = useRef(0);
  // Invalidate pending start navigation even when the user leaves and returns to the
  // same selection. Layout cleanup also closes the scope before unmount completes.
  useLayoutEffect(
    () => () => {
      navigationGeneration.current += 1;
    },
    [workflowId, selectedRunId],
  );
  const latestRunId = useMemo(() => {
    let newest: (typeof state.runs)[string] | undefined;
    for (const run of Object.values(state.runs)) {
      if (run.workflowId === workflowId && (!newest || compareNewestRun(run, newest) < 0)) {
        newest = run;
      }
    }
    return newest?.runId;
  }, [state.runs, workflowId]);
  // User intent is independent of snapshots: reconnect baselines can clear the projection,
  // and a burst of new runs must not turn a deliberate older selection into latest-following.
  const selection = useRef<{
    workflowId?: string;
    observedRunId?: string;
    latestRunId?: string;
    awaitingStartedRunId?: string;
    following: boolean;
    pendingSelection?: { runId?: string };
  }>({ following: false });

  useEffect(() => {
    if (!workflowId) return;
    const current = selection.current;
    if (current.workflowId !== workflowId) {
      // The first workflow keeps the host's initial step; only a switch clears it.
      if (current.workflowId !== undefined) setInspectedNode(undefined);
      current.workflowId = workflowId;
      current.observedRunId = selectedRunId;
      current.latestRunId = latestRunId;
      current.awaitingStartedRunId = undefined;
      current.following = false;
      current.pendingSelection = undefined;
    } else if (current.observedRunId !== selectedRunId) {
      if (!current.pendingSelection || current.pendingSelection.runId !== selectedRunId) {
        // A host route change, rather than a selection made by this workspace: it pins.
        current.following = false;
        current.awaitingStartedRunId = undefined;
      }
      current.observedRunId = selectedRunId;
      current.pendingSelection = undefined;
    }
    if (state.connection !== "live") return;
    // Only Current follows arrivals, and only when the host asks for it (followArrivals):
    // a run that arrives never moves a page showing a definition or a picked run. Current
    // follows arrivals, not the history already present when it was opened.
    if (
      followArrivals &&
      selectedRunId === undefined &&
      timelineView !== "deployments" &&
      !current.pendingSelection &&
      latestRunId !== undefined &&
      latestRunId !== current.latestRunId
    ) {
      current.following = true;
    }
    current.latestRunId = latestRunId;
    // A run started from this page is selected once it enters the timeline (the start
    // response can precede its creation event); it does not start following.
    let startedRunId: string | undefined;
    if (current.awaitingStartedRunId && state.runs[current.awaitingStartedRunId]) {
      startedRunId = current.awaitingStartedRunId;
      current.awaitingStartedRunId = undefined;
    }
    const desiredRunId =
      startedRunId ??
      (current.following && latestRunId !== undefined ? latestRunId : selectedRunId);
    if (
      desiredRunId !== selectedRunId &&
      (!current.pendingSelection || current.pendingSelection.runId !== desiredRunId)
    ) {
      current.pendingSelection = { runId: desiredRunId };
      if (desiredRunId === undefined || startedRunId !== undefined) onSelectRun(desiredRunId);
      else onFollowRun(desiredRunId);
    }
    // A baseline from another operator drops the projection's selection; reload the user's intent.
    if (state.selectedRunId !== desiredRunId) void selectRun(desiredRunId);
  }, [
    latestRunId,
    onFollowRun,
    onSelectRun,
    selectRun,
    selectedRunId,
    followArrivals,
    state.connection,
    state.runs,
    state.selectedRunId,
    timelineView,
    workflowId,
  ]);

  const selectWorkflowRun = useCallback(
    (runId: string | undefined, started = false, nodeId?: string) => {
      navigationGeneration.current += 1;
      selection.current.pendingSelection =
        selection.current.observedRunId === runId ? undefined : { runId };
      // Picking a run pins it, the newest included; Current (no run) follows.
      selection.current.following = false;
      selection.current.awaitingStartedRunId = started ? runId : undefined;
      if (nodeId === undefined) onSelectRun(runId);
      else onSelectRun(runId, nodeId);
      void selectRun(runId);
    },
    [onSelectRun, selectRun],
  );
  const openReusedSource = useCallback(
    (runId: string, nodeId: string) => {
      setInspectedNode(nodeId);
      selectWorkflowRun(runId, false, nodeId);
    },
    [selectWorkflowRun],
  );
  const startRerun = useCallback(
    async (request: RerunRequest) => {
      if (!api.startRerun) throw new Error("This host cannot start reruns");
      const generation = navigationGeneration.current;
      const runId = await api.startRerun(request);
      if (navigationGeneration.current === generation) selectWorkflowRun(runId, true);
      return runId;
    },
    [api, selectWorkflowRun],
  );
  const startWorkflowRun = useCallback(
    async (
      workflowSelector: string,
      input?: Record<string, unknown>,
      inputFiles?: InputFileAttachment[],
    ) => {
      const generation = navigationGeneration.current;
      // A data flow runs only as a refresh: Run asks for one (or queues its follow-up).
      const runId =
        workflow?.dataflow && api.refreshDataflow
          ? (await api.refreshDataflow(workflowSelector)).runId
          : await startRun(workflowSelector, input, inputFiles);
      if (navigationGeneration.current === generation) selectWorkflowRun(runId, true);
      return runId;
    },
    [api, selectWorkflowRun, startRun, workflow?.dataflow],
  );
  const closePanel = useCallback(() => setInspectedNode(undefined), []);
  // Keeps the inspected node while leaving the run for the current definition.
  const openCurrentDefinition = useCallback(
    () => selectWorkflowRun(undefined),
    [selectWorkflowRun],
  );
  const openNode = useCallback((nodeId: string) => setInspectedNode(nodeId), []);
  const toggleTimeline = useCallback((expanded: boolean) => {
    timelineBounds.current = timelineElement.current?.getBoundingClientRect();
    timelineAnimation.current?.cancel();
    setTimelineExpanded(expanded);
  }, []);
  const openAllRuns = useCallback(() => toggleTimeline(true), [toggleTimeline]);
  const closeAllRuns = useCallback(() => toggleTimeline(false), [toggleTimeline]);

  useLayoutEffect(() => {
    const element = timelineElement.current;
    const previous = timelineBounds.current;
    timelineBounds.current = undefined;
    if (
      !element?.animate ||
      !previous ||
      window.matchMedia("(prefers-reduced-motion: reduce)").matches
    )
      return;
    const next = element.getBoundingClientRect();
    const animation = element.animate(
      [
        {
          width: `${previous.width}px`,
          height: `${previous.height}px`,
          transform: `translate(${previous.left - next.left}px, ${previous.top - next.top}px)`,
          overflow: "hidden",
        },
        {
          width: `${next.width}px`,
          height: `${next.height}px`,
          transform: "translate(0, 0)",
          overflow: "hidden",
        },
      ],
      { duration: 220, easing: "cubic-bezier(0.2, 0, 0, 1)" },
    );
    timelineAnimation.current = animation;
    return () => animation.cancel();
  }, [timelineExpanded]);

  // The collapsed runs panel floats over the canvas's top-left corner; every graph
  // (flow or machine) is fitted clear of it, beside or below it, whichever fits the
  // graph larger (expanded, it is a column beside the canvas).
  const [timelineReserve, setTimelineReserve] = useState<CanvasReserve>();
  // The floating timeline stops above the canvas controls (bottom left) and scrolls.
  const [graphShell, setGraphShell] = useState<HTMLDivElement | null>(null);
  const [timelineMaxHeight, setTimelineMaxHeight] = useState<number>();
  const [bannerRef, bannerClear] = useClearOfPanel(timelineReserve);
  const bannerHidden = bannerClear ? "" : " invisible";
  useEffect(() => {
    const element = timelineNode;
    const shell = graphShell;
    if (!element || typeof ResizeObserver === "undefined") {
      setTimelineReserve(undefined);
      setTimelineMaxHeight(undefined);
      return;
    }
    const update = () => {
      const floating = getComputedStyle(element).position === "absolute" && !timelineExpanded;
      const next = floating
        ? {
            width: Math.round(element.offsetLeft + element.offsetWidth),
            height: Math.round(element.offsetTop + element.offsetHeight),
          }
        : undefined;
      setTimelineReserve((current) =>
        current?.width === next?.width && current?.height === next?.height ? current : next,
      );
      const limit =
        floating && shell
          ? Math.max(TIMELINE_MIN_HEIGHT, shell.clientHeight - TIMELINE_CONTROLS_CLEARANCE)
          : undefined;
      setTimelineMaxHeight(limit);
    };
    update();
    const observer = new ResizeObserver(update);
    observer.observe(element);
    if (shell) observer.observe(shell);
    return () => observer.disconnect();
  }, [timelineExpanded, timelineNode, graphShell]);

  const historical = selectedRunId !== undefined;
  // Preserve a definition the user already saw while their run selection loads.
  // A direct run open has no retained definition: only a host-proven pin may paint.
  const [retainedDefinition, setRetainedDefinition] = useState<FlowInfoMsg>();
  useEffect(() => {
    if (!historical) setRetainedDefinition(workflow);
  }, [historical, workflow]);
  const pendingDefinition =
    !historical || definitionRunId === selectedRunId
      ? workflow
      : retainedDefinition?.workflowId === workflowId
        ? retainedDefinition
        : undefined;
  // The canvas width decides whether a run page folds the runs panel by default.
  const [canvasShell, setCanvasShell] = useState<HTMLElement | null>(null);
  const [canvasShellWidth, setCanvasShellWidth] = useState<number>();
  useEffect(() => {
    if (!canvasShell || typeof ResizeObserver === "undefined") return;
    const update = () => setCanvasShellWidth(canvasShell.clientWidth || undefined);
    update();
    const observer = new ResizeObserver(update);
    observer.observe(canvasShell);
    return () => observer.disconnect();
  }, [canvasShell]);
  const runsFolded =
    historical &&
    !timelineExpanded &&
    (layout.runsCollapsed ??
      (canvasShellWidth !== undefined && canvasShellWidth < RUNS_FOLD_WIDTH));
  // One input draft for Run, the schedule and the graph's input popup.
  const inputDraft = useInputDraft(!historical ? workflow : undefined, api);
  const loadedRun =
    historical &&
    state.selectedRunId === selectedRunId &&
    state.selectedRunStatus === "ready" &&
    state.selectedRun?.summary?.runId === selectedRunId
      ? state.selectedRun
      : undefined;
  const [retainedRun, setRetainedRun] = useState<RunSnapshotMsg>();
  useEffect(() => {
    setRetainedRun((current) => {
      if (!historical) return undefined;
      return loadedRun ?? current;
    });
  }, [historical, loadedRun]);
  const run =
    loadedRun ??
    (historical && retainedRun?.summary?.workflowId === workflowId ? retainedRun : undefined);
  // A snapshot's page and detail tokens belong to the api that read it. A host that hands
  // in a new api for the same operator keeps the shown run's panes on the api that read
  // it, until the run's next snapshot, read through the new api, replaces it.
  const runReader = useRef<{ run: RunSnapshotMsg; api: OperatorApi }>(undefined);
  if (loadedRun && runReader.current?.run !== loadedRun)
    runReader.current = { run: loadedRun, api };
  const readerApi = run && runReader.current?.run === run ? runReader.current.api : api;
  // Retry on a quarantined input commit starts a refresh; follow it, as Run and Rerun do.
  const runApi = useMemo(() => {
    const retryInputCommit = readerApi.retryInputCommit?.bind(readerApi);
    if (!retryInputCommit) return readerApi;
    return Object.assign(Object.create(readerApi) as OperatorApi, {
      retryInputCommit: async (table: string, version: number) => {
        const generation = navigationGeneration.current;
        const answer = await retryInputCommit(table, version);
        if (navigationGeneration.current === generation) selectWorkflowRun(answer.runId, true);
        return answer;
      },
    });
  }, [readerApi, selectWorkflowRun]);
  const evaluationState = useRunEvaluations(
    api,
    run?.operatorInstanceId ?? "",
    run?.summary?.runId,
  );
  // A machine instance is a run: the same page, with the graph in machine mode,
  // its state entries as a section of the run timeline and its detail in the side panel.
  const machineSpec = workflow?.machineSpec;
  const machineRunId = machineSpec ? selectedRunId : undefined;
  // Machine reads follow the run's revision from the update stream (each host bumps
  // it on a machine change) and poll with backoff only while the run is live.
  const runRevision =
    (selectedRunId !== undefined ? state.runs[selectedRunId]?.revision : undefined) ??
    run?.summary?.revision;
  const runStatusValue =
    (selectedRunId !== undefined ? state.runs[selectedRunId]?.status : undefined) ??
    run?.summary?.status;
  const runLive = runStatusLive(runStatusValue);
  const machineRefresh = useMemo(
    () => ({ live: runLive, refreshKey: runRevision }),
    [runLive, runRevision],
  );
  const machineRead = useMachineInstance(api, machineRunId, machineRefresh);
  const machineInstance =
    machineRunId !== undefined && machineRead.value?.run_id === machineRunId
      ? machineRead.value
      : undefined;
  const machineHistory = useMachineHistory(api, machineRunId, machineRefresh);
  // `reaction` picks one reaction run of the entry, or its exit hook run; without it,
  // the entry hook.
  const [stateEntrySelection, setStateEntrySelection] = useState<{
    runId: string;
    entry: number;
    reaction?: HookRun;
  }>();
  const selectedStateEntry =
    stateEntrySelection && stateEntrySelection.runId === machineRunId
      ? stateEntrySelection.entry
      : undefined;
  const selectedHookRun =
    selectedStateEntry === undefined ? undefined : stateEntrySelection?.reaction;
  const selectedExit = selectedHookRun === "exit";
  const selectedReaction = typeof selectedHookRun === "number" ? selectedHookRun : undefined;
  const currentStateEntry =
    selectedStateEntry !== undefined &&
    selectedStateEntry === machineInstance?.entry &&
    !machineInstance.finished;
  const stateEntryRead = useMachineStateEntry(
    api,
    machineRunId,
    selectedStateEntry,
    currentStateEntry,
    `${machineInstance?.entry}:${machineInstance?.status}:${runRevision}`,
  );
  const stateEntry =
    selectedStateEntry !== undefined && stateEntryRead.value?.entry === selectedStateEntry
      ? stateEntryRead.value
      : undefined;
  // A retry of a failed or cancelled run from the selected state entry: a new run.
  const [entryRetry, setEntryRetry] = useState<{
    runId: string;
    busy: boolean;
    error?: string;
  }>();
  const retryFromEntry = (runId: string, entry: number) => {
    setEntryRetry({ runId, busy: true });
    api.retryMachineFromEntry!(runId, entry).then(
      (retried) => {
        setEntryRetry(undefined);
        selectWorkflowRun(retried);
      },
      (cause: unknown) =>
        setEntryRetry({
          runId,
          busy: false,
          error: cause instanceof Error ? cause.message : "Retry failed",
        }),
    );
  };
  const reactionRunRead = useMachineReactionRun(
    api,
    machineRunId,
    selectedStateEntry,
    selectedReaction,
    currentStateEntry,
    `${machineInstance?.entry}:${machineInstance?.status}:${runRevision}`,
  );
  const exitRunRead = useMachineExitRun(
    api,
    machineRunId,
    selectedStateEntry,
    selectedExit,
    currentStateEntry,
    `${machineInstance?.entry}:${machineInstance?.status}:${runRevision}`,
  );
  const reactionRun = selectedExit
    ? exitRunRead.value?.entry === selectedStateEntry && exitRunRead.value?.hook === "exit"
      ? exitRunRead.value
      : undefined
    : selectedReaction !== undefined &&
        reactionRunRead.value?.entry === selectedStateEntry &&
        reactionRunRead.value?.number === selectedReaction
      ? reactionRunRead.value
      : undefined;
  // A selected state entry's steps (its entry hook's, one reaction run's or its exit
  // hook's) are shown exactly like a flow run's.
  const stateEntryRun =
    selectedHookRun === undefined ? stateEntry?.snapshot : reactionRun?.snapshot;
  // Retention removed this state entry's steps; say so instead of drawing another graph.
  const stateEntryExpired = stateEntry?.disposition === "expired";
  // The key-to-run link outlives history: the run stays, its history reads `expired`.
  const runExpired =
    run?.summary?.expired === true ||
    (selectedRunId !== undefined && state.runs[selectedRunId]?.expired === true);
  const [sendFor, setSendFor] = useState<string>();
  const sendOpen = machineRunId !== undefined && sendFor === machineRunId;
  const openSend = useCallback(() => {
    setInspectedNode(undefined);
    setDecisionState(undefined);
    setStatePanel(undefined);
    setSendFor(machineRunId);
  }, [machineRunId]);
  const selectStateEntry = useCallback(
    (next: number | undefined, reaction?: HookRun) => {
      setInspectedNode(undefined);
      setStateEntrySelection(
        next === undefined || machineRunId === undefined
          ? undefined
          : { runId: machineRunId, entry: next, reaction },
      );
    },
    [machineRunId],
  );
  const instanceSpecJson = machineInstance?.machine_spec
    ? JSON.stringify(machineInstance.machine_spec)
    : undefined;
  const shownMachineSpec = useMemo(
    () =>
      instanceSpecJson ? (JSON.parse(instanceSpecJson) as typeof machineSpec) : machineSpec,
    [instanceSpecJson, machineSpec],
  );
  // Reaction runs are read only for a machine that declares reactions, on a host that lists them.
  const machineReactions =
    Boolean(api.listMachineReactionRuns) &&
    Object.values(shownMachineSpec?.states ?? {}).some((state) => state.reactions?.length);
  const historyPage = machineHistory.value;
  // Selecting a state on the graph narrows the run timeline to that state.
  const [stateSelection, setStateSelection] = useState<{ runId: string; state: string }>();
  const stateFilter =
    stateSelection && stateSelection.runId === machineRunId ? stateSelection.state : undefined;
  const runPaneTab = layout.runPaneTab ?? (machineRunId ? "timeline" : "logs");
  // A decision state's side panel, opened from its gate, on the definition or a run.
  const decisionScope = machineRunId ?? `definition:${workflowId}`;
  const [decisionState, setDecisionState] = useState<{ scope: string; state: string }>();
  const openDecisionState = useCallback(
    (state: string) => {
      setInspectedNode(undefined);
      setSendFor(undefined);
      setStatePanel(undefined);
      setDecisionState({ scope: decisionScope, state });
    },
    [decisionScope],
  );
  // A state's side panel, opened from its card, on the definition or a run.
  const [statePanel, setStatePanel] = useState<{ scope: string; state: string }>();
  const panelState = statePanel?.scope === decisionScope ? statePanel.state : undefined;
  const openMachineState = useCallback(
    (state: string) => {
      setInspectedNode(undefined);
      setSendFor(undefined);
      setDecisionState(undefined);
      setStatePanel({ scope: decisionScope, state });
      if (!machineRunId) return;
      setStateSelection({ runId: machineRunId, state });
      setRunPaneTab("timeline");
      setLogExpanded(true);
    },
    [decisionScope, machineRunId, setLogExpanded, setRunPaneTab],
  );
  // A transition card opens its target as the graph does: a decision state opens its gate's panel.
  const openStateFromPanel = useCallback(
    (state: string) => {
      openMachineState(state);
      if (shownMachineSpec?.states[state]?.decision) openDecisionState(state);
    },
    [openDecisionState, openMachineState, shownMachineSpec],
  );
  const closeStatePanel = useCallback(() => {
    setStatePanel(undefined);
    setStateSelection(undefined);
  }, []);
  const clearGraphSelection = useCallback(() => {
    setInspectedNode(undefined);
    setStateSelection(undefined);
    setDecisionState(undefined);
    setStatePanel(undefined);
  }, []);
  // Hook links: the catalog workflow each hook runs opens its own page.
  const catalogFlows = state.catalog?.workflows;
  const hookWorkflows = useMemo(
    () =>
      workflow?.machineSpec && catalogFlows
        ? machineHookWorkflows(workflow, catalogFlows)
        : undefined,
    [catalogFlows, workflow],
  );
  const openHookWork = useCallback(
    (work: string) => {
      const target = hookWorkflows?.get(work);
      return target && onOpenWorkflow ? () => onOpenWorkflow(target.workflowId) : undefined;
    },
    [hookWorkflows, onOpenWorkflow],
  );
  const machineState = machineInstance?.state;
  const machineStatus = machineInstance?.status;
  const machineDue = machineInstance?.due;
  const machineNextTick = machineInstance?.next_tick;
  // An expired run's history (waits, event facts) is gone: it is not read (R5).
  const runWaits = useRunWaits(
    api,
    run && !runExpired ? selectedRunId : undefined,
    machineRefresh,
  );
  const waitCards = runWaits.value ?? EMPTY_WAITS;
  // Each decision state's latest card in this run: its gate's status and answer.
  const machineDecisionCards = useMemo(
    () => (machineRunId ? latestDecisionCards(waitCards) : undefined),
    [machineRunId, waitCards],
  );
  const machineDecisions = useMemo(
    () =>
      machineDecisionCards &&
      Object.fromEntries(
        Object.entries(machineDecisionCards).flatMap(([name, card]) => {
          const decided = decisionRun(card, undefined);
          return decided ? [[name, decided] as [string, DecisionRun]] : [];
        }),
      ),
    [machineDecisionCards],
  );
  // What the current state waits for, said as the runs list says WAITING.
  const runWaitingOn =
    selectedRunId !== undefined ? state.runs[selectedRunId]?.waitingOn : undefined;
  const machineWait = useMemo(
    () => machineStateWait(machineInstance, runStatusValue, runWaitingOn, waitCards),
    [machineInstance, runStatusValue, runWaitingOn, waitCards],
  );
  const selectedDecisionState =
    decisionState?.scope === decisionScope ? decisionState.state : undefined;
  const machineView = useMemo<MachineGraphView | undefined>(
    () =>
      shownMachineSpec
        ? {
            spec: shownMachineSpec,
            state: machineState,
            status: machineStatus,
            wait: machineWait,
            due: machineDue,
            nextTick: machineNextTick,
            onOpenState: openMachineState,
            selected: stateFilter ?? panelState ?? selectedDecisionState,
            onOpenWork: openHookWork,
            decisions: machineDecisions,
            onOpenDecision: openDecisionState,
          }
        : undefined,
    [
      machineDecisions,
      openDecisionState,
      machineDue,
      machineNextTick,
      machineState,
      machineStatus,
      machineWait,
      openHookWork,
      openMachineState,
      panelState,
      selectedDecisionState,
      shownMachineSpec,
      stateFilter,
    ],
  );
  const requestingRun =
    run?.summary?.lifecycle === "requesting" ||
    (run !== undefined &&
      run === loadedRun &&
      state.selectedRunStructureRepairEventUlid !== undefined);
  // Requesting snapshots have no run-pinned graph yet. Keep the definition visible
  // through the status update and the subsequent prepared-snapshot refresh.
  const previewWorkflow = requestingRun && !run?.topology?.nodeIds.length;
  const shownTopology = stateEntryRun
    ? stateEntryRun.topology
    : previewWorkflow
      ? workflow
      : run
        ? run.topology
        : pendingDefinition;
  const shownNodeIds = shownTopology?.nodeIds;
  const flowChanged = stepsChanged(run, workflow, currentSteps);
  const shownInputDeclaration = shownTopology?.inputDeclarationJson;
  const topologyNodeIds = useMemo(
    () =>
      shownNodeIds && shownInputDeclaration ? [INPUT_NODE_ID, ...shownNodeIds] : shownNodeIds,
    [shownInputDeclaration, shownNodeIds],
  );
  useEffect(() => {
    if (!topologyNodeIds) return;
    setInspectedNode((current) =>
      current && !topologyNodeIds.includes(current) ? undefined : current,
    );
  }, [topologyNodeIds]);
  const inspectedNodeAvailable =
    !inspectedNode || !topologyNodeIds || topologyNodeIds.includes(inspectedNode);
  const nodeInspectorOpen = Boolean(
    inspectedNode && inspectedNodeAvailable && !requestingRun && (!historical || run),
  );
  // A machine run's send form opens in the side panel, like the run input form.
  const panelDecisionState = selectedDecisionState;
  const panelDecision =
    panelDecisionState !== undefined
      ? shownMachineSpec?.states[panelDecisionState]?.decision
      : undefined;
  const decisionStateOpen =
    panelDecision !== undefined && !nodeInspectorOpen && (!machineRunId || run !== undefined);
  const statePanelOpen =
    panelState !== undefined &&
    !decisionStateOpen &&
    !nodeInspectorOpen &&
    shownMachineSpec !== undefined &&
    (!machineRunId || run !== undefined);
  const inspectorOpen =
    nodeInspectorOpen || (sendOpen && run !== undefined) || decisionStateOpen || statePanelOpen;
  const displayedRunId = run?.summary?.runId;
  const hostStepUsage = useHostStepUsage(api, displayedRunId, run?.summary?.status);
  // The run timeline: one chronological list of the run's events, the same for
  // flow and machine runs, in the bottom pane beside Logs.
  const settled = runStatusValue === undefined ? undefined : !runLive;
  const selectedRunWaitKind = useMemo(() => {
    const active =
      run?.nodes.filter((node) => ["running", "waiting"].includes(node.status)) ?? [];
    const kinds = new Map(waitCards.map((card) => [card.nodeId, card.kind]));
    if (
      !active.length ||
      active.some(
        (node) =>
          !kinds.has(node.nodeId) &&
          run?.topology?.nodeTypes[node.mapParent || node.nodeId] !== "wait",
      )
    )
      return undefined;
    return active.some((node) => kinds.get(node.nodeId) === "decision") ? "decision" : "event";
  }, [run, waitCards]);
  const windowStateEntries = useMemo(() => {
    if (!machineInstance) return [];
    // A window before the latest page of history does not hold the current state entry.
    const latestWindow = historyPage?.next_cursor == null;
    return machineStateEntries(machineInstance, historyPage)
      .map((item) => item.entry)
      .filter(
        (stateEntryNumber) =>
          latestWindow || historyPage?.items.some((item) => item.entry === stateEntryNumber),
      )
      .sort((left, right) => left - right);
  }, [historyPage, machineInstance]);
  const [stateEntryCount, setStateEntryCount] = useState<{ runId?: string; count: number }>({
    count: TIMELINE_STATE_ENTRIES,
  });
  const shownStateEntryCount =
    stateEntryCount.runId === machineRunId ? stateEntryCount.count : TIMELINE_STATE_ENTRIES;
  const shownStateEntries = useMemo(
    () => windowStateEntries.slice(-shownStateEntryCount),
    [shownStateEntryCount, windowStateEntries],
  );
  const hiddenStateEntries = windowStateEntries.length - shownStateEntries.length;
  const liveStateEntry =
    machineInstance && !machineInstance.finished && runLive ? machineInstance.entry : undefined;
  const stateEntryDetails = useMachineStateEntryDetails(
    api,
    machineRunId,
    shownStateEntries,
    liveStateEntry,
    `${machineInstance?.entry}:${machineInstance?.status}:${runRevision}`,
    !runExpired,
    machineReactions && !runExpired,
  );
  const terminalStatuses = TERMINAL_STATUSES;
  const fromStart =
    machineHistory.cursor === undefined &&
    hiddenStateEntries === 0 &&
    (shownStateEntries[0] ?? 1) <= 1;
  const timelineEntries = useMemo<TimelineEntry[]>(() => {
    if (!run) return [];
    if (machineRunId) {
      if (!machineInstance) return [];
      return machineTimeline({
        spec: shownMachineSpec,
        instance: machineInstance,
        history: historyPage?.items ?? [],
        entries: shownStateEntries,
        details: stateEntryDetails.details,
        waits: waitCards,
        startedAt: run.summary?.triggeredAt,
        status: runStatusValue,
        settled: settled === true,
        fromStart,
        clocksPending:
          api.getMachineStateEntry !== undefined &&
          shownStateEntries.some((item) => {
            const read = stateEntryDetails.details.get(item);
            return !read?.record && !read?.error;
          }),
      });
    }
    return flowTimeline({ run, waits: waitCards, settled: settled === true, terminalStatuses });
  }, [
    api.getMachineStateEntry,
    fromStart,
    historyPage,
    machineInstance,
    machineRunId,
    run,
    runStatusValue,
    settled,
    shownMachineSpec,
    shownStateEntries,
    terminalStatuses,
    stateEntryDetails.details,
    waitCards,
  ]);
  const pendingItems = useMemo<PendingItem[]>(
    () =>
      machineRunId
        ? machinePending(machineInstance, shownMachineSpec, waitCards, settled)
        : flowPending(waitCards, settled !== false),
    [machineInstance, machineRunId, settled, shownMachineSpec, waitCards],
  );
  // A graph selection narrows the timeline: a state, or an inspected step.
  const filterNode =
    inspectedNode && inspectedNode !== INPUT_NODE_ID && (stateEntryRun || !machineRunId)
      ? inspectedNode
      : undefined;
  const timelineFilter = useMemo(
    () =>
      stateFilter !== undefined
        ? { state: stateFilter }
        : filterNode !== undefined
          ? { nodeId: filterNode }
          : undefined,
    [filterNode, stateFilter],
  );
  const filteredEntries = useMemo(
    () => filterTimeline(timelineEntries, timelineFilter),
    [timelineEntries, timelineFilter],
  );
  const shownTopologyNames = (stateEntryRun ?? run)?.topology?.displayNames;
  const filterLabel =
    stateFilter !== undefined
      ? `State: ${stateFilter}`
      : filterNode !== undefined
        ? stepScopeLabel(filterNode, shownTopologyNames)
        : undefined;
  const timelineScope = useMemo(
    () =>
      filterLabel
        ? {
            label: filterLabel,
            onClear: () => {
              // The state's graph selection and its side panel go with the scope.
              setStateSelection(undefined);
              setStatePanel(undefined);
              if (filterNode !== undefined) setInspectedNode(undefined);
            },
          }
        : undefined,
    [filterLabel, filterNode],
  );
  // Hovered and selected entries point the graph at their state, arc or step.
  const [hover, setHover] = useState<{ runId?: string; focus?: TimelineFocus }>({});
  const [selectedEntry, setSelectedEntry] = useState<{
    runId?: string;
    entry?: TimelineEntry;
  }>({});
  const hoverFocus = hover.runId === selectedRunId ? hover.focus : undefined;
  const chosenEntry = selectedEntry.runId === selectedRunId ? selectedEntry.entry : undefined;
  const focus: TimelineFocus | undefined = hoverFocus ?? chosenEntry;
  const machineGraphShown = machineView !== undefined && !stateEntryRun && !stateEntryExpired;
  const focusKey = focus
    ? JSON.stringify([focus.id, focus.state, focus.arc, focus.nodeId, machineGraphShown])
    : "";
  const graphHighlight = useMemo<GraphHighlight | undefined>(() => {
    if (!focusKey) return undefined;
    const [, state, arc, nodeId, machineShown] = JSON.parse(focusKey) as [
      string,
      string | undefined,
      TimelineEntry["arc"] | undefined,
      string | undefined,
      boolean,
    ];
    if (machineShown) return state || arc ? entryHighlight({ state, arc }) : undefined;
    return nodeId ? { nodeId } : undefined;
  }, [focusKey]);
  const onTimelineHover = useCallback(
    (next: TimelineFocus | undefined) => setHover({ runId: selectedRunId, focus: next }),
    [selectedRunId],
  );
  const onTimelineSelect = useCallback(
    (entry: TimelineEntry | undefined) => {
      setSelectedEntry({ runId: selectedRunId, entry });
      // With the entry's steps open, a reaction run's line shows that run's steps.
      if (entry?.reaction !== undefined && entry.entry === selectedStateEntry)
        selectStateEntry(entry.entry, entry.reaction);
    },
    [selectStateEntry, selectedRunId, selectedStateEntry],
  );
  // A state entry's step opens once that state entry's steps are on the graph.
  const [pendingStateEntryNode, setPendingStateEntryNode] = useState<{
    entry: number;
    nodeId: string;
  }>();
  useEffect(() => {
    if (
      !pendingStateEntryNode ||
      stateEntry?.entry !== pendingStateEntryNode.entry ||
      !topologyNodeIds?.includes(pendingStateEntryNode.nodeId)
    )
      return;
    setInspectedNode(pendingStateEntryNode.nodeId);
    setPendingStateEntryNode(undefined);
  }, [pendingStateEntryNode, topologyNodeIds, stateEntry]);
  const openStateEntryStep = useCallback(
    (stateEntryNumber: number, nodeId?: string, reaction?: HookRun) => {
      selectStateEntry(stateEntryNumber, reaction);
      setPendingStateEntryNode(nodeId ? { entry: stateEntryNumber, nodeId } : undefined);
    },
    [selectStateEntry],
  );
  // A hook run's steps on the graph (opened from a state's History, the timeline or the
  // logs): the way back to the machine graph, with that state's panel open.
  const hookStepsState =
    machineRunId && selectedStateEntry !== undefined
      ? (stateEntry?.state ?? panelState)
      : undefined;
  const backToMachineState = useCallback(
    (state: string) => {
      selectStateEntry(undefined);
      openStateFromPanel(state);
    },
    [openStateFromPanel, selectStateEntry],
  );
  const showMachineGraph = useCallback(() => {
    selectStateEntry(undefined);
    clearGraphSelection();
  }, [clearGraphSelection, selectStateEntry]);
  const openEntryLogs = useCallback(
    (entry: TimelineEntry) => {
      setRunPaneTab("logs");
      if (machineRunId) {
        if (entry.entry !== undefined)
          openStateEntryStep(entry.entry, entry.nodeId, entry.reaction);
      } else if (entry.nodeId) {
        setInspectedNode(entry.nodeId);
      }
    },
    [machineRunId, openStateEntryStep, setRunPaneTab],
  );
  // A log row of another state entry's step opens that state entry and step.
  const openLogNode = useCallback(
    (nodeId: string) => {
      const step = machineRunId && !stateEntryRun ? stateEntryStep(nodeId) : undefined;
      if (step) openStateEntryStep(step.entry, nodeId);
      else setInspectedNode(nodeId);
    },
    [machineRunId, openStateEntryStep, stateEntryRun],
  );
  const decisionsEnabled =
    runActionsEnabled && bottomRightPanel !== null && api.submitDecision !== undefined;
  const refreshWaits = runWaits.refresh;
  // Decision gates: their declarations (the definition's, or the entry hook's work
  // graph for a state entry's steps), and the inspected one's panel.
  const graphDecisionSpecs = useMemo(() => {
    if (stateEntryRun) {
      const work =
        selectedHookRun === undefined && stateEntry
          ? machineSpec?.states[stateEntry.state]?.work
          : undefined;
      return decisionSpecs(
        work ? machineSpec?.work_graphs[work]?.node_waits : undefined,
        `e${stateEntry?.entry}.`,
      );
    }
    return decisionSpecs(workflow?.waitSpecs);
  }, [machineSpec, selectedHookRun, stateEntry, stateEntryRun, workflow?.waitSpecs]);
  const shownRun = stateEntryRun ?? (previewWorkflow ? undefined : run);
  const decisionPanel = useMemo(() => {
    if (!inspectedNode) return undefined;
    const spec = graphDecisionSpecs[inspectedNode];
    const card = shownRun ? waitCards.find((item) => item.nodeId === inspectedNode) : undefined;
    if (!spec && card?.kind !== "decision") return undefined;
    const topology = shownRun?.topology;
    const nodes = new Map(shownRun?.nodes.map((node) => [node.nodeId, node]));
    const runState =
      shownRun && card
        ? decisionRun(
            card,
            card.state === "resolved"
              ? decisionOutcome(
                  spec?.schema ?? card.schema,
                  topology?.graph[inspectedNode]?.children ?? [],
                  (id) => nodes.get(id)?.stepIo,
                )
              : undefined,
          )
        : undefined;
    const names = topology?.displayNames ?? workflow?.displayNames;
    return {
      label: names?.[inspectedNode] || inspectedNode,
      spec,
      card,
      run: runState,
    };
  }, [graphDecisionSpecs, inspectedNode, shownRun, waitCards, workflow?.displayNames]);
  // A machine decision state's panel: its declaration, and its latest card in a run.
  const decisionStatePanel = useMemo(() => {
    if (!panelDecisionState || !panelDecision) return undefined;
    const card = machineDecisionCards?.[panelDecisionState];
    return {
      label: panelDecisionState,
      spec: decisionSpec(panelDecision.wait),
      card,
      run: card ? decisionRun(card, undefined) : undefined,
    };
  }, [machineDecisionCards, panelDecision, panelDecisionState]);
  const shownDecision = nodeInspectorOpen ? decisionPanel : decisionStatePanel;
  const renderPending = useCallback(
    (item: PendingItem) =>
      item.card && item.card.kind === "decision" && displayedRunId ? (
        <DecisionForm
          card={item.card}
          submit={async (outcome, key) => {
            await api.submitDecision!(displayedRunId, item.card!.nodeId, outcome, key);
            refreshWaits();
          }}
        />
      ) : null,
    [api, displayedRunId, refreshWaits],
  );
  const missingFacts: string[] = [];
  if (machineRunId && machineInstance) {
    if (!api.getMachineStateEntryEvents) missingFacts.push("received events");
    if (machineInstance.pending_events === undefined && settled === false)
      missingFacts.push("deferred events");
    if (machineInstance.receipts === undefined) missingFacts.push("send receipts");
  }
  const timelineNote = missingFacts.length
    ? `${sentenceList(missingFacts)} aren't listed for this run.`
    : undefined;
  const stateEntryErrors = [...stateEntryDetails.details.values()].filter((item) => item.error);
  const timelineError =
    machineRead.error || machineHistory.error || stateEntryErrors.length > 0 ? (
      <p role="alert" className="m-2 text-[10px] text-danger">
        {machineRead.error ?? machineHistory.error ?? stateEntryErrors[0].error}{" "}
        <button
          type="button"
          className="underline"
          onClick={() => {
            machineRead.refresh();
            machineHistory.refresh();
            stateEntryDetails.retry();
          }}
        >
          Retry read
        </button>
      </p>
    ) : undefined;
  // The selected entry's reaction runs read so far (newest first), for the selector;
  // a selected run that no page holds yet is still listed.
  const selectedEntryDetail =
    selectedStateEntry === undefined
      ? undefined
      : stateEntryDetails.details.get(selectedStateEntry);
  // The selected entry's exit hook run, from the entry's own record.
  const exitChoice = stateEntry?.exit;
  const reactionChoices: { number: number; outcome?: string | null }[] = [
    ...(selectedReaction !== undefined &&
    !selectedEntryDetail?.reactions?.some((item) => item.number === selectedReaction)
      ? [{ number: selectedReaction, outcome: reactionRun?.outcome }]
      : []),
    ...(selectedEntryDetail?.reactions ?? []),
  ];
  // On both tabs of the run pane: a step entry's Logs action opens the state entry there too.
  const stateEntryNav =
    machineRunId && selectedStateEntry !== undefined ? (
      <nav
        aria-label="Machine state entry"
        className="flex flex-wrap items-center gap-2 border-b border-line px-[9px] py-1.5 font-mono text-[10px] text-secondary"
      >
        <button
          type="button"
          className="cursor-pointer border-0 bg-transparent p-0 text-acid underline underline-offset-2"
          onClick={() => selectStateEntry(undefined)}
        >
          State machine
        </button>
        <span aria-hidden="true">/</span>
        <span className="text-ink">
          Entry {selectedStateEntry}
          {stateEntry && !stateEntryExpired ? ` · ${stateEntry.state}` : ""}
          {stateEntryExpired ? " · expired" : ""}
          {stateEntry?.catalog_revision ? ` · revision ${stateEntry.catalog_revision}` : ""}
        </span>
        {api.retryMachineFromEntry &&
          runActionsEnabled &&
          machineInstance &&
          retriesFromState(machineInstance) &&
          stateEntry &&
          !stateEntryExpired && (
            <button
              type="button"
              className={paneAction}
              // An entry recorded before hosts kept each state's data cannot be retried
              // from; the run's last entry always can (its data is the run's current data).
              disabled={
                (entryRetry?.runId === machineRunId && entryRetry.busy) ||
                (!entryDataRecorded(stateEntry) && stateEntry.entry !== machineInstance.entry)
              }
              title={
                !entryDataRecorded(stateEntry) && stateEntry.entry !== machineInstance.entry
                  ? "This state's data was recorded before retries from a state; retry from the last state"
                  : "Start a new run of this key in this state, with the data it was entered with"
              }
              onClick={() => retryFromEntry(machineRunId, stateEntry.entry)}
            >
              Retry from this state
            </button>
          )}
        {entryRetry?.runId === machineRunId && entryRetry.error && (
          <span role="alert" className="text-danger">
            {entryRetry.error}
          </span>
        )}
        {(reactionChoices.length > 0 || exitChoice || selectedHookRun !== undefined) && (
          // Which of the entry's runs the graph shows: its entry hook, one reaction run
          // or its exit hook.
          <select
            aria-label="Hook run"
            className="rounded border border-line bg-canvas px-1 py-0.5 font-mono text-[10px] text-ink"
            value={selectedHookRun ?? ""}
            onChange={(event) =>
              selectStateEntry(
                selectedStateEntry,
                event.target.value === ""
                  ? undefined
                  : event.target.value === "exit"
                    ? "exit"
                    : Number(event.target.value),
              )
            }
          >
            <option value="">Entry hook</option>
            {reactionChoices.map((choice) => (
              <option key={choice.number} value={choice.number}>
                Reaction {choice.number}
                {choice.outcome ? ` · ${choice.outcome}` : ""}
              </option>
            ))}
            {(exitChoice || selectedExit) && (
              <option value="exit">
                Exit hook
                {(exitChoice ?? reactionRun)?.outcome
                  ? ` · ${(exitChoice ?? reactionRun)!.outcome}`
                  : ""}
              </option>
            )}
          </select>
        )}
        {selectedEntryDetail?.reactionsCursor != null && (
          <button
            type="button"
            className={paneAction}
            onClick={() => void stateEntryDetails.loadMoreReactions(selectedStateEntry)}
          >
            Earlier reaction runs
          </button>
        )}
        <span>steps on the graph</span>
        {!(selectedHookRun === undefined ? stateEntry : reactionRun) && (
          <span role="status">
            Loading{" "}
            {selectedHookRun === undefined
              ? "entry"
              : selectedExit
                ? "exit hook run"
                : "reaction run"}
            …
          </span>
        )}
      </nav>
    ) : undefined;
  // Above the side panel while a hook run's steps are on the graph: back to the machine
  // graph with the state's panel open, and where this step sits in the machine.
  const hookStepsNav =
    hookStepsState !== undefined && selectedStateEntry !== undefined ? (
      <nav
        aria-label="Hook run"
        className="hook-steps-nav grid min-w-0 gap-1.5 border-b border-line bg-panel px-5 py-2.5 font-mono text-[10px] text-secondary"
      >
        <button
          type="button"
          className="flex w-fit cursor-pointer items-center gap-1 border-0 bg-transparent p-0 text-[11px] text-acid hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-acid"
          onClick={() => backToMachineState(hookStepsState)}
        >
          <ArrowLeft aria-hidden="true" className="size-3.5" />
          Back to {hookStepsState}
        </button>
        <ol
          aria-label="Breadcrumb"
          className="m-0 flex min-w-0 list-none flex-wrap items-center gap-x-1.5 p-0 [&_button]:cursor-pointer [&_button]:border-0 [&_button]:bg-transparent [&_button]:p-0 [&_button]:text-secondary [&_button]:underline [&_button]:underline-offset-2 [&_button:hover]:text-ink"
        >
          <li>
            <button type="button" onClick={showMachineGraph}>
              {workflow?.displayName ?? "State machine"}
            </button>
          </li>
          <li aria-hidden="true">›</li>
          <li>
            <button type="button" onClick={() => backToMachineState(hookStepsState)}>
              {hookStepsState} · entry {selectedStateEntry}
            </button>
          </li>
          <li aria-hidden="true">›</li>
          <li>
            {nodeInspectorOpen ? (
              <button type="button" onClick={() => openStateFromPanel(hookStepsState)}>
                {hookRunLabel(selectedHookRun)}
              </button>
            ) : (
              <span className="text-ink" aria-current="page">
                {hookRunLabel(selectedHookRun)}
              </span>
            )}
          </li>
          {nodeInspectorOpen && inspectedNode && (
            <>
              <li aria-hidden="true">›</li>
              <li className="min-w-0 truncate text-ink" aria-current="page">
                {shownTopologyNames?.[inspectedNode] || inspectedNode}
              </li>
            </>
          )}
        </ol>
      </nav>
    ) : undefined;
  const timelineHeader =
    machineRunId && hiddenStateEntries > 0 ? (
      <>
        {hiddenStateEntries > 0 && (
          <div className="px-[9px] py-1.5">
            <button
              type="button"
              className={paneAction}
              onClick={() =>
                setStateEntryCount({
                  runId: machineRunId,
                  count: shownStateEntryCount + TIMELINE_STATE_ENTRIES,
                })
              }
            >
              Show {Math.min(hiddenStateEntries, TIMELINE_STATE_ENTRIES)} earlier entries
            </button>
          </div>
        )}
      </>
    ) : undefined;
  // State entries whose event facts continue past the first page (an empty page may too).
  const moreEvents = shownStateEntries.filter(
    (item) => stateEntryDetails.details.get(item)?.eventsCursor != null,
  );
  // State entries with reaction runs older than those read so far.
  const moreReactions = shownStateEntries.filter(
    (item) => stateEntryDetails.details.get(item)?.reactionsCursor != null,
  );
  const timelineFooter =
    machineRunId &&
    (moreEvents.length > 0 ||
      moreReactions.length > 0 ||
      machineHistory.cursor !== undefined ||
      historyPage?.next_cursor != null) ? (
      <div className="flex flex-wrap gap-3 px-[9px] py-1.5">
        {moreEvents.map((item) => (
          <button
            key={item}
            type="button"
            className={paneAction}
            onClick={() => void stateEntryDetails.loadMoreEvents(item)}
          >
            More events of entry {item}
          </button>
        ))}
        {moreReactions.map((item) => (
          <button
            key={`reactions-${item}`}
            type="button"
            className={paneAction}
            data-more-reactions={item}
            onClick={() => void stateEntryDetails.loadMoreReactions(item)}
          >
            Earlier reaction runs of entry {item}
          </button>
        ))}
        {machineHistory.cursor !== undefined && (
          <button
            type="button"
            className={paneAction}
            onClick={() => machineHistory.setCursor(undefined)}
          >
            First entries
          </button>
        )}
        {historyPage?.next_cursor != null && (
          <button
            type="button"
            className={paneAction}
            onClick={() => machineHistory.setCursor(historyPage.next_cursor!)}
          >
            More entries
          </button>
        )}
      </div>
    ) : undefined;
  const runTimeline = run ? (
    <RunTimeline
      key={displayedRunId}
      entries={filteredEntries}
      pending={pendingItems}
      filter={filterLabel ? { label: filterLabel } : undefined}
      selectedId={chosenEntry?.id}
      onHover={onTimelineHover}
      onSelect={onTimelineSelect}
      onOpenStateEntry={
        machineRunId && api.getMachineStateEntry
          ? (stateEntryNumber: number, reaction?: HookRun) =>
              openStateEntryStep(stateEntryNumber, undefined, reaction)
          : undefined
      }
      onOpenLogs={openEntryLogs}
      renderPending={decisionsEnabled ? renderPending : undefined}
      header={timelineHeader}
      footer={timelineFooter}
      note={timelineNote}
      loading={Boolean(machineRunId) && !machineInstance && !machineRead.error}
      error={timelineError}
    />
  ) : undefined;
  const runLinks = useRunLinks(api, run ? selectedRunId : undefined, {
    live: runLive,
    refreshKey: run?.summary?.revision,
  }).links;
  const relatedRuns = useMemo(
    () => ({
      ...state.runs,
      ...Object.fromEntries((runLinks?.runs ?? []).map((row) => [row.runId, row])),
    }),
    [runLinks, state.runs],
  );
  const catalogWorkflows = state.catalog?.workflows;
  const workflowName = useCallback(
    (id: string) => catalogWorkflows?.find((item) => item.workflowId === id)?.displayName,
    [catalogWorkflows],
  );
  const openRelatedRun = useCallback(
    (runId: string) => {
      const target = relatedRuns[runId]?.workflowId;
      if (!target) return;
      if (onOpenRun) onOpenRun(runId, target);
      else if (target === workflowId) selectWorkflowRun(runId);
    },
    [onOpenRun, selectWorkflowRun, relatedRuns, workflowId],
  );
  const runTree =
    runLinks && displayedRunId && displayedRunId === selectedRunId ? (
      <RunTree
        runId={displayedRunId}
        links={runLinks}
        runs={relatedRuns}
        workflowName={workflowName}
        onOpenRun={openRelatedRun}
      />
    ) : undefined;
  const childRunNodes = useMemo(() => {
    const byNode = childRunsByNode(
      runLinks,
      displayedRunId,
      shownTopology?.graph,
      shownTopology?.nodeTypes,
    );
    if (!Object.keys(byNode).length) return undefined;
    return Object.fromEntries(
      Object.entries(byNode).map(([nodeId, childRunId]) => {
        const summary = relatedRuns[childRunId];
        return [
          nodeId,
          {
            runId: childRunId,
            name: runName(summary, summary ? workflowName(summary.workflowId) : undefined),
            status: summary?.status,
            onOpen: summary ? () => openRelatedRun(childRunId) : undefined,
          },
        ];
      }),
    );
  }, [
    displayedRunId,
    openRelatedRun,
    runLinks,
    shownTopology?.graph,
    shownTopology?.nodeTypes,
    relatedRuns,
    workflowName,
  ]);
  // Picking the shown machine run again returns to its machine graph, out of any hook
  // run's steps or step.
  const pickListedRun = useCallback(
    (runId: string | undefined) => {
      if (runId !== undefined && runId === machineRunId) showMachineGraph();
      selectWorkflowRun(runId);
    },
    [machineRunId, selectWorkflowRun, showMachineGraph],
  );
  const runListPanel = workflowId ? (
    <RunListPanel
      key={workflowId}
      expanded={timelineExpanded}
      workflowId={workflowId}
      runs={state.runs}
      selectedRunId={selectedRunId}
      selectedRunWaitKind={selectedRunWaitKind}
      onSelectRun={pickListedRun}
      onViewAll={openAllRuns}
      onClose={closeAllRuns}
      onCollapse={historical ? () => setRunsCollapsed(true) : undefined}
      currentLabel={currentLabel}
      currentSelected={currentSelected}
      currentRowAction={currentRowAction}
      showCurrentRow={showCurrentRow}
      deployments={deployments}
      timelineView={timelineView}
      onTimelineViewChange={onTimelineViewChange}
      selectedRunSection={runTree}
    />
  ) : undefined;
  const normalRunControls = (historical ? loadedRun : workflow) ? (
    <RunControls
      workflow={!historical ? workflow : undefined}
      run={loadedRun}
      pending={state.action}
      onStart={startWorkflowRun}
      onCancel={cancelRun}
      onSetScheduleEnabled={setScheduleEnabled}
      runActionsEnabled={runActionsEnabled}
      runsPaused={runsPaused}
      inputDraft={!historical ? inputDraft : undefined}
      onEditInput={() => openNode(INPUT_NODE_ID)}
    />
  ) : undefined;
  // Machine-only actions sit beside the normal run controls (Cancel).
  const runControlsPanel =
    machineRunId && normalRunControls ? (
      <div className="flex items-center gap-2 empty:hidden max-[700px]:flex-wrap">
        <MachineRunActions
          api={api}
          runId={machineRunId}
          instance={machineInstance}
          spec={machineSpec}
          enabled={runActionsEnabled}
          onSend={openSend}
          onChanged={() => {
            machineRead.refresh();
            machineHistory.refresh();
          }}
          onRetried={(retried) => selectWorkflowRun(retried)}
        />
        {normalRunControls}
      </div>
    ) : (
      normalRunControls
    );
  // The run list's summary moves with each finished agent step; the snapshot's may lag.
  const headerRunSummary = run?.summary && (state.runs[run.summary.runId] ?? run.summary);
  const headerRunCost = headerRunSummary?.cost;
  // A host that charges for step time answers it with its price; else the summary's.
  const headerStepUsage: RunStepUsage | undefined =
    hostStepUsage && hostStepUsage.runId === displayedRunId
      ? hostStepUsage.usage
      : headerRunSummary?.stepMs
        ? { stepMs: headerRunSummary.stepMs, provisional: false }
        : undefined;
  const rerunOfRunId = run?.summary?.rerunOfRunId;
  const retryLink = machineInstance?.retry_of ?? machineInstance?.retried_by;
  const runSkips = run?.summary?.skips;
  // A step missing from the code's slug map, such as a map item, cannot be a start.
  const rerunSlug = inspectedNode ? workflow?.nodeSlugs[inspectedNode] : undefined;
  const canRerun =
    Boolean(api.startRerun) &&
    runActionsEnabled &&
    run === loadedRun &&
    canRerunRun(run?.summary?.status) &&
    // The operator refuses reruns of state machine runs.
    !machineRunId;
  const liveEventDescriptorKey =
    displayedRunId && inspectedNode ? `${displayedRunId}:${inspectedNode}` : "";
  const workspaceStyle = {
    "--workspace-inspector-width": `${inspectorWidth}px`,
    "--workspace-inspector-column-width": inspectorOpen ? `${inspectorWidth}px` : "0px",
    "--workspace-inspector-divider-width": "0px",
  } as CSSProperties;

  return (
    <section
      className={`avalanche-operator-ui avalanche-workspace flex min-h-0 min-w-0 flex-col ${className}`}
      style={{ height: "100%" }}
    >
      {workflow && showFlowHeader && (!flowNamedByHost || returnTo || headerStepUsage || headerRunCost) && (
        <header className="workspace-flow-header flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1 border-b border-line bg-panel px-4 py-2 font-mono text-xs text-ink">
          {returnTo && (
            <button
              type="button"
              className="workspace-return flex cursor-pointer items-center gap-1 border-0 border-r border-line bg-transparent py-0 pr-3 pl-0 font-mono text-xs text-acid hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-acid"
              onClick={returnTo.onReturn}
            >
              <ArrowLeft aria-hidden="true" className="size-3.5" />
              Back to {returnTo.label}
            </button>
          )}
          {!flowNamedByHost && (
            <>
              <h2 className="m-0 text-xs font-semibold">
                {workflow.displayName || workflow.name}
              </h2>
              <span className="workspace-flow-kind inline-flex items-center gap-1.5 font-medium">
                {capText(
                  <>
                    {machineSpec ? (
                      <RefreshCcwDot
                        aria-hidden="true"
                        className="size-3 shrink-0 text-muted"
                      />
                    ) : (
                      <WorkflowIcon aria-hidden="true" className="size-3 shrink-0 text-muted" />
                    )}
                    {machineSpec ? "State machine" : "Workflow"}
                  </>,
                )}
              </span>
              <span className="text-secondary">
                {machineSpec ? "States and transitions" : "Steps and dependencies"}
              </span>
            </>
          )}
          {headerStepUsage && (
            <span
              className="run-step-time-header ml-auto inline-flex items-center gap-1.5 whitespace-nowrap"
              title={stepUsageTitle(headerStepUsage)}
            >
              <span className="text-secondary">Step time</span>
              <strong className="font-semibold">
                {stepTimeLabel(headerStepUsage.stepMs)}
                {headerStepUsage.costUsd !== undefined && ` · $${headerStepUsage.costUsd}`}
                {headerStepUsage.provisional && "+"}
              </strong>
            </span>
          )}
          {headerRunCost && (
            <span
              className={`run-cost-header ${headerStepUsage ? "" : "ml-auto"} inline-flex items-center gap-1.5 whitespace-nowrap`}
              title={runCostTitle(headerRunCost, headerRunSummary?.childRunCount)}
            >
              <span className="text-secondary">Run cost</span>
              <strong className="font-semibold">{runCostLabel(headerRunCost)}</strong>
            </span>
          )}
        </header>
      )}
      <div
        className={`workflow-workspace relative grid min-h-0 min-w-0 w-full flex-1 overflow-hidden grid-cols-[minmax(0,1fr)_var(--workspace-inspector-divider-width)_var(--workspace-inspector-column-width)] max-[1000px]:grid-cols-[minmax(0,1fr)] ${inspectorOpen ? "with-inspector" : ""}`}
        style={workspaceStyle}
      >
        <section
          ref={setCanvasShell}
          className="canvas-shell relative col-start-1 flex min-h-0 min-w-0 flex-row overflow-hidden bg-canvas-shell"
        >
          {runListPanel && (
            <div
              ref={timelineRef}
              style={
                timelineMaxHeight === undefined ? undefined : { maxHeight: timelineMaxHeight }
              }
              data-runs-folded={runsFolded || undefined}
              className={`workspace-timeline flex min-h-0 flex-col overflow-hidden z-20 ${timelineExpanded ? "relative w-[410px] max-w-full shrink-0 max-[1000px]:absolute max-[1000px]:inset-y-0 max-[1000px]:left-0" : runsFolded ? "absolute top-3.5 left-3.5 max-w-[calc(100%-7rem)]" : "absolute top-3.5 left-3.5 w-[300px] max-w-[calc(100vw-3rem)]"}`}
            >
              {runsFolded ? (
                <button
                  type="button"
                  aria-label="Show runs"
                  aria-expanded={false}
                  title="Show the runs list"
                  onClick={() => setRunsCollapsed(false)}
                  className="runs-chip flex max-w-full min-w-0 cursor-pointer items-center gap-1.5 rounded border border-line bg-overlay-panel px-2.5 py-1.5 font-mono text-[10px] text-ink shadow-[0_6px_20px_var(--color-shadow-2)] hover:bg-hover focus-visible:outline-2 focus-visible:outline-acid"
                >
                  {capText(
                    <>
                      <strong className="flex-none tracking-[0.16em] uppercase">Runs</strong>
                      <span className="min-w-0 truncate text-secondary">
                        · {(selectedRunId && state.runs[selectedRunId]?.label) || selectedRunId}
                      </span>
                      <span aria-hidden="true" className="flex-none text-acid">
                        ▸
                      </span>
                    </>,
                  )}
                </button>
              ) : (
                runListPanel
              )}
            </div>
          )}
          <div
            className={`canvas relative flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden ${run ? "run-canvas bg-run-canvas" : "blueprint-canvas bg-panel"}`}
          >
            {workflow || run ? (
              <>
                <div
                  ref={setGraphShell}
                  className={`run-graph-shell relative min-w-0 flex-1 overflow-hidden ${machineRunId ? "min-h-[300px]" : "min-h-0"}`}
                >
                  <GraphCanvas
                    machine={stateEntryRun || stateEntryExpired ? undefined : machineView}
                    workflow={previewWorkflow ? workflow : !run ? pendingDefinition : undefined}
                    runTopology={
                      stateEntryRun
                        ? stateEntryRun.topology
                        : previewWorkflow || stateEntryExpired
                          ? undefined
                          : run?.topology
                    }
                    runNodes={
                      stateEntryRun
                        ? stateEntryRun.nodes
                        : requestingRun || stateEntryExpired
                          ? undefined
                          : run?.nodes
                    }
                    waits={waitCards}
                    expansions={stateEntryRun ? stateEntryRun.expansions : run?.expansions}
                    runTriggeredBy={previewWorkflow ? undefined : run?.summary?.triggeredBy}
                    inspectionDisabled={requestingRun}
                    evaluations={evaluationState.records}
                    integrationsWorkflow={machineView ? undefined : workflow}
                    selectedNodeId={inspectedNode}
                    onClearNode={clearGraphSelection}
                    onOpenNode={openNode}
                    decisionSpecs={graphDecisionSpecs}
                    onDecide={decisionsEnabled ? openNode : undefined}
                    childRuns={childRunNodes}
                    highlight={graphHighlight}
                    onOpenReusedSource={openReusedSource}
                    bottomRightPanel={
                      bottomRightPanel === undefined ? runControlsPanel : bottomRightPanel
                    }
                    reserve={timelineReserve}
                  />
                  {evaluationState.error && (
                    <p
                      role="alert"
                      className="absolute bottom-4 left-4 z-10 m-0 text-xs text-danger"
                    >
                      {evaluationState.error}
                    </p>
                  )}
                  {historical && !loadedRun && (
                    <div
                      className="absolute right-3 top-3 max-w-[240px] rounded border border-line bg-panel p-3 text-xs text-secondary"
                      role={state.selectedRunStatus === "error" ? "alert" : "status"}
                    >
                      {state.selectedRunStatus === "error" ? (
                        <>
                          <strong className="block text-ink">Run snapshot unavailable</strong>
                          {state.selectedRunError || "The selected run could not be loaded."}
                        </>
                      ) : (
                        "Loading run snapshot"
                      )}
                    </div>
                  )}
                  {requestingRun ? (
                    <div
                      className="pointer-events-none absolute top-[18px] right-[18px] z-[5] max-w-[240px] rounded border border-line bg-panel px-3 py-2.5 text-xs text-secondary shadow-sm max-[700px]:top-auto max-[700px]:bottom-16"
                      role="status"
                      aria-label="Run preparation"
                    >
                      <span className="flex items-center gap-2 font-medium text-ink">
                        <span
                          className="size-3 animate-spin rounded-full border-2 border-line border-t-amber motion-reduce:animate-none"
                          aria-hidden="true"
                        />
                        Requesting run
                      </span>
                      <span className="mt-1 block">
                        Preparing execution. Nodes will become available when ready.
                      </span>
                    </div>
                  ) : run && (runExpired || stateEntryExpired) ? (
                    <div
                      ref={bannerRef}
                      role="status"
                      data-run-history="expired"
                      data-under-panel={bannerClear ? undefined : true}
                      className={`historical-badge${bannerHidden} pointer-events-none absolute top-[18px] right-[18px] z-[5] max-w-[280px] rounded border border-history-line bg-history-surface px-3 py-[9px] text-[9px] text-history-ink shadow-[0_4px_14px_var(--color-shadow-4)] max-[700px]:hidden [&>span]:mb-[3px] [&>span]:block [&>span]:font-mono [&>span]:text-[8px] [&>span]:text-amber [&>span]:uppercase`}
                    >
                      <span>expired</span>
                      {stateEntryExpired && !runExpired
                        ? "This state entry's"
                        : "This run's"}{" "}
                      history and artifacts expired under the run&apos;s retention policy. The
                      run and its label remain.
                    </div>
                  ) : run && (!runLive || rerunOfRunId || runSkips || retryLink) ? (
                    <div
                      ref={bannerRef}
                      data-under-panel={bannerClear ? undefined : true}
                      className={`${bannerHidden} pointer-events-none absolute top-[18px] right-[18px] z-[5] flex flex-col items-end gap-1.5`}
                    >
                      {!runLive &&
                        (flowChanged ? (
                          <div
                            data-run-flow="changed"
                            className="historical-badge rounded border border-history-line bg-history-surface px-3 py-[9px] text-[9px] text-history-ink shadow-[0_4px_14px_var(--color-shadow-4)] max-[700px]:hidden [&>span]:mb-[3px] [&>span]:block [&>span]:font-mono [&>span]:text-[8px] [&>span]:text-amber [&>span]:uppercase"
                          >
                            <span>Flow changed since this run</span>The graph shows the steps as
                            they were at this run.
                          </div>
                        ) : (
                          <div
                            data-run-flow="as-run"
                            className="text-[10px] text-muted max-[700px]:hidden"
                          >
                            The flow as it was at this run
                          </div>
                        ))}
                      {rerunOfRunId && (
                        <button
                          type="button"
                          className="avalanche-cap-center run-rerun-of-header pointer-events-auto max-w-[240px] cursor-pointer truncate rounded border border-history-line bg-history-surface px-3 py-1.5 font-mono text-[9px] text-run-status-reused underline underline-offset-2 shadow-[0_4px_14px_var(--color-shadow-4)] hover:text-ink"
                          title={`Rerun of run ${rerunOfRunId}`}
                          onClick={() => selectWorkflowRun(rerunOfRunId)}
                        >
                          {capText(<>↺ Rerun of run {rerunOfRunId}</>)}
                        </button>
                      )}
                      {machineInstance?.retry_of && (
                        <button
                          type="button"
                          className="avalanche-cap-center run-retry-of-header pointer-events-auto max-w-[240px] cursor-pointer truncate rounded border border-history-line bg-history-surface px-3 py-1.5 font-mono text-[9px] text-run-status-reused underline underline-offset-2 shadow-[0_4px_14px_var(--color-shadow-4)] hover:text-ink"
                          title={`Retry of run ${machineInstance.retry_of.run_id} from its state entry ${machineInstance.retry_of.entry}`}
                          onClick={() => selectWorkflowRun(machineInstance.retry_of!.run_id)}
                        >
                          {capText(
                            <>
                              ↻ Retry of {machineInstance.retry_of.run_id} · entry{" "}
                              {machineInstance.retry_of.entry}
                            </>,
                          )}
                        </button>
                      )}
                      {machineInstance?.retried_by && (
                        <button
                          type="button"
                          className="avalanche-cap-center run-retried-by-header pointer-events-auto max-w-[240px] cursor-pointer truncate rounded border border-history-line bg-history-surface px-3 py-1.5 font-mono text-[9px] text-run-status-reused underline underline-offset-2 shadow-[0_4px_14px_var(--color-shadow-4)] hover:text-ink"
                          title={`Retried from state entry ${machineInstance.retried_by.entry} as run ${machineInstance.retried_by.run_id}`}
                          onClick={() => selectWorkflowRun(machineInstance.retried_by!.run_id)}
                        >
                          {capText(<>↻ Retried as {machineInstance.retried_by.run_id}</>)}
                        </button>
                      )}
                      {runSkips && (
                        <div
                          className="avalanche-cap-center run-skips-header max-w-[240px] truncate rounded border border-history-line bg-history-surface px-3 py-1.5 font-mono text-[9px] text-run-status-skipped shadow-[0_4px_14px_var(--color-shadow-4)]"
                          title={`${runSkips.firstStep}: ${runSkips.firstReason}`}
                        >
                          {capText(<>{runSkipsNote(runSkips)}</>)}
                        </div>
                      )}
                    </div>
                  ) : null}
                </div>
                {run ? (
                  <RunLogPane
                    height={layout.logHeight}
                    expanded={layout.logExpanded}
                    onHeightChange={setLogHeight}
                    onExpandedChange={setLogExpanded}
                    api={stateEntryRun ? api : runApi}
                    run={stateEntryRun ?? run}
                    nodeId={inspectedNode === INPUT_NODE_ID ? undefined : inspectedNode}
                    liveLogs={
                      displayedRunId && !stateEntryRun
                        ? state.liveLogs[displayedRunId]
                        : undefined
                    }
                    onSelectNode={openLogNode}
                    onClearNode={() => setInspectedNode(undefined)}
                    timeline={runTimeline}
                    timelineScope={timelineScope}
                    timelineAll={machineRunId ? "All states" : "All steps"}
                    tab={runPaneTab}
                    onTabChange={setRunPaneTab}
                    context={stateEntryNav}
                  />
                ) : historical ? (
                  <div
                    className="run-log-pane min-h-0 max-h-[75%] shrink-0 border-t border-line bg-panel"
                    role="status"
                    style={{ flexBasis: layout.logExpanded ? layout.logHeight : 35 }}
                  >
                    Loading run logs
                  </div>
                ) : null}
              </>
            ) : (
              <div className="empty-state grid h-full place-content-center text-center text-secondary">
                <h2>No workflows discovered</h2>
                <p>
                  Catalog changes will appear here as the operator scans configured targets.
                </p>
              </div>
            )}
          </div>
        </section>
        {inspectorOpen && (
          <>
            <WorkspaceDivider
              className="workspace-inspector-divider col-start-2 z-[5] w-4 -translate-x-1/2 max-[1000px]:absolute max-[1000px]:inset-y-0 max-[1000px]:right-[calc(var(--workspace-inspector-width)-8px)] max-[1000px]:translate-x-0 max-[1000px]:z-30 max-[700px]:hidden"
              label="Resize Inspector"
              controls={`${workspaceId}-inspector`}
              value={inspectorWidth}
              min={INSPECTOR_MIN_WIDTH}
              max={maximumInspectorWidth()}
              pointerDirection={-1}
              onChange={setInspectorWidth}
            />
            <div
              id={`${workspaceId}-inspector`}
              className={`workspace-inspector-pane col-start-3 grid min-h-0 min-w-0 overflow-hidden bg-panel max-[1000px]:absolute max-[1000px]:inset-y-0 max-[1000px]:right-0 max-[1000px]:z-30 max-[1000px]:w-[var(--workspace-inspector-width)] max-[1000px]:max-w-full max-[700px]:w-full ${hookStepsNav ? "grid-rows-[auto_minmax(0,1fr)]" : ""}`}
            >
              {hookStepsNav}
              {shownDecision && (nodeInspectorOpen || decisionStateOpen) ? (
                <DecisionInspector
                  key={`${displayedRunId}:${inspectedNode ?? panelDecisionState}`}
                  label={shownDecision.label}
                  spec={shownDecision.spec}
                  card={shownDecision.card}
                  run={shownDecision.run}
                  submit={
                    decisionsEnabled &&
                    displayedRunId &&
                    shownDecision.card?.state === "waiting"
                      ? async (outcome, key) => {
                          await api.submitDecision!(
                            displayedRunId,
                            shownDecision.card!.nodeId,
                            outcome,
                            key,
                          );
                          refreshWaits();
                        }
                      : undefined
                  }
                  onClose={nodeInspectorOpen ? closePanel : () => setDecisionState(undefined)}
                />
              ) : nodeInspectorOpen || (!machineRunId && !statePanelOpen) ? (
                <Inspector
                  api={stateEntryRun ? api : runApi}
                  embedded
                  workflow={workflow}
                  run={stateEntryRun ?? run}
                  entry={stateEntryRun ? selectedStateEntry : undefined}
                  nodeId={inspectedNode}
                  evaluationState={evaluationState}
                  liveEvents={state.liveEvents[liveEventDescriptorKey]}
                  liveClassifierEvents={state.liveClassifierEvents[liveEventDescriptorKey]}
                  onClose={closePanel}
                  definitionLabel={definitionLabel}
                  onOpenDefinition={
                    run &&
                    !stateEntryRun &&
                    inspectedNode &&
                    workflow?.nodeIds.includes(inspectedNode)
                      ? openCurrentDefinition
                      : undefined
                  }
                  inputDraft={!historical && runActionsEnabled ? inputDraft : undefined}
                  onRerunFromStep={
                    canRerun && displayedRunId && inspectedNode && rerunSlug
                      ? () =>
                          setRerunStep({
                            // The view can follow a newer run while the dialog is open.
                            runId: displayedRunId,
                            nodeId: inspectedNode,
                            slug: rerunSlug,
                          })
                      : undefined
                  }
                  onOpenReusedSource={openReusedSource}
                />
              ) : sendOpen && machineRunId ? (
                <MachineSendPanel
                  key={machineRunId}
                  api={api}
                  runId={machineRunId}
                  workflow={workflow!}
                  spec={machineSpec!}
                  instance={machineInstance}
                  onClose={() => setSendFor(undefined)}
                  onSent={() => {
                    machineRead.refresh();
                    machineHistory.refresh();
                  }}
                />
              ) : statePanelOpen && panelState !== undefined && workflow && shownMachineSpec ? (
                <MachineStatePanel
                  key={`${decisionScope}\0${panelState}`}
                  api={api}
                  machine={workflow}
                  spec={shownMachineSpec}
                  state={panelState}
                  onOpenWork={openHookWork}
                  onOpenState={openStateFromPanel}
                  onClose={closeStatePanel}
                  run={
                    machineRunId && machineInstance
                      ? {
                          runId: machineRunId,
                          instance: machineInstance,
                          wait: machineWait,
                          history: historyPage?.items ?? EMPTY_TRANSITIONS,
                          live: runLive,
                          refreshKey: `${machineInstance.entry}:${machineInstance.status}:${runRevision}`,
                          facts: !runExpired,
                          reactions: machineReactions && !runExpired,
                          onOpenHookRun: (entry, hook) => {
                            setRunPaneTab("logs");
                            selectStateEntry(entry, hook);
                          },
                        }
                      : undefined
                  }
                />
              ) : null}
            </div>
          </>
        )}
      </div>
      {rerunStep && workflowId && (
        <RerunDialog
          workflowSelector={workflowId}
          sourceRunId={rerunStep.runId}
          stepName={workflow?.displayNames[rerunStep.nodeId] || rerunStep.slug}
          stepSlug={rerunStep.slug}
          deployments={deployments}
          onStart={startRerun}
          onClose={() => setRerunStep(undefined)}
        />
      )}
      {state.workflowReloading && (
        <div
          className="workflow-reload-indicator pointer-events-none fixed inset-x-0 bottom-5 z-50 flex justify-center px-4"
          role="status"
          aria-live="polite"
        >
          <div className="flex items-center gap-2.5 rounded border border-on-notice-line/10 bg-notice-surface px-3.5 py-2.5 text-[11px] font-medium tracking-[-0.01em] text-notice-ink shadow-[0_10px_30px_var(--color-shadow-5)]">
            <span className="relative flex size-2" aria-hidden="true">
              <span className="absolute inline-flex size-full animate-ping rounded-full bg-acid opacity-60 motion-reduce:animate-none" />
              <span className="relative inline-flex size-2 rounded-full bg-acid" />
            </span>
            {workflowReloadDescription}
          </div>
        </div>
      )}
    </section>
  );
}

/** A complete workspace with local or host-controlled run selection. */
export function WorkflowWorkspace({
  api,
  workflowId,
  className,
  onSelectedRunChange,
  runActionsEnabled = true,
  runsPaused,
  showFlowHeader,
  definitionLabel,
  bottomRightPanel,
  loadingFallback,
  definitionRunId,
  currentSteps,
  navigation,
  initialNodeId,
  currentLabel,
  currentSelected,
  currentRowAction,
  showCurrentRow,
  followArrivals = true,
  deployments,
  timelineView,
  onTimelineViewChange,
  layoutStorageKey,
  onOpenRun,
  onOpenWorkflow,
  onOpenIntegrations,
}: WorkflowWorkspaceProps) {
  const { state, startRun, cancelRun, selectRun, setScheduleEnabled } =
    useOperatorProjection(api);
  const [selection, setSelection] = useState<{ workflowId: string; runId?: string }>();
  const selectedRunId = navigation
    ? navigation.selectedRunId
    : selection?.workflowId === workflowId
      ? selection.runId
      : undefined;
  const notifiedRunId = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (notifiedRunId.current === selectedRunId) return;
    notifiedRunId.current = selectedRunId;
    onSelectedRunChange?.(selectedRunId);
  }, [onSelectedRunChange, selectedRunId]);
  const onSelectRun = useCallback(
    (runId: string | undefined) => {
      setSelection({ workflowId, runId });
    },
    [workflowId],
  );
  const workflow = state.catalog?.workflows.find((item) => item.workflowId === workflowId);

  if (!state.catalog) {
    if (loadingFallback !== undefined) return loadingFallback;
    return (
      <section
        className={`avalanche-operator-ui avalanche-workspace grid min-h-[32rem] place-items-center bg-canvas p-6 text-center ${className ?? ""}`}
        style={{ height: "100%" }}
        role="status"
        aria-live="polite"
      >
        <div className="grid justify-items-center gap-4">
          <span className="size-7 animate-spin rounded-full border-2 border-acid border-t-transparent motion-reduce:animate-none" />
          <div>
            <h2 className="text-lg font-semibold tracking-[-0.02em] text-ink">
              Reconnecting...
            </h2>
            <p className="mt-2 text-sm text-muted">
              The workflow service is not available yet.
            </p>
          </div>
        </div>
      </section>
    );
  }
  return (
    <IntegrationsProvider
      api={api}
      catalog={state.catalog}
      accountsEventUlid={state.integrationAccountsEventUlid}
      openIntegrations={onOpenIntegrations}
    >
      <WorkflowWorkspaceSurface
        key={layoutStorageKey}
        layoutStorageKey={layoutStorageKey}
        api={api}
        state={state}
        workflowId={workflowId}
        workflow={workflow}
        selectedRunId={selectedRunId}
        onSelectRun={navigation ? navigation.onSelectRun : onSelectRun}
        initialNodeId={initialNodeId}
        selectRun={selectRun}
        startRun={startRun}
        cancelRun={cancelRun}
        setScheduleEnabled={setScheduleEnabled}
        className={className}
        runActionsEnabled={runActionsEnabled}
        runsPaused={runsPaused}
        showFlowHeader={showFlowHeader}
        definitionLabel={definitionLabel}
        bottomRightPanel={bottomRightPanel}
        definitionRunId={definitionRunId}
        currentSteps={currentSteps}
        currentLabel={currentLabel}
        currentSelected={currentSelected}
        currentRowAction={currentRowAction}
        showCurrentRow={showCurrentRow}
        followArrivals={followArrivals}
        deployments={deployments}
        timelineView={timelineView}
        onTimelineViewChange={onTimelineViewChange}
        onOpenRun={onOpenRun}
        onOpenWorkflow={onOpenWorkflow}
      />
    </IntegrationsProvider>
  );
}

/** Which of a state entry's hook runs a hook run selection names. */
function hookRunLabel(hook: HookRun | undefined): string {
  if (hook === undefined) return "entry hook";
  return hook === "exit" ? "exit hook" : `reaction ${hook}`;
}

/** Whether the host kept the data a state entry was entered with, so it can be retried from. */
function entryDataRecorded(entry: MachineStateEntry): boolean {
  return entry.data !== undefined || entry.data_recorded === true;
}

/** The displayed run's step usage from a host that prices it; read again as its status moves. */
function useHostStepUsage(
  api: OperatorApi,
  runId: string | undefined,
  status: string | undefined,
): { runId: string; usage: RunStepUsage } | undefined {
  const [answer, setAnswer] = useState<{ runId: string; usage: RunStepUsage }>();
  useEffect(() => {
    if (!api.runStepUsage || !runId) return;
    let live = true;
    api.runStepUsage(runId).then(
      (usage) => {
        if (live) setAnswer(usage ? { runId, usage } : undefined);
      },
      () => {
        if (live) setAnswer(undefined); // not allowed or unavailable: no priced line
      },
    );
    return () => {
      live = false;
    };
  }, [api, runId, status]);
  return answer;
}
