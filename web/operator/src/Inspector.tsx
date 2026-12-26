import { capText } from "./capText";
import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { X } from "lucide-react";

import { AgentTraceExplorer, type AgentTraceTurn } from "./AgentTraceExplorer";
import { formatElapsedSeconds } from "./elapsedDuration";
import { useStepElapsedSeconds } from "./useStepElapsedSeconds";
import { parseAgentLiveEvent } from "./agentTrace/common";
import {
  type AgentTraceStep,
  type AgentTraceStepSummary,
  summarizeAgentTraceStep,
} from "./agentTrace/types";
import { turnViewer, viewerFor } from "./agentTrace/viewers";

import type { OperatorApi } from "./api";
import { ClassifierInspector } from "./ClassifierInspector";
import { EvaluationPanel } from "./EvaluationPanel";
import { EvaluationDefinition } from "./EvaluationDefinition";
import { CompositeSummary } from "./CompositeSummary";
import { EMPTY_RUN_EVALUATIONS, type RunEvaluationState } from "./useRunEvaluations";
import { decodeClassifierDeclaration, decodeEvaluationDeclaration } from "./classifier";
import {
  boundDescriptors,
  DESCRIPTOR_PAGE_SIZE,
  DESCRIPTOR_WINDOW_SIZE,
  DETAIL_CACHE_MAX_BYTES,
  type DescriptorPageState,
  measuredByteCost,
  mergeDescriptorPage,
  SCROLL_LOAD_THRESHOLD_PX,
} from "./detailProjection";
import { parseAgentDeclaration, parseAgentFieldSchemas } from "./GraphCanvas";
import {
  DescriptorPageOrder,
  type AgentEventDescriptorMsg,
  type ClassifierEventDescriptorMsg,
  type FlowInfoMsg,
  type NodeSnapshotMsg,
  type RunSnapshotMsg,
} from "./model";
import { AgentRuntimeBadge } from "./AgentRuntimeBadge";
import { declaredModelName } from "./agentRuntime";
import { Markdown } from "./Markdown";
import { PythonSource } from "./PythonSource";
import { InspectorFields, InspectorResources } from "./InspectorDefinition";
import { StepIntegrationsSection } from "./Integrations";
import type { IntegrationDeclaration } from "./integrationAccounts";
import { stepIntegrations, StepIntegrationsProvider } from "./integrationsView";
import { OpenDefinitionButton } from "./OpenDefinitionButton";
import { InitialPromptDialog } from "./InitialPromptDialog";
import { StepRerunActions } from "./RerunDialog";
import { RetainedAgentValue } from "./RetainedAgentValue";
import { isUnknownRecord } from "./guards";
import { StepInterfacePanel } from "./StepInterfacePanel";
import { MapRunIo } from "./MapRunIo";
import { StepRunValues, useStepResult } from "./StepRunValues";
import { decodeStepInterface } from "./stepInterface";
import { skipLabel } from "./skipLabel";
import { stepStatusLabel, WAITING_FOR_PLACE_REASON } from "./waitingSteps";
import { WorkflowInputInspector } from "./WorkflowInputInspector";
import type { InputDraft } from "./useInputDraft";
import { INPUT_NODE_ID } from "./workflowInput";
import { RunDirectorySection } from "./WorkspaceBrowser";
import { agentCouldNotFinish, errorCodeLabel } from "./stepFailure";

interface InspectorProps {
  api: OperatorApi;
  workflow?: FlowInfoMsg;
  run?: RunSnapshotMsg;
  nodeId?: string;
  evaluationState?: RunEvaluationState;
  liveEvents?: AgentEventDescriptorMsg[];
  liveClassifierEvents?: ClassifierEventDescriptorMsg[];
  embedded?: boolean;
  definitionLabel?: string;
  /** Run views only: shows the same node's current definition. */
  onOpenDefinition?: () => void;
  /** Run views only, on a step a rerun can start from. */
  onRerunFromStep?: () => void;
  /** Run views only: opens the run holding a reused step's output. */
  onOpenReusedSource?: (runId: string, nodeId: string) => void;
  /** The workflow's input draft, editable from the input panel. */
  inputDraft?: InputDraft;
  /** The host's update stream is live; its return reads an unanswered input again. */
  streamLive?: boolean;
  /** `run` is this machine state entry's snapshot; step results read through the state entry. */
  entry?: number;
  /** Run views only: steps that could run now but have not started (waitingSteps). */
  waitingNodes?: readonly string[];
  onClose: () => void;
}

// Every node type ends its tabs with "Step interface".
type AgentTab = "trace" | "io" | "evaluations" | "interface";
const AGENT_TABS: readonly AgentTab[] = ["trace", "io", "evaluations", "interface"];
const AGENT_TAB_LABELS: Record<AgentTab, string> = {
  trace: "Trace",
  io: "Run I/O",
  evaluations: "Evaluations",
  interface: "Step interface",
};
type StepTab = "code" | "io" | "interface";
// Code reflects the current deployment, so run views omit it.
const STEP_DEFINITION_TABS: readonly StepTab[] = ["code", "interface"];
const STEP_RUN_TABS: readonly StepTab[] = ["io", "interface"];
const STEP_TAB_LABELS: Record<StepTab, string> = {
  code: "Code",
  io: "Run I/O",
  interface: "Step interface",
};
type AgentDefinitionTab = "agent" | "evals" | "interface";
const AGENT_DEFINITION_TABS: readonly AgentDefinitionTab[] = ["agent", "evals", "interface"];
const AGENT_DEFINITION_TAB_LABELS: Record<AgentDefinitionTab, string> = {
  agent: "Agent definition",
  evals: "Evals",
  interface: "Step interface",
};
type DetailFormat = "json";

interface ScopedResult<T> {
  key: string;
  value: T;
}

type CachedDetail = { body: unknown; step: AgentTraceStep };

interface DetailCacheEntry {
  detail: CachedDetail;
  byteCost: number;
}

type NodeSourceState = {
  api: OperatorApi;
  workflow: FlowInfoMsg;
  key: string;
} & (
  | { status: "loading" }
  | { status: "ready"; sourceCode: string | undefined }
  | { status: "error"; error: string }
);

const DETAIL_CACHE_MAX_ENTRIES = 8;
const NO_INTEGRATIONS: IntegrationDeclaration[] = [];

const EMPTY_EVENTS: AgentEventDescriptorMsg[] = [];
const EMPTY_EVENT_PAGE: DescriptorPageState<AgentEventDescriptorMsg> = {
  records: EMPTY_EVENTS,
  nextPageToken: "",
  nextCursor: "0",
};

function StepDuration({ seconds }: { seconds: number }) {
  return (
    <span className="font-mono text-[9px] text-muted" title={`${seconds.toFixed(1)} seconds`}>
      {formatElapsedSeconds(seconds)}
    </span>
  );
}

function RunningStepDuration({
  startedAt,
  runningElapsedSeconds,
}: {
  startedAt: number;
  runningElapsedSeconds: number;
}) {
  const seconds = useStepElapsedSeconds({ startedAt, running: true, runningElapsedSeconds });
  return <StepDuration seconds={seconds} />;
}

function traceDurationSeconds(durationMs: string) {
  const parsed = Number(durationMs);
  if (!Number.isFinite(parsed) || parsed < 0) {
    throw new Error("Trace duration must be a non-negative number");
  }
  return parsed / 1000;
}

export function Inspector(props: InspectorProps) {
  const { api, workflow, nodeId } = props;
  const runId = props.run?.summary?.runId;
  const revision = props.run?.summary?.revision;
  const view = `${props.run?.operatorInstanceId}/${runId}/${nodeId}`;
  const scope = `${view}/${revision}`;
  const [detail, setDetail] = useState<{
    api: OperatorApi;
    view: string;
    scope: string;
    node?: NodeSnapshotMsg;
    error?: string;
  }>();
  useEffect(() => {
    if (!api.getRunNodeDetails || !runId || !nodeId || nodeId === INPUT_NODE_ID) return;
    const controller = new AbortController();
    void api.getRunNodeDetails(runId, nodeId, controller.signal).then(
      (node) => {
        if (!controller.signal.aborted) setDetail({ api, view, scope, node });
      },
      (error: unknown) => {
        if (!controller.signal.aborted)
          setDetail({
            api,
            view,
            scope,
            error: error instanceof Error ? error.message : "Step details unavailable",
          });
      },
    );
    return () => controller.abort();
  }, [api, runId, nodeId, scope, view]);
  const active = detail?.api === api && detail.scope === scope ? detail : undefined;
  // A newer cut of the same node keeps its details shown until its own land, read
  // through the api that read them: their trace and value tokens are that api's.
  const shown = active ?? (detail?.view === view && detail.node ? detail : undefined);
  const run =
    props.run && shown?.node
      ? {
          ...props.run,
          nodes: props.run.nodes.map((node) => (node.nodeId === nodeId ? shown.node! : node)),
        }
      : props.run;
  const hydrated = { ...props, run, api: shown?.api ?? api };
  const metadata = run
    ? run.topology?.classifierMetadataJson
    : workflow?.classifierMetadataJson;
  const rawDeclaration = run || nodeId === undefined ? undefined : metadata?.[nodeId];
  const parsedDeclaration = useMemo(() => {
    if (rawDeclaration === undefined) return undefined;
    try {
      return { declaration: decodeClassifierDeclaration(rawDeclaration) };
    } catch (error: unknown) {
      return {
        error: error instanceof Error ? error.message : "Classifier declaration unavailable",
      };
    }
  }, [rawDeclaration]);
  if (active?.error) return <div role="alert">{active.error}</div>;
  if (nodeId === INPUT_NODE_ID) {
    return (
      <WorkflowInputInspector
        api={props.api}
        workflow={workflow}
        run={run}
        embedded={props.embedded}
        definitionLabel={props.definitionLabel}
        inputDraft={props.inputDraft}
        streamLive={props.streamLive}
        onClose={props.onClose}
      />
    );
  }
  if (
    nodeId !== undefined &&
    metadata !== undefined &&
    Object.hasOwn(metadata, nodeId) &&
    (run || workflow?.nodeIds.includes(nodeId))
  ) {
    return (
      <ClassifierInspector
        api={hydrated.api}
        nodeId={nodeId}
        workflow={workflow}
        run={run}
        waiting={props.waitingNodes?.includes(nodeId)}
        declaration={parsedDeclaration?.declaration}
        declarationError={parsedDeclaration?.error}
        liveEvents={props.liveClassifierEvents}
        embedded={props.embedded}
        definitionLabel={props.definitionLabel}
        onOpenDefinition={props.onOpenDefinition}
        onRerunFromStep={props.onRerunFromStep}
        onOpenReusedSource={props.onOpenReusedSource}
        onClose={props.onClose}
      />
    );
  }
  return <AgentAndStepInspector {...hydrated} />;
}

function AgentAndStepInspector({
  api,
  workflow,
  run,
  nodeId,
  evaluationState = EMPTY_RUN_EVALUATIONS,
  liveEvents = EMPTY_EVENTS,
  embedded = false,
  definitionLabel = "Current definition",
  onOpenDefinition,
  entry,
  waitingNodes,
  onRerunFromStep,
  onOpenReusedSource,
  onClose,
}: InspectorProps) {
  const [selectedTab, setSelectedTab] = useState<AgentTab>("trace");
  const [selectedStepTab, setSelectedStepTab] = useState<{ scope: string; tab: StepTab }>();
  const [selectedDefinitionTab, setSelectedDefinitionTab] = useState<{
    scope: string;
    tab: AgentDefinitionTab;
  }>();
  const [eventPage, setEventPage] =
    useState<DescriptorPageState<AgentEventDescriptorMsg>>(EMPTY_EVENT_PAGE);
  const [eventPageScope, setEventPageScope] = useState<{ key: string; view: string }>();
  const [pageError, setPageError] = useState<ScopedResult<string>>();
  const [pageLoading, setPageLoading] = useState(false);
  const [following, setFollowing] = useState(true);
  const [cacheVersion, setCacheVersion] = useState(0);
  const [detailErrors, setDetailErrors] = useState<
    Record<string, { error: string; retryable: boolean }>
  >({});
  const [detailLoadingVersion, setDetailLoadingVersion] = useState(0);

  const [nodeSourceState, setNodeSourceState] = useState<NodeSourceState>();
  const detailCache = useRef(new Map<string, DetailCacheEntry>());
  const openTurnDetails = useRef(new Set<string>());
  const traceSummaries = useRef(new Map<string, AgentTraceStepSummary>());
  const detailLoading = useRef(new Set<string>());
  const detailControllers = useRef(new Set<AbortController>());
  const pageController = useRef<AbortController | null>(null);
  const pageRequestInFlight = useRef(false);
  const pageGeneration = useRef(0);
  const detailGeneration = useRef(0);
  // The run node and tab whose trace page is shown, kept while a newer cut of it loads.
  const shownView = useRef<{ selection: string; tab: AgentTab } | undefined>(undefined);
  const staleTrace = useRef(false);
  const shownEvents = useRef<AgentEventDescriptorMsg[]>([]);
  const traceScrollElement = useRef<HTMLDivElement>(null);
  const tabRef = useRef<AgentTab>("trace");
  const tabsId = useId();

  const runNode = run?.nodes.find((item) => item.nodeId === nodeId);
  const callStartId = nodeId === undefined ? undefined : workflow?.callStarts?.[nodeId];
  const callStart = callStartId && run?.nodes.find((item) => item.nodeId === callStartId);
  // A call switched off with when=False reads as skipped, as on the graph.
  const node: NodeSnapshotMsg | undefined =
    runNode && callStart && callStart.status === "skipped"
      ? { ...runNode, status: "skipped", skipReason: callStart.skipReason }
      : runNode;
  const waiting = nodeId !== undefined && Boolean(waitingNodes?.includes(nodeId));
  const runId = run?.summary?.runId;
  const operatorInstanceId = run?.operatorInstanceId ?? "";
  const asOfEventUlid = run?.asOfEventUlid ?? "";
  const eventPageToken = node?.eventPageToken ?? "";
  const hasRunNode = Boolean(run && node);
  const selectionScope = `${operatorInstanceId}\0${runId ?? ""}\0${nodeId ?? ""}`;
  // Definition tabs follow the catalog entry; run tabs follow only the run node.
  const stepTabScope = run
    ? selectionScope
    : `${workflow?.workflowId ?? workflow?.name ?? ""}\0${selectionScope}`;
  const stepTabs = run ? STEP_RUN_TABS : STEP_DEFINITION_TABS;
  const stepTab =
    selectedStepTab?.scope === stepTabScope && stepTabs.includes(selectedStepTab.tab)
      ? selectedStepTab.tab
      : stepTabs[0];
  const definitionTab =
    !run && selectedDefinitionTab?.scope === stepTabScope ? selectedDefinitionTab.tab : "agent";
  const descriptorScope = `${selectionScope}\0${asOfEventUlid}\0${eventPageToken}`;
  const rawStepInterface =
    nodeId === undefined
      ? undefined
      : run
        ? run.topology?.stepInterfaceJson[nodeId]
        : workflow?.stepInterfaceJson[nodeId];
  const stepInterface = useMemo(() => {
    if (rawStepInterface === undefined) return undefined;
    try {
      return { definition: decodeStepInterface(rawStepInterface) };
    } catch (error: unknown) {
      return {
        error: error instanceof Error ? error.message : "Malformed step interface metadata.",
      };
    }
  }, [rawStepInterface]);
  const tab = selectedTab;
  const pageKey = `${descriptorScope}\0${tab}`;
  const eventPageOrder = DescriptorPageOrder.FORWARD;
  const pageView = `${selectionScope}\0${tab}`;
  // The same node at a newer cut keeps its shown trace until the new page lands;
  // only that page's own tokens may page further or load turn details.
  const stalePage = eventPageScope?.key !== pageKey && eventPageScope?.view === pageView;
  staleTrace.current = stalePage;
  const activeEventPage = useMemo(
    () =>
      eventPageScope?.key === pageKey
        ? eventPage
        : stalePage
          ? { ...eventPage, nextPageToken: "", nextCursor: "" }
          : EMPTY_EVENT_PAGE,
    [eventPage, eventPageScope, pageKey, stalePage],
  );
  const currentNodeExists = Boolean(workflow && nodeId && workflow.nodeIds.includes(nodeId));
  const isWorkflowAgentNode = Boolean(
    nodeId && currentNodeExists && workflow?.agentNodeIds.includes(nodeId),
  );
  const isAgentNode = run
    ? run.topology
      ? Object.hasOwn(run.topology.agentFieldSchemasJson, nodeId ?? "")
      : Boolean(node?.trace)
    : isWorkflowAgentNode;
  const stepResult = useStepResult(api, runId, run && !isAgentNode ? node : undefined, entry);
  const isMapParent = Boolean(
    run?.topology && nodeId && Object.hasOwn(run.topology.mapSpecs, nodeId),
  );
  const evaluationRecord =
    run && isAgentNode ? evaluationState.records[nodeId ?? ""] : undefined;
  const rawEvaluationDeclaration = run?.topology?.evaluationMetadataJson[nodeId ?? ""];
  const evaluationDeclaration = useMemo(() => {
    if (rawEvaluationDeclaration === undefined) return undefined;
    try {
      return decodeEvaluationDeclaration(rawEvaluationDeclaration);
    } catch {
      return undefined;
    }
  }, [rawEvaluationDeclaration]);
  const composites =
    evaluationRecord?.status === "completed" ? evaluationRecord.result.composites : undefined;
  const rawAgentDeclaration =
    !run && isWorkflowAgentNode ? workflow?.agentDeclarationsJson[nodeId ?? ""] : undefined;
  const rawHistoricalFieldSchemas = run?.topology?.agentFieldSchemasJson[nodeId ?? ""];
  const workflowDeclaration = useMemo(
    () => parseAgentDeclaration(rawAgentDeclaration),
    [rawAgentDeclaration],
  );
  const runtimeKind = isAgentNode
    ? run
      ? run.topology?.agentRuntimeKinds[nodeId ?? ""]
      : workflowDeclaration?.runtimeKind
    : undefined;
  const historicalFieldSchemas = useMemo(
    () => parseAgentFieldSchemas(rawHistoricalFieldSchemas),
    [rawHistoricalFieldSchemas],
  );
  const sourceWorkflowSelector =
    !run && currentNodeExists && !isAgentNode && stepTab === "code"
      ? workflow?.name
      : undefined;
  const nodeSourceScope =
    sourceWorkflowSelector !== undefined && nodeId !== undefined
      ? `${sourceWorkflowSelector}\0${nodeId}`
      : undefined;
  const activeNodeSource =
    nodeSourceScope !== undefined &&
    nodeSourceState?.key === nodeSourceScope &&
    nodeSourceState.api === api &&
    nodeSourceState.workflow === workflow
      ? nodeSourceState
      : undefined;

  tabRef.current = tab;
  const abortDetailHydration = useCallback(() => {
    detailGeneration.current += 1;
    for (const controller of detailControllers.current) controller.abort();
    detailControllers.current.clear();
    detailLoading.current.clear();
  }, []);

  useEffect(
    () => () => {
      abortDetailHydration();
    },
    [abortDetailHydration],
  );

  useEffect(() => {
    if (
      nodeSourceScope === undefined ||
      sourceWorkflowSelector === undefined ||
      nodeId === undefined ||
      workflow === undefined
    ) {
      setNodeSourceState(undefined);
      return;
    }
    const controller = new AbortController();
    setNodeSourceState({ api, workflow, key: nodeSourceScope, status: "loading" });
    void api
      .getWorkflowNodeSource(sourceWorkflowSelector, nodeId, controller.signal)
      .then((sourceCode) => {
        if (controller.signal.aborted) return;
        setNodeSourceState({
          api,
          workflow,
          key: nodeSourceScope,
          status: "ready",
          sourceCode,
        });
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        setNodeSourceState({
          api,
          workflow,
          key: nodeSourceScope,
          status: "error",
          error: error instanceof Error ? error.message : "Source code unavailable",
        });
      });
    return () => controller.abort();
  }, [api, nodeId, nodeSourceScope, sourceWorkflowSelector, workflow]);

  function closeInspector() {
    abortDetailHydration();
    onClose();
  }

  const panelLayout = embedded
    ? "relative h-full w-full"
    : "fixed right-0 bottom-0 top-[58px] h-auto w-[min(var(--workspace-inspector-width),100vw)] shadow-[-20px_0_50px_var(--color-shadow-0)] max-[700px]:w-screen min-[1001px]:static min-[1001px]:z-auto min-[1001px]:h-full min-[1001px]:w-auto min-[1001px]:shadow-none";

  function cacheKey(format: DetailFormat, token: string) {
    return `${format}\0${token}`;
  }

  const storeCachedDetail = useCallback(
    (key: string, detail: CachedDetail, reportedSize?: string) => {
      const byteCost = measuredByteCost(detail.body, reportedSize);
      if (byteCost > DETAIL_CACHE_MAX_BYTES) return false;
      detailCache.current.delete(key);
      detailCache.current.set(key, { detail, byteCost });
      let cachedBytes = 0;
      for (const entry of detailCache.current.values()) cachedBytes += entry.byteCost;
      while (
        detailCache.current.size > DETAIL_CACHE_MAX_ENTRIES ||
        cachedBytes > DETAIL_CACHE_MAX_BYTES
      ) {
        // Background summaries yield their bodies before any actively inspected turn.
        // If open turns alone fill the budget, the oldest one can be explicitly reloaded.
        let oldest = detailCache.current.entries().next().value;
        for (const entry of detailCache.current.entries()) {
          if (!openTurnDetails.current.has(entry[0])) {
            oldest = entry;
            break;
          }
        }
        if (!oldest) break;
        detailCache.current.delete(oldest[0]);
        cachedBytes -= oldest[1].byteCost;
      }
      setCacheVersion((current) => current + 1);
      return true;
    },
    [],
  );

  const setTurnDetailOpen = useCallback((event: AgentEventDescriptorMsg, open: boolean) => {
    const key = `json\0${event.bodyToken}`;
    if (open) openTurnDetails.current.add(key);
    else openTurnDetails.current.delete(key);
  }, []);

  function loadMoreEvents() {
    if (!activeEventPage.nextPageToken || !nodeId || !runId || pageRequestInFlight.current)
      return;
    pageController.current?.abort();
    const generation = ++pageGeneration.current;
    const controller = new AbortController();
    pageController.current = controller;
    pageRequestInFlight.current = true;
    setPageError(undefined);
    setPageLoading(true);
    void api
      .listAgentEventPage(
        {
          pageToken: activeEventPage.nextPageToken,
          afterEventSequence: activeEventPage.nextCursor,
          beforeEventSequence: "0",
          pageSize: DESCRIPTOR_PAGE_SIZE,
          order: eventPageOrder,
          expectedOperatorInstanceId: operatorInstanceId,
          expectedAsOfEventUlid: asOfEventUlid,
          expectedRunId: runId,
          expectedNodeId: nodeId,
        },
        controller.signal,
      )
      .then((page) => {
        if (controller.signal.aborted || pageGeneration.current !== generation) return;
        setEventPage((current) =>
          mergeDescriptorPage(current, page, (event) => event.eventSequence, "newer"),
        );
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || pageGeneration.current !== generation) return;
        setPageError({
          key: pageKey,
          value: error instanceof Error ? error.message : "Events unavailable",
        });
      })
      .finally(() => {
        if (controller.signal.aborted || pageGeneration.current !== generation) return;
        pageRequestInFlight.current = false;
        setPageLoading(false);
      });
  }

  useEffect(() => {
    pageController.current?.abort();
    pageRequestInFlight.current = false;
    abortDetailHydration();
    pageGeneration.current += 1;
    setPageError(undefined);
    setPageLoading(false);
    setDetailErrors({});
    detailLoading.current.clear();
    // A newer cut of the shown node keeps its page and the turn details read so far.
    if (shownView.current?.selection === selectionScope) return;
    shownView.current = undefined;
    setEventPage(EMPTY_EVENT_PAGE);
    setEventPageScope(undefined);
    setFollowing(true);
    detailCache.current.clear();
    traceSummaries.current.clear();
  }, [abortDetailHydration, api, descriptorScope, selectionScope]);

  useEffect(() => {
    abortDetailHydration();
    setDetailLoadingVersion((current) => current + 1);
  }, [abortDetailHydration, descriptorScope, tab]);

  useEffect(() => {
    pageController.current?.abort();
    pageRequestInFlight.current = false;
    const generation = ++pageGeneration.current;
    const view = { selection: selectionScope, tab };
    if (shownView.current?.selection !== view.selection || shownView.current.tab !== view.tab) {
      shownView.current = undefined;
      setEventPage(EMPTY_EVENT_PAGE);
      setEventPageScope(undefined);
    }
    setPageError(undefined);
    setPageLoading(false);
    if (!isAgentNode || !hasRunNode || !nodeId || !runId || tab !== "trace") return;

    const controller = new AbortController();
    pageController.current = controller;
    if (!eventPageToken) {
      shownView.current = view;
      setEventPage(EMPTY_EVENT_PAGE);
      setEventPageScope({ key: pageKey, view: pageView });
      return () => controller.abort();
    }

    pageRequestInFlight.current = true;
    setPageLoading(true);
    void api
      .listAgentEventPage(
        {
          pageToken: eventPageToken,
          afterEventSequence: "0",
          beforeEventSequence: "0",
          pageSize: DESCRIPTOR_PAGE_SIZE,
          order: eventPageOrder,
          expectedOperatorInstanceId: operatorInstanceId,
          expectedAsOfEventUlid: asOfEventUlid,
          expectedRunId: runId,
          expectedNodeId: nodeId,
        },
        controller.signal,
      )
      .then((page) => {
        if (controller.signal.aborted || pageGeneration.current !== generation) return;
        shownView.current = view;
        setEventPage(page);
        setEventPageScope({ key: pageKey, view: pageView });
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || pageGeneration.current !== generation) return;
        setPageError({
          key: pageKey,
          value: error instanceof Error ? error.message : "Events unavailable",
        });
      })
      .finally(() => {
        if (controller.signal.aborted || pageGeneration.current !== generation) return;
        pageRequestInFlight.current = false;
        setPageLoading(false);
      });
    return () => {
      controller.abort();
      if (pageController.current === controller) pageRequestInFlight.current = false;
    };
  }, [
    api,
    asOfEventUlid,
    descriptorScope,
    eventPageOrder,
    eventPageToken,
    hasRunNode,
    isAgentNode,
    nodeId,
    operatorInstanceId,
    pageKey,
    pageView,
    runId,
    selectionScope,
    tab,
  ]);

  const combinedEvents = useMemo(() => {
    const bySequence = new Map<string, AgentEventDescriptorMsg>();
    const liveSequences = new Set<string>();
    for (const event of activeEventPage.records) bySequence.set(event.eventSequence, event);
    for (const event of liveEvents) {
      bySequence.set(event.eventSequence, event);
      liveSequences.add(event.eventSequence);
    }
    // A kept page keeps the streamed events shown with it; the newer page holds them.
    if (stalePage) {
      for (const event of shownEvents.current) {
        if (!bySequence.has(event.eventSequence)) bySequence.set(event.eventSequence, event);
      }
    }
    return boundDescriptors(bySequence, (event) => event.eventSequence, "newer", liveSequences);
  }, [activeEventPage.records, eventPageOrder, liveEvents, stalePage]);
  shownEvents.current = combinedEvents;

  const turns = useMemo(
    () => combinedEvents.filter((event) => event.agentEventKind === "turn.finished"),
    [combinedEvents],
  );

  const hydrateTraceTurn = useCallback(
    (event: AgentEventDescriptorMsg) => {
      if (tabRef.current !== "trace" || staleTrace.current) return;
      const key = cacheKey("json", event.bodyToken);
      if (detailCache.current.has(key) || detailLoading.current.has(key)) return;
      const generation = detailGeneration.current;
      const controller = new AbortController();
      detailControllers.current.add(controller);
      detailLoading.current.add(key);
      setDetailErrors((current) => {
        if (!(key in current)) return current;
        const next = { ...current };
        delete next[key];
        return next;
      });
      setDetailLoadingVersion((current) => current + 1);
      void api
        .readJsonDetail(event.bodyToken, controller.signal)
        .then((body) => {
          if (
            controller.signal.aborted ||
            detailGeneration.current !== generation ||
            tabRef.current !== "trace"
          )
            return;
          const live = parseAgentLiveEvent(body);
          const step = turnViewer(live).turn(live);
          traceSummaries.current.set(key, summarizeAgentTraceStep(step));
          while (traceSummaries.current.size > DESCRIPTOR_WINDOW_SIZE) {
            const oldest = traceSummaries.current.keys().next().value;
            if (oldest === undefined) break;
            traceSummaries.current.delete(oldest);
          }
          if (!storeCachedDetail(key, { body, step }, event.sizeBytes)) {
            setDetailErrors((current) => ({
              ...current,
              [key]: {
                error: "Turn detail exceeds the browser detail limit.",
                retryable: false,
              },
            }));
          }
        })
        .catch((error: unknown) => {
          if (controller.signal.aborted || detailGeneration.current !== generation) return;
          setDetailErrors((current) => ({
            ...current,
            [key]: {
              error: error instanceof Error ? error.message : "Turn detail unavailable",
              retryable: true,
            },
          }));
        })
        .finally(() => {
          if (controller.signal.aborted || detailGeneration.current !== generation) return;
          detailControllers.current.delete(controller);
          detailLoading.current.delete(key);
          setDetailLoadingVersion((current) => current + 1);
        });
    },
    [api, storeCachedDetail],
  );

  const traceTurnViews = useMemo<AgentTraceTurn[]>(
    () =>
      turns.map((event) => {
        const key = cacheKey("json", event.bodyToken);
        const cached = detailCache.current.get(key)?.detail;
        const summary = traceSummaries.current.get(key);
        const error = detailErrors[key];
        const isLoading = detailLoading.current.has(key);
        return {
          descriptor: event,
          summary: summary
            ? { status: "ready", step: summary }
            : error
              ? { status: "error", error: error.error }
              : isLoading
                ? { status: "loading" }
                : { status: "idle" },
          detail: cached
            ? { status: "ready", step: cached.step }
            : error
              ? { status: "error", ...error }
              : isLoading
                ? { status: "loading" }
                : { status: "idle" },
        };
      }),
    [cacheVersion, detailErrors, detailLoadingVersion, turns],
  );
  const lifecycleEvents = useMemo(
    () => combinedEvents.filter((event) => event.agentEventKind !== "turn.finished"),
    [combinedEvents],
  );
  const integrationDeclarations = useMemo(() => {
    const declared = stepIntegrations(workflow, nodeId);
    return declared && "declarations" in declared ? declared.declarations : NO_INTEGRATIONS;
  }, [nodeId, workflow]);

  useEffect(() => {
    if (tab !== "trace" || !following || !turns.length || !traceScrollElement.current) return;
    traceScrollElement.current.scrollTop = traceScrollElement.current.scrollHeight;
  }, [following, tab, turns.length]);

  if (!nodeId || (!run && !currentNodeExists)) return null;
  const agentRunIo = (target: {
    node: NodeSnapshotMsg | undefined;
    nodeId: string;
    scope: string;
    liveEvents: AgentEventDescriptorMsg[];
  }) => (
    <div className="grid min-w-0 gap-6">
      {(["inputs", "outputs"] as const).map((kind) => (
        <section
          key={kind}
          aria-label={kind === "inputs" ? "Inputs" : "Outputs"}
          className="min-w-0"
        >
          <h3 className="inspector-section-title">
            {kind === "inputs" ? "Inputs" : "Outputs"}
          </h3>
          {runId ? (
            <RetainedAgentValue
              key={`${target.scope}\0${kind}`}
              api={api}
              kind={kind}
              trace={target.node?.trace}
              fields={historicalFieldSchemas?.[kind]}
              schemaUnavailableMessage={`Historical ${kind === "inputs" ? "input" : "output"} schema unavailable for this run.`}
              operatorInstanceId={operatorInstanceId}
              asOfEventUlid={asOfEventUlid}
              runId={runId}
              nodeId={target.nodeId}
              eventPageToken={target.node?.eventPageToken ?? ""}
              liveEvents={target.liveEvents}
              nodeStatus={target.node?.status}
            />
          ) : (
            <InspectorFields
              fields={historicalFieldSchemas?.[kind]}
              unavailableMessage={`Historical ${kind === "inputs" ? "input" : "output"} schema unavailable for this run.`}
            />
          )}
        </section>
      ))}
    </div>
  );
  const activePageError = pageError?.key === pageKey ? pageError.value : undefined;
  const nodeRunning = node?.status === "running" && node.runningElapsedSeconds !== undefined;
  const nodeSeconds =
    node && !nodeRunning && node.startedAt > 0 && node.endedAt >= node.startedAt
      ? node.endedAt - node.startedAt
      : undefined;
  const traceHeader = run && isAgentNode ? node?.trace?.header : undefined;
  const traceViewer = traceHeader ? viewerFor(traceHeader.native.format) : undefined;
  const declaredModels = isUnknownRecord(workflowDeclaration?.model)
    ? workflowDeclaration.model
    : undefined;
  const declaredMainModel = declaredModelName(declaredModels?.main);
  const declaredSubModel = declaredModelName(declaredModels?.sub);
  // A running step counts on the same clock as its graph card.
  const headerSeconds = nodeRunning
    ? undefined
    : traceHeader
      ? traceDurationSeconds(traceHeader.durationMs)
      : nodeSeconds;
  // An agent that couldn't finish its task reads as a warning; other failures as errors.
  const couldNotFinish = agentCouldNotFinish(node);
  const failureTone = couldNotFinish ? "text-amber" : "text-danger";
  const nodeStatusClass =
    node?.status === "success"
      ? "status-success text-success"
      : couldNotFinish
        ? "status-could-not-finish text-amber"
        : node?.status === "failed"
          ? "status-failed text-failed"
          : node?.status === "reused"
            ? "text-run-status-reused"
            : node?.status === "skipped"
              ? "text-run-status-skipped"
              : "text-muted";
  const statusLabel = run && stepStatusLabel(run, nodeId, node?.status, waitingNodes ?? []);
  const nodeName = run
    ? run.topology?.displayNames[nodeId] || node?.name || nodeId
    : workflow?.displayNames[nodeId] || nodeId;
  const definitionUnavailable = !workflow
    ? `${definitionLabel} is unavailable.`
    : !currentNodeExists
      ? `${definitionLabel} no longer exists.`
      : undefined;
  const instructions = workflowDeclaration?.instructions || "No instructions.";
  const stepInterfacePanel = (
    <StepInterfacePanel
      key={selectionScope}
      definition={stepInterface?.definition}
      error={stepInterface?.error}
      historical={Boolean(run)}
    />
  );
  const closeButton = (
    <button
      type="button"
      className="icon-button grid size-[30px] shrink-0 cursor-pointer place-items-center rounded border border-line bg-panel p-0 text-secondary hover:border-secondary hover:bg-panel hover:text-ink focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-acid"
      onClick={closeInspector}
      aria-label="Close"
    >
      <X aria-hidden="true" className="size-4" strokeWidth={1.8} />
    </button>
  );
  const headerActions = (
    <div className="flex shrink-0 self-stretch flex-col items-end justify-between gap-3">
      {closeButton}
    </div>
  );

  return (
    <StepIntegrationsProvider value={integrationDeclarations}>
      <aside
        className={`inspector ${run ? "inspector-run" : "inspector-declaration"} z-30 flex min-h-0 min-w-0 flex-col overflow-hidden border-l border-line bg-panel ${panelLayout}`}
        aria-label={run ? "Run inspector" : "Node declaration"}
      >
        <header className="flex shrink-0 items-start justify-between gap-3 border-b border-line px-5 pt-[19px] pb-3.5">
          <div className="min-w-0 flex-1">
            <span className="eyebrow block font-mono text-[9px] tracking-[.16em] text-acid uppercase">
              {isAgentNode ? "Agent" : "Step"}
              <span aria-hidden="true"> · </span>
              {run ? (
                <>
                  Run <span className="normal-case">{runId}</span>
                </>
              ) : (
                "Current state"
              )}
            </span>
            <div className="mt-1 flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-1">
              <h2 className="m-0 min-w-0 text-lg [overflow-wrap:anywhere]">{nodeName}</h2>
              {statusLabel && (
                <span
                  className={`avalanche-cap-center node-status font-mono text-[8px] uppercase ${nodeStatusClass}`}
                >
                  {capText(<>{statusLabel}</>)}
                </span>
              )}
              {nodeRunning ? (
                <RunningStepDuration
                  startedAt={node.startedAt}
                  runningElapsedSeconds={node.runningElapsedSeconds ?? 0}
                />
              ) : (
                headerSeconds !== undefined && <StepDuration seconds={headerSeconds} />
              )}
            </div>
            {node?.attempt !== undefined && node.attempt > 1 && (
              <p
                aria-label="Execution attempts"
                className="mt-1 text-xs text-secondary [overflow-wrap:anywhere]"
              >
                Attempt {node.attempt}
                {node.maxAttempts ? ` of ${node.maxAttempts}` : ""}
                {node.lastAttemptError && ` · previous: ${node.lastAttemptError}`}
              </p>
            )}
            <AgentRuntimeBadge
              kind={runtimeKind}
              model={run ? run.topology?.agentModels?.[nodeId ?? ""] : declaredMainModel}
            />
            {composites && (
              <CompositeSummary
                composites={composites}
                className="mt-1 block min-w-0 text-left font-mono text-[10px] [overflow-wrap:anywhere]"
              />
            )}
            {run && traceHeader && traceViewer && (
              <div className="mt-2 grid min-w-0 gap-0.5 font-mono text-[8px] leading-[1.5]">
                {traceViewer.headerLines(traceHeader).map((line, index) => (
                  <p
                    key={index}
                    className={`m-0 whitespace-normal [overflow-wrap:anywhere] ${line.muted ? "text-muted" : "text-secondary"}`}
                  >
                    {line.label && (
                      <span className="mr-1.5 text-muted uppercase">{line.label}</span>
                    )}
                    {line.text}
                  </p>
                ))}
              </div>
            )}
            {node?.status === "failed" && node.errorCode && (
              <p
                className={`node-error-code mt-2 mb-0 text-[9px] font-semibold uppercase ${failureTone}`}
              >
                {errorCodeLabel(node.errorCode)}
              </p>
            )}
            {node?.error && (
              <p
                className={`mt-2 mb-0 line-clamp-3 text-[9px] [overflow-wrap:anywhere] ${failureTone}`}
                title={node.error}
              >
                {node.error}
              </p>
            )}
            {node?.status === "skipped" && node.skipReason && (
              <p
                className="node-skip-reason mt-2 mb-0 line-clamp-3 text-[9px] text-run-status-skipped [overflow-wrap:anywhere]"
                title={node.skipReason}
              >
                {skipLabel(node.skipReason)}
              </p>
            )}
            {isAgentNode && waiting && (
              <p className="mt-2 mb-0 text-[11px] text-secondary" role="status">
                {WAITING_FOR_PLACE_REASON}
              </p>
            )}
            {run && onOpenDefinition && (
              <OpenDefinitionButton
                definitionLabel={definitionLabel}
                onOpenDefinition={onOpenDefinition}
              />
            )}
            {run && (
              <StepRerunActions
                node={node}
                onRerunFromStep={onRerunFromStep}
                onOpenReusedSource={onOpenReusedSource}
              />
            )}
          </div>
          {headerActions}
        </header>
        <StepIntegrationsSection error={node?.status === "failed" ? node.error : undefined} />
        {run && runId ? (
          <RunDirectorySection
            api={api}
            runId={runId}
            revision={run.summary?.revision}
            nodeId={nodeId}
          />
        ) : null}
        {isAgentNode ? (
          run ? (
            <>
              <div
                className="inspector-tabs flex shrink-0 overflow-x-auto border-b border-line px-2.5"
                role="tablist"
                aria-label="Run agent detail views"
              >
                {AGENT_TABS.map((item) => (
                  <button
                    type="button"
                    role="tab"
                    id={`${tabsId}-${item}`}
                    aria-controls={`${tabsId}-panel`}
                    aria-selected={tab === item}
                    tabIndex={tab === item ? 0 : -1}
                    key={item}
                    className={`flex-[1_0_auto] cursor-pointer border-0 border-b-2 bg-transparent px-[9px] pt-[11px] pb-[9px] font-mono text-[9px] uppercase focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-acid ${tab === item ? "active border-acid text-acid" : "border-transparent text-muted"}`}
                    onClick={() => setSelectedTab(item)}
                    onKeyDown={(event) => {
                      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key))
                        return;
                      event.preventDefault();
                      const index = AGENT_TABS.indexOf(item);
                      const next =
                        AGENT_TABS[
                          event.key === "Home"
                            ? 0
                            : event.key === "End"
                              ? AGENT_TABS.length - 1
                              : (index +
                                  (event.key === "ArrowRight" ? 1 : -1) +
                                  AGENT_TABS.length) %
                                AGENT_TABS.length
                        ];
                      setSelectedTab(next);
                      document.getElementById(`${tabsId}-${next}`)?.focus();
                    }}
                  >
                    {AGENT_TAB_LABELS[item]}
                  </button>
                ))}
              </div>
              <div
                className={`inspector-body inspector-body-full min-h-0 min-w-0 flex-1 ${tab === "trace" ? "overflow-hidden [&_h3]:text-[10px] [&_h3]:tracking-[.08em] [&_h3]:text-secondary [&_h3]:uppercase" : "overflow-auto px-5 pt-[18px] pb-[30px] [scrollbar-gutter:stable]"}`}
                role="tabpanel"
                id={`${tabsId}-panel`}
                aria-labelledby={`${tabsId}-${tab}`}
              >
                {runId && nodeId && (
                  <div hidden={tab !== "evaluations"}>
                    <EvaluationPanel
                      key={selectionScope}
                      record={evaluationRecord}
                      declaration={evaluationDeclaration}
                      loading={evaluationState.loading}
                      error={evaluationState.error}
                      onOpenTrace={() => {
                        setSelectedTab("trace");
                        document.getElementById(`${tabsId}-trace`)?.focus();
                      }}
                    />
                  </div>
                )}
                {tab === "evaluations" ? null : tab === "interface" ? (
                  stepInterfacePanel
                ) : tab === "io" ? (
                  run && nodeId && isMapParent ? (
                    <MapRunIo
                      run={run}
                      parentId={nodeId}
                      waitingNodes={waitingNodes}
                      api={api}
                      renderItem={(item) =>
                        agentRunIo({
                          node: item,
                          nodeId: item.nodeId,
                          scope: `${descriptorScope}\0${item.nodeId}`,
                          liveEvents: EMPTY_EVENTS,
                        })
                      }
                    />
                  ) : (
                    agentRunIo({ node, nodeId, scope: descriptorScope, liveEvents })
                  )
                ) : node?.trace ? (
                  <AgentTraceExplorer
                    key={descriptorScope}
                    scopeKey={descriptorScope}
                    turns={traceTurnViews}
                    lifecycleEvents={lifecycleEvents}
                    running={node.status === "running"}
                    loading={pageLoading}
                    error={activePageError}
                    hasMore={Boolean(activeEventPage.nextPageToken)}
                    scrollRef={traceScrollElement}
                    onLoadTurn={hydrateTraceTurn}
                    onTurnDetailOpenChange={setTurnDetailOpen}
                    onLoadMore={loadMoreEvents}
                    actions={
                      runId ? (
                        <InitialPromptDialog
                          api={api}
                          operatorInstanceId={operatorInstanceId}
                          asOfEventUlid={asOfEventUlid}
                          runId={runId}
                          nodeId={nodeId}
                          eventPageToken={eventPageToken}
                          liveEvents={liveEvents}
                        />
                      ) : undefined
                    }
                    onScroll={(element) => {
                      const distanceFromBottom =
                        element.scrollHeight - element.scrollTop - element.clientHeight;
                      if (distanceFromBottom > SCROLL_LOAD_THRESHOLD_PX) setFollowing(false);
                      if (
                        distanceFromBottom <= SCROLL_LOAD_THRESHOLD_PX &&
                        activeEventPage.nextPageToken
                      )
                        loadMoreEvents();
                    }}
                  />
                ) : (
                  <section
                    aria-label="Agent trace"
                    className="inspector-panel h-full min-w-0 overflow-auto px-5 pt-[18px] pb-[30px]"
                  >
                    <p className="text-[11px] text-muted">
                      {/* A host without a live trace for this run fills it when the step ends. */}
                      {node?.status === "running"
                        ? "Live trace isn't available for this run; events appear when the step ends."
                        : node
                          ? "No structured agent trace is available for this node."
                          : "This node has no execution data yet."}
                    </p>
                  </section>
                )}
              </div>
            </>
          ) : (
            <>
              <div
                className="inspector-tabs flex shrink-0 overflow-x-auto border-b border-line px-2.5"
                role="tablist"
                aria-label="Agent definition views"
              >
                {AGENT_DEFINITION_TABS.map((item) => (
                  <button
                    key={item}
                    type="button"
                    role="tab"
                    id={`${tabsId}-definition-${item}`}
                    aria-controls={`${tabsId}-definition-panel`}
                    aria-selected={definitionTab === item}
                    tabIndex={definitionTab === item ? 0 : -1}
                    className={`flex-[1_0_auto] cursor-pointer border-0 border-b-2 bg-transparent px-[9px] pt-[11px] pb-[9px] font-mono text-[9px] uppercase focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-acid ${definitionTab === item ? "active border-acid text-acid" : "border-transparent text-muted"}`}
                    onClick={() => setSelectedDefinitionTab({ scope: stepTabScope, tab: item })}
                    onKeyDown={(event) => {
                      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key))
                        return;
                      event.preventDefault();
                      const index = AGENT_DEFINITION_TABS.indexOf(item);
                      const next =
                        AGENT_DEFINITION_TABS[
                          event.key === "Home"
                            ? 0
                            : event.key === "End"
                              ? AGENT_DEFINITION_TABS.length - 1
                              : (index +
                                  (event.key === "ArrowRight" ? 1 : -1) +
                                  AGENT_DEFINITION_TABS.length) %
                                AGENT_DEFINITION_TABS.length
                        ];
                      setSelectedDefinitionTab({ scope: stepTabScope, tab: next });
                      document.getElementById(`${tabsId}-definition-${next}`)?.focus();
                    }}
                  >
                    {AGENT_DEFINITION_TAB_LABELS[item]}
                  </button>
                ))}
              </div>
              <div
                key={`${stepTabScope}\0${definitionTab}`}
                className="inspector-definition inspector-body inspector-body-full min-h-0 min-w-0 flex-1 overflow-auto px-5 pt-[18px] pb-[30px] [scrollbar-gutter:stable]"
                role="tabpanel"
                id={`${tabsId}-definition-panel`}
                aria-labelledby={`${tabsId}-definition-${definitionTab}`}
              >
                <div className="grid min-w-0 gap-6">
                  {definitionTab === "interface" ? (
                    stepInterfacePanel
                  ) : definitionUnavailable ? (
                    <p className="text-[11px] text-muted">{definitionUnavailable}</p>
                  ) : definitionTab === "evals" ? (
                    workflow?.evaluationMetadataJson[nodeId] === undefined ? (
                      <p role="status" className="text-[11px] text-muted">
                        No evaluations are configured for this agent.
                      </p>
                    ) : (
                      <EvaluationDefinition
                        key={selectionScope}
                        raw={workflow.evaluationMetadataJson[nodeId]}
                      />
                    )
                  ) : workflowDeclaration ? (
                    <>
                      <section>
                        <h3 className="inspector-section-title">Instructions</h3>
                        <Markdown className="instructions text-xs leading-[1.65] whitespace-normal text-secondary [&>:first-child]:mt-0 [&>:last-child]:mb-0">
                          {instructions}
                        </Markdown>
                      </section>
                      <section aria-label="Inputs and outputs" className="min-w-0">
                        <h3 className="inspector-section-title">Inputs & outputs</h3>
                        <div className="grid min-w-0 gap-5">
                          {(["inputs", "outputs"] as const).map((kind) => (
                            <section
                              key={kind}
                              aria-label={kind === "inputs" ? "Inputs" : "Outputs"}
                              className="min-w-0"
                            >
                              <h4 className="m-0 mb-2 font-mono text-[9px] tracking-[.08em] text-muted uppercase">
                                {kind === "inputs" ? "Inputs" : "Outputs"}
                              </h4>
                              <InspectorFields fields={workflowDeclaration[kind]} />
                            </section>
                          ))}
                        </div>
                      </section>
                      {(declaredMainModel || declaredSubModel) && (
                        <section aria-label="Models">
                          <h3 className="inspector-section-title">Models</h3>
                          <div className="grid min-w-0 gap-3">
                            {(
                              [
                                ["Main", declaredMainModel],
                                ["Sub", declaredSubModel],
                              ] as const
                            ).flatMap(([label, model]) =>
                              model
                                ? [
                                    <div className="min-w-0" key={label}>
                                      <span className="block font-mono text-[8px] text-muted uppercase">
                                        {label}
                                      </span>
                                      <strong className="mt-0.5 block text-[10px] text-ink [overflow-wrap:anywhere]">
                                        {model}
                                      </strong>
                                    </div>,
                                  ]
                                : [],
                            )}
                          </div>
                        </section>
                      )}
                      <InspectorResources
                        key={`${selectionScope}\0${workflow?.workflowId}`}
                        declaration={workflowDeclaration}
                      />
                    </>
                  ) : (
                    <p className="text-[11px] text-muted">
                      This node has no agent declaration metadata.
                    </p>
                  )}
                </div>
              </div>
            </>
          )
        ) : (
          <>
            <div
              className="inspector-tabs flex shrink-0 border-b border-line px-2.5"
              role="tablist"
              aria-label={run ? "Run step views" : "Workflow step views"}
            >
              {stepTabs.map((item) => (
                <button
                  key={item}
                  type="button"
                  role="tab"
                  id={`${tabsId}-${item}`}
                  aria-controls={`${tabsId}-step-panel`}
                  aria-selected={stepTab === item}
                  tabIndex={stepTab === item ? 0 : -1}
                  className={`flex-1 cursor-pointer border-0 border-b-2 bg-transparent px-[9px] pt-[11px] pb-[9px] font-mono text-[9px] uppercase focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-acid ${stepTab === item ? "border-acid text-acid" : "border-transparent text-muted"}`}
                  onClick={() => setSelectedStepTab({ scope: stepTabScope, tab: item })}
                  onKeyDown={(event) => {
                    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
                    event.preventDefault();
                    const index = stepTabs.indexOf(item);
                    const next =
                      stepTabs[
                        event.key === "Home"
                          ? 0
                          : event.key === "End"
                            ? stepTabs.length - 1
                            : (index +
                                (event.key === "ArrowRight" ? 1 : -1) +
                                stepTabs.length) %
                              stepTabs.length
                      ];
                    setSelectedStepTab({ scope: stepTabScope, tab: next });
                    document.getElementById(`${tabsId}-${next}`)?.focus();
                  }}
                >
                  {STEP_TAB_LABELS[item]}
                </button>
              ))}
            </div>
            <div
              className={`inspector-body inspector-body-full min-h-0 min-w-0 flex-1 ${stepTab === "code" ? "overflow-hidden bg-canvas" : "overflow-auto p-5 [scrollbar-gutter:stable]"}`}
              role="tabpanel"
              id={`${tabsId}-step-panel`}
              aria-labelledby={`${tabsId}-${stepTab}`}
            >
              {stepTab === "interface" ? (
                stepInterfacePanel
              ) : stepTab === "io" ? (
                run && nodeId && isMapParent ? (
                  <MapRunIo
                    run={run}
                    parentId={nodeId}
                    waitingNodes={waitingNodes}
                    api={api}
                    renderItem={(item) => (
                      <MapItemStepValues
                        key={item.nodeId}
                        api={api}
                        runId={runId}
                        item={item}
                        entry={entry}
                      />
                    )}
                  />
                ) : (
                  <StepRunValues api={api} node={node} result={stepResult} waiting={waiting} />
                )
              ) : definitionUnavailable ? (
                <p className="px-5 text-[11px] text-muted">{definitionUnavailable}</p>
              ) : activeNodeSource?.status === "ready" ? (
                activeNodeSource.sourceCode !== undefined ? (
                  <PythonSource source={activeNodeSource.sourceCode} />
                ) : (
                  <p className="px-5 text-[11px] text-muted">
                    Source code is unavailable for this node.
                  </p>
                )
              ) : activeNodeSource?.status === "error" ? (
                <p className="px-5 text-[11px] text-muted" role="alert">
                  Source code is unavailable: {activeNodeSource.error}
                </p>
              ) : (
                <p className="px-5 text-[11px] text-muted" role="status">
                  Loading source code…
                </p>
              )}
            </div>
          </>
        )}
      </aside>
    </StepIntegrationsProvider>
  );
}

/** One map item's step I/O, with its own accepted result. */
function MapItemStepValues({
  api,
  runId,
  item,
  entry,
}: {
  api: OperatorApi;
  runId: string | undefined;
  item: NodeSnapshotMsg;
  entry?: number;
}) {
  const result = useStepResult(api, runId, item, entry);
  return <StepRunValues api={api} node={item} result={result} />;
}
