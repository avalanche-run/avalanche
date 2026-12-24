import type { WorkspaceFileEntry, WorkspaceVersion } from "./WorkspaceBrowser";
import { GrpcWebFetchTransport } from "@protobuf-ts/grpcweb-transport";
import { base64decode } from "@protobuf-ts/runtime";
import { RpcError } from "@protobuf-ts/runtime-rpc";

import {
  AgentEventKindV2,
  AgentTraceStatusV2,
  PageOrderV2,
  RunSnapshotV2 as RunSnapshotV2Message,
  RerunRefusalV2,
  RunRerunModeV2,
  StartRunTriggerV2,
} from "./generated/operator";
import { runKeyLabel } from "./runKey";
import { DescriptorPageOrder, TRIGGER_KINDS, type TriggerKind } from "./model";
import { mapEvaluationRecord, type EvaluationRecord } from "./evaluations";
import { parseTraceHeaderNative } from "./agentTrace/common";
import { mapFramePreview, type FramePreview, type FrameRef } from "./framePreview";
import { mapStepIo, parseRunResultDocument, type RunResultTarget } from "./stepIo";

import { isUnknownRecord } from "./guards";
import { callStarts } from "./callNodes";
import {
  parseIntegrationLogin,
  parseIntegrationStatus,
  parseIntegrationList,
  type IntegrationCredential,
  type IntegrationList,
  type IntegrationLogin,
  type IntegrationLoginClient,
  type IntegrationStatus,
} from "./integrationAccounts";
import {
  cloudAccountFrom,
  cloudDeployFrom,
  cloudDeploymentFrom,
  cloudDeployPreviewFrom,
  cloudSignInFrom,
  type CloudAccount,
  type CloudDeploy,
  type CloudDeployment,
  type CloudDeployPreview,
  type CloudLink,
  type CloudProject,
  type CloudSignIn,
} from "./cloudAccount";
import { parseJsonValue, parseNullableSchema } from "./stepInterface";
import { type RerunRequest, RerunRefusedError } from "./rerun";
import type { MachineDecisionCard, WaitCard } from "./RunWaitPanel";

import {
  OperatorServiceV2Client,
  type IOperatorServiceV2Client,
} from "./generated/operator.client";
import type {
  ActivityDetailRefV2,
  ContinuationRefV2,
  FileAttachmentV2,
  FlowInfoV2,
  FlowListV2,
  LifecycleCursorV2,
  NodeSnapshotV2,
  ProjectSummaryCursorV2,
  RunActivityDescriptorV2,
  RunSnapshotV2,
  RunStatusEnvelopeV2,
  RunSummaryPageV2,
  RunSummaryV2,
  ScopeReferenceV2,
  TokenUsageV2,
  TraceDescriptorV2,
  TraceHeaderV2,
} from "./generated/operator";
import type {
  AgentEventDescriptorMsg,
  AgentEventKind,
  AgentTraceStatus,
  CatalogSnapshotMsg,
  ClassifierAnswerSummary,
  ClassifierEventDescriptorMsg,
  FlowInfoMsg,
  InputFileAttachment,
  InputFileTarget,
  ListAgentEventsRequest,
  ListClassifierEventsRequest,
  ListLogsRequest,
  LogRecordDescriptorMsg,
  NodeSnapshotMsg,
  OperatorUpdate,
  OperatorUpdateEnvelope,
  RunInputMsg,
  RunSnapshotMsg,
  RunSummaryMsg,
  StagedInputFile,
  TerminalSealMsg,
  TokenUsageMsg,
  TraceDescriptorMsg,
  TraceHeaderMsg,
} from "./model";

const TRACE_STATUSES: Partial<Record<AgentTraceStatusV2, AgentTraceStatus>> = {
  [AgentTraceStatusV2.SUCCEEDED]: "succeeded",
  [AgentTraceStatusV2.FAILED]: "failed",
  [AgentTraceStatusV2.CANCELLED]: "cancelled",
};

const AGENT_EVENT_KINDS: Partial<Record<AgentEventKindV2, AgentEventKind>> = {
  [AgentEventKindV2.NATIVE]: "native",
  [AgentEventKindV2.RUN_STARTED]: "run.started",
  [AgentEventKindV2.PROMPT_SENT]: "prompt.sent",
  [AgentEventKindV2.TURN_FINISHED]: "turn.finished",
  [AgentEventKindV2.TOOL_STARTED]: "tool.started",
  [AgentEventKindV2.TOOL_FINISHED]: "tool.finished",
};

function mapTokenUsage(usage: TokenUsageV2): TokenUsageMsg {
  const mapped: TokenUsageMsg = {
    inputTokens: usage.inputTokens,
    outputTokens: usage.outputTokens,
  };
  if (usage.cacheReadInputTokens !== undefined) {
    mapped.cacheReadInputTokens = usage.cacheReadInputTokens;
  }
  if (usage.cacheCreationInputTokens !== undefined) {
    mapped.cacheCreationInputTokens = usage.cacheCreationInputTokens;
  }
  if (usage.costUsd !== undefined) mapped.costUsd = usage.costUsd;
  return mapped;
}

function mapTraceHeader(header: TraceHeaderV2): TraceHeaderMsg {
  const status = TRACE_STATUSES[header.status];
  if (!status) throw new Error(`Unsupported agent trace status ${header.status}`);
  // The runtime-specific part names the trace format; the wire's copy must agree.
  const native = parseTraceHeaderNative(JSON.parse(header.nativeJson));
  if (native.format !== header.traceFormat) {
    throw new Error(
      `Agent trace header part ${native.format} does not match trace format ${header.traceFormat}`,
    );
  }
  const mapped: TraceHeaderMsg = {
    status,
    durationMs: header.durationMs,
    turnCount: header.turnCount,
    toolCallCount: header.toolCallCount,
    native,
  };
  if (header.model !== undefined) mapped.model = header.model;
  if (header.usage) mapped.usage = mapTokenUsage(header.usage);
  if (header.externalRunId !== undefined) mapped.externalRunId = header.externalRunId;
  if (header.stopReason !== undefined) mapped.stopReason = header.stopReason;
  return mapped;
}

const RERUN_REFUSAL_TRAILER = "rerun-refusal-bin";
const MAX_BASELINE_PAGES = 100;
const MAX_BASELINE_SUMMARIES = 10_000;
const MAX_BASELINE_BYTES = 8 * 1024 * 1024;
const MAX_CATALOG_PAGES = 100;
const EVENT_ULID_PATTERN = /^[0-7][0-9A-HJKMNP-TV-Z]{25}$/;

export interface StructuralBaseline {
  catalog: CatalogSnapshotMsg;
  asOfEventUlid: string;
  runs: RunSummaryMsg[];
}

export interface LogPageRequest extends ListLogsRequest {
  expectedOperatorInstanceId: string;
  expectedAsOfEventUlid: string;
}

export interface AgentEventPageRequest extends ListAgentEventsRequest {
  expectedOperatorInstanceId: string;
  expectedAsOfEventUlid: string;
  expectedRunId: string;
  expectedNodeId: string;
}

export interface ClassifierEventPageRequest extends ListClassifierEventsRequest {
  expectedOperatorInstanceId: string;
  expectedAsOfEventUlid: string;
  expectedRunId: string;
  expectedNodeId: string;
}

export interface LogDescriptorPage {
  operatorInstanceId: string;
  asOfEventUlid: string;
  records: LogRecordDescriptorMsg[];
  nextPageToken: string;
  nextCursor: string;
}

export interface AgentEventDescriptorPage {
  operatorInstanceId: string;
  asOfEventUlid: string;
  runId: string;
  nodeId: string;
  records: AgentEventDescriptorMsg[];
  nextPageToken: string;
  nextCursor: string;
}

export interface ClassifierEventDescriptorPage {
  operatorInstanceId: string;
  asOfEventUlid: string;
  runId: string;
  nodeId: string;
  records: ClassifierEventDescriptorMsg[];
  nextPageToken: string;
  nextCursor: string;
}

import type {
  JsonValue,
  MachineSpec,
  MachineEventReceipt,
  MachineInstance,
  MachinePage,
  MachinePageRequest,
  MachineReactionRun,
  MachineReactionRunDetail,
  MachineTransition,
  MachineStateEntry,
  MachineStateEntryEvent,
} from "./machine";

/** Rows a frame preview asks for: the most any host serves. */
const FRAME_PREVIEW_ROWS = 50;

/** One parent-to-child edge: `nodeId` is the parent's start node that created or attached to the child. */
export interface RunLink {
  parentRunId: string;
  nodeId: string;
  childRunId: string;
  /** False when the parent attached to an existing keyed run it did not create. */
  created: boolean;
}

export interface RunLinks {
  parents: RunLink[];
  children: RunLink[];
  /** Optional bounded summaries for linked runs outside the baseline list. */
  runs?: RunSummaryMsg[];
}

function mapRunLinks(value: unknown): RunLinks {
  const links = (items: unknown): RunLink[] => {
    if (!Array.isArray(items)) throw new Error("Invalid run links");
    return items.map((item: unknown) => {
      if (
        !isUnknownRecord(item) ||
        typeof item.parent_run_id !== "string" ||
        typeof item.node_id !== "string" ||
        typeof item.child_run_id !== "string" ||
        typeof item.created !== "boolean"
      )
        throw new Error("Invalid run link");
      return {
        parentRunId: item.parent_run_id,
        nodeId: item.node_id,
        childRunId: item.child_run_id,
        created: item.created,
      };
    });
  };
  if (!isUnknownRecord(value)) throw new Error("Invalid run links");
  return { parents: links(value.parents), children: links(value.children) };
}

export interface OperatorApi {
  /** A run's directory versions, oldest first (one per step snapshot; id = step's binding). */
  listRunDirectoryVersions?(runId: string, signal?: AbortSignal): Promise<WorkspaceVersion[]>;
  /** The files of one run directory version. */
  listRunDirectoryFiles?(
    runId: string,
    versionId: string,
    signal?: AbortSignal,
  ): Promise<WorkspaceFileEntry[]>;
  /** One file's verified bytes at one run directory version. */
  readRunDirectoryFile?(
    runId: string,
    versionId: string,
    path: string,
    signal?: AbortSignal,
  ): Promise<Blob>;
  /**
   * True when a failed read got no answer (the host is down, restarting or too slow), so the
   * same read may work in a moment. False for an answer that refuses: its own text is shown.
   */
  isUnanswered?(cause: unknown): boolean;
  // Optional capabilities. Run IDs address reads; adapters resolve their host's key/scope.
  getMachineInstance?(runId: string, signal?: AbortSignal): Promise<MachineInstance>;
  getMachineHistory?(
    runId: string,
    page?: MachinePageRequest,
    signal?: AbortSignal,
  ): Promise<MachinePage<MachineTransition>>;
  getMachineStateEntry?(
    runId: string,
    entry: number,
    signal?: AbortSignal,
  ): Promise<MachineStateEntry>;
  getMachineStateEntryEvents?(
    runId: string,
    entry: number,
    page?: MachinePageRequest,
    signal?: AbortSignal,
  ): Promise<MachinePage<MachineStateEntryEvent>>;
  /** A state entry's reaction runs, newest first; the cursor pages back to older runs. */
  listMachineReactionRuns?(
    runId: string,
    entry: number,
    page?: MachinePageRequest,
    signal?: AbortSignal,
  ): Promise<MachinePage<MachineReactionRun>>;
  /** One reaction run ("entry N, reaction M") with its steps. */
  getMachineReactionRun?(
    runId: string,
    entry: number,
    reaction: number,
    signal?: AbortSignal,
  ): Promise<MachineReactionRunDetail>;
  /** A state entry's exit hook run ("entry N, exit") with its steps. */
  getMachineExitRun?(
    runId: string,
    entry: number,
    signal?: AbortSignal,
  ): Promise<MachineReactionRunDetail>;
  /**
   * `inputFiles` fill File fields of `payload` exactly as they fill a run input
   * (staged with `stageInputFile({ ..., event })`); the host binds them before it
   * returns the accepted receipt.
   */
  sendMachineEvent?(
    runId: string,
    event: string,
    payload: JsonValue,
    idempotencyKey: string,
    inputFiles?: InputFileAttachment[],
  ): Promise<MachineEventReceipt>;
  retryMachineStateEntry?(runId: string): Promise<void>;
  /**
   * Retry a failed or cancelled machine run from one of its state entries (default its
   * last): a new run of its key enters that state with the entry's data. Resolves to the
   * new run's ID; rejects with the host's refusal code.
   */
  retryMachineFromEntry?(runId: string, entry?: number): Promise<string>;
  fireNextMachineTimer?(runId: string): Promise<void>;
  /**
   * The accepted typed result of a run, a machine state entry or one step (of a state entry),
   * in display form (File/Directory as their references). Rejects while there is
   * no accepted result yet.
   */
  getRunResult?(
    runId: string,
    target?: RunResultTarget,
    signal?: AbortSignal,
  ): Promise<JsonValue>;
  /**
   * The schema and first rows (at most 50) of a data frame a result refers to,
   * read by the host from the frame's first chunk only. Hosts without it show
   * the frame's size and shape from its reference alone.
   */
  previewFrame?(ref: FrameRef, signal?: AbortSignal): Promise<FramePreview>;
  /** Native call/start_run lineage: the runs that started this run and those it started. */
  getRunLinks?(runId: string, signal?: AbortSignal): Promise<RunLinks>;
  /**
   * The run's recorded input, for a host whose snapshots leave `input` out. The
   * Input panel reads it once when it opens. Resolves to null when the run has no
   * recorded input (it started before the host recorded inputs); rejects when the
   * record exists but cannot be shown.
   */
  getRunInput?(runId: string, signal?: AbortSignal): Promise<RunInputMsg | null>;
  getCatalog(signal?: AbortSignal): Promise<CatalogSnapshotMsg>;
  loadBaseline(signal?: AbortSignal): Promise<StructuralBaseline>;
  getWorkflowNodeSource(
    workflowSelector: string,
    nodeId: string,
    signal?: AbortSignal,
  ): Promise<string | undefined>;
  /** Lazy I/O and trace for an inspected step; structural snapshots need not hydrate them. */
  getRunNodeDetails?(
    runId: string,
    nodeId: string,
    signal?: AbortSignal,
  ): Promise<NodeSnapshotMsg | undefined>;
  getLatestRunSnapshot(
    runId: string,
    operatorInstanceId: string,
    signal?: AbortSignal,
  ): Promise<RunSnapshotMsg>;
  streamUpdates(
    operatorInstanceId: string,
    afterEventUlid: string,
    signal?: AbortSignal,
  ): AsyncIterable<OperatorUpdateEnvelope>;
  listLogPage(request: LogPageRequest, signal?: AbortSignal): Promise<LogDescriptorPage>;
  listAgentEventPage(
    request: AgentEventPageRequest,
    signal?: AbortSignal,
  ): Promise<AgentEventDescriptorPage>;
  listClassifierEventPage(
    request: ClassifierEventPageRequest,
    signal?: AbortSignal,
  ): Promise<ClassifierEventDescriptorPage>;
  listRunEvaluations(runId: string, signal?: AbortSignal): Promise<EvaluationRecord[]>;
  readJsonDetail(bodyToken: string, signal?: AbortSignal): Promise<unknown>;
  readTextDetail(bodyToken: string, signal?: AbortSignal): Promise<string>;
  /** `inputFiles` fill file fields of `input`; see InputFileAttachment. */
  startRun(
    workflowSelector: string,
    input?: Record<string, unknown>,
    inputFiles?: InputFileAttachment[],
  ): Promise<string>;
  /**
   * Rerun part of a finished run; resolves to the new run's ID. Rejects with
   * RerunRefusedError when refused. Optional: a host without it offers no rerun.
   */
  startRerun?(request: RerunRequest): Promise<string>;
  cancelRun(runId: string): Promise<void>;
  /** A state entry filters at the host; never return another state entry's cards/audits. */
  listRunWaits?(runId: string, entry?: number): Promise<WaitCard[]>;
  submitDecision?(
    runId: string,
    nodeId: string,
    outcome: Record<string, unknown>,
    idempotencyKey: string,
  ): Promise<void>;
  /** Enable or disable a cron schedule; the operator keeps this only in memory. */
  /** `input`, only when enabling, replaces the input cron runs start with. */
  setScheduleEnabled(
    workflowSelector: string,
    enabled: boolean,
    input?: Record<string, unknown>,
    inputFiles?: InputFileAttachment[],
  ): Promise<FlowInfoMsg>;
  /**
   * Every data flow: its triggers, refresh state and last refreshes. Optional: a
   * host without it shows no Data flows screen.
   */
  listDataflows?(signal?: AbortSignal): Promise<DataflowInfo[]>;
  /** Refresh a data flow now, or queue its one follow-up when a refresh runs. */
  refreshDataflow?(name: string, full?: boolean): Promise<DataflowRefreshAnswer>;
  /**
   * Input commits streaming tables quarantined after five failed attempts. Optional:
   * a host without it shows no Retry action on quarantined mapped children.
   */
  listQuarantine?(signal?: AbortSignal): Promise<QuarantinedCommit[]>;
  /** Release a quarantined input commit; the host starts a refresh at once. */
  retryInputCommit?(table: string, version: number): Promise<DataflowRefreshAnswer>;
  /**
   * Store a file picked for a run input field so a later run or schedule can use
   * it. Optional: a host without it shows file fields as not editable.
   */
  stageInputFile?(file: File, target: InputFileTarget): Promise<StagedInputFile>;
  /**
   * Every integration the host's workflows declare and whether each has an
   * account. Optional: a host without it shows no integration badges or screen.
   * It starts no tool process and returns no credential. Built-in metadata and
   * account states come from the host's provider.
   */
  listIntegrations?(signal?: AbortSignal): Promise<IntegrationStatus[]>;
  /**
   * `listIntegrations` with choices: also what the host's provider offers, or only what
   * one local project's flows declare, with that project's built-in connections. Optional:
   * a host without it shows only its own list.
   */
  readIntegrations?(
    request: { offered: boolean; project?: string },
    signal?: AbortSignal,
  ): Promise<IntegrationList>;
  /** Store the account of a declared integration, replacing the one it had. */
  connectIntegration?(
    name: string,
    credential: IntegrationCredential,
  ): Promise<IntegrationStatus>;
  /**
   * Start a browser login for a declared integration. The result carries the
   * consent page to open; the host receives the result itself and stores the
   * tokens. Optional: a host without it offers no browser login.
   */
  startIntegrationLogin?(
    name: string,
    client?: IntegrationLoginClient,
  ): Promise<IntegrationLogin>;
  /** How far a browser login is. It may wait some seconds for the login to end. */
  getIntegrationLogin?(loginId: string, signal?: AbortSignal): Promise<IntegrationLogin>;
  /** Remove the stored account of a declared integration. */
  disconnectIntegration?(
    name: string,
    slug?: string,
    project?: string,
  ): Promise<IntegrationStatus>;
  /**
   * A URL of the integration's declared icon. It is used only as the source of
   * an `<img>` element, where an SVG file cannot run script. Rejects when the
   * integration has no icon the host can serve; the UI then shows its own.
   */
  getIntegrationIconUrl?(name: string, signal?: AbortSignal): Promise<string>;
}

interface RegisteredContinuation {
  continuation: ContinuationRefV2;
  runId: string;
  nodeId: string;
}

interface CatalogPageBaseline {
  operatorInstanceId: string;
  cursor: LifecycleCursorV2;
  revision: string;
}

interface ProjectSummaryCursorChain {
  initialized: boolean;
  cursor: ProjectSummaryCursorV2 | undefined;
}

/** The run list label of a data-flow refresh run (kind `dataflow`), on every host. */
export const DATAFLOW_REFRESH_LABEL = "data flow refresh";

/** One data flow as the Data flows screen lists it. */
export interface DataflowInfo {
  name: string;
  workflowId: string;
  schedule?: string;
  onCommit: boolean;
  /** Whether the schedule and on_commit triggers start refreshes. */
  enabled: boolean;
  runningRunId?: string;
  followUp: boolean;
  tables: { name: string; latestVersion: number }[];
  /** The last refreshes, newest first. */
  refreshes: { runId: string; trigger: string; status: string }[];
}

/** What a local project's file lists under `[env]` for one flow. Never a value. */
export interface FlowEnvironment {
  /** As the file writes it; it may name no flow. */
  flow: string;
  names: { name: string; isSet: boolean }[];
}

export interface QuarantinedCommit {
  table: string;
  /** `<input table id>/<version>`: the label of the mapped child that quarantined it. */
  commitId: string;
  version: number;
}

export interface DataflowRefreshAnswer {
  /** The refresh started, or the running one the queued follow-up waits for. */
  runId: string;
  queuedFollowUp: boolean;
}

export class GrpcWebOperatorApi implements OperatorApi {
  readonly client: IOperatorServiceV2Client;

  /**
   * V2 continuations, detail refs, and lifecycle cursors are rich objects,
   * while the OperatorApi interface exposes them as opaque strings. The
   * registries below retain the full server-issued objects so later interface
   * calls can present the complete binding back to the server.
   */
  private readonly continuations = new Map<string, RegisteredContinuation>();
  private readonly detailRefs = new Map<string, ActivityDetailRefV2>();
  private readonly eventCursorsByUlid = new Map<string, LifecycleCursorV2>();
  private scopeReference = "";

  constructor(baseUrl = window.location.origin, client?: IOperatorServiceV2Client) {
    this.client =
      client ??
      new OperatorServiceV2Client(new GrpcWebFetchTransport({ baseUrl, format: "binary" }));
  }

  async getCatalog(signal?: AbortSignal): Promise<CatalogSnapshotMsg> {
    const options = signal ? { abort: signal } : undefined;
    const pages: FlowListV2[] = [];
    let continuation: ContinuationRefV2 | undefined;
    let baseline: CatalogPageBaseline | undefined;
    const seenContinuations = new Set<string>();
    do {
      if (pages.length >= MAX_CATALOG_PAGES) {
        throw new Error("Flow catalog exceeds the page hydration budget");
      }
      const request = continuation ? { pageSize: 200, continuation } : { pageSize: 200 };
      const page = await this.client.discoverFlows(request, options).response;
      baseline = this.validateCatalogPage(page, baseline);
      pages.push(page);
      const continuationId = page.nextPage?.continuationId ?? "";
      if (!continuationId) {
        continuation = undefined;
      } else {
        if (seenContinuations.has(continuationId)) {
          throw new Error("Flow catalog pagination made no progress");
        }
        seenContinuations.add(continuationId);
        continuation = page.nextPage;
      }
    } while (continuation);
    return this.catalogFromFlowLists(pages);
  }

  async getWorkflowNodeSource(
    workflowSelector: string,
    nodeId: string,
    signal?: AbortSignal,
  ): Promise<string | undefined> {
    const source = await this.client.getWorkflowNodeSource(
      { workflowSelector, nodeId },
      signal ? { abort: signal } : undefined,
    ).response;
    return source.sourceCode;
  }

  async listRunEvaluations(runId: string, signal?: AbortSignal): Promise<EvaluationRecord[]> {
    const response = await this.client.listEvaluations(
      { runId, nodeId: "" },
      signal ? { abort: signal } : undefined,
    ).response;
    const nodeIds = new Set(response.records.map((record) => record.nodeId));
    if (nodeIds.size !== response.records.length)
      throw new Error("Expected one evaluation per agent step");
    return response.records.map(mapEvaluationRecord);
  }

  async loadBaseline(signal?: AbortSignal): Promise<StructuralBaseline> {
    const options = signal ? { abort: signal } : undefined;
    // A new baseline is how the browser follows a restarted operator, which
    // serves the same stored runs under a new scope. Every page of this
    // baseline must still share one scope, and other calls stay pinned to it.
    this.scopeReference = "";
    const catalog = await this.getCatalog(signal);
    const runs: RunSummaryMsg[] = [];
    const seenContinuations = new Set<string>();
    let continuation: ContinuationRefV2 | undefined;
    let operatorInstanceId = "";
    let asOfEventUlid = "";
    let summaryBytes = 0;
    const summaryCursorChain: ProjectSummaryCursorChain = {
      initialized: false,
      cursor: undefined,
    };
    do {
      if (seenContinuations.size >= MAX_BASELINE_PAGES) {
        throw new Error("Run baseline exceeds the page hydration budget");
      }
      const continuationId = continuation?.continuationId ?? "";
      if (seenContinuations.has(continuationId)) {
        throw new Error("Run summary pagination made no progress");
      }
      seenContinuations.add(continuationId);
      const request = continuation
        ? { workflowSelector: "", pageSize: 100, continuation }
        : { workflowSelector: "", pageSize: 100 };
      const page = await this.client.listRunSummaries(request, options).response;
      this.validateProjectSummaryCursor(page, summaryCursorChain);
      const pageOperatorInstanceId = this.rememberScope(page.scopeRef);
      const pageAsOfEventUlid = this.rememberCursor(page.cursor);
      if (!operatorInstanceId) {
        operatorInstanceId = pageOperatorInstanceId;
        asOfEventUlid = pageAsOfEventUlid;
      } else if (
        pageOperatorInstanceId !== operatorInstanceId ||
        pageAsOfEventUlid !== asOfEventUlid
      ) {
        throw new Error("Run baseline changed while loading pages");
      }
      for (const summary of page.runs) {
        const encodedBytes = new TextEncoder().encode(JSON.stringify(summary)).byteLength;
        if (
          runs.length >= MAX_BASELINE_SUMMARIES ||
          summaryBytes + encodedBytes > MAX_BASELINE_BYTES
        ) {
          throw new Error("Run baseline exceeds the hydration budget");
        }
        runs.push(mapRunSummary(summary));
        summaryBytes += encodedBytes;
      }
      continuation = page.nextPage?.continuationId ? page.nextPage : undefined;
    } while (continuation);

    const confirmedCatalog = await this.getCatalog(signal);
    if (
      catalog.operatorInstanceId !== operatorInstanceId ||
      confirmedCatalog.operatorInstanceId !== operatorInstanceId ||
      catalog.revision !== confirmedCatalog.revision ||
      // Schedule changes republish the catalog at the same revision.
      catalog.asOfEventUlid !== confirmedCatalog.asOfEventUlid ||
      catalog.asOfEventUlid > asOfEventUlid
    ) {
      throw new Error("Operator state changed while loading the browser baseline");
    }
    return { catalog, asOfEventUlid, runs };
  }

  async getLatestRunSnapshot(
    runId: string,
    operatorInstanceId: string,
    signal?: AbortSignal,
  ): Promise<RunSnapshotMsg> {
    const snapshot = await this.client.getRunSnapshot(
      { runId },
      signal ? { abort: signal } : undefined,
    ).response;
    if (snapshot.summary?.runId !== runId) {
      throw new Error("Run snapshot does not belong to the requested run");
    }
    const mapped = this.mapRunSnapshot(snapshot);
    if (operatorInstanceId && mapped.operatorInstanceId !== operatorInstanceId) {
      throw new Error("Run snapshot does not belong to the connected operator instance");
    }
    return mapped;
  }

  async *streamUpdates(
    operatorInstanceId: string,
    afterEventUlid: string,
    signal?: AbortSignal,
  ): AsyncIterable<OperatorUpdateEnvelope> {
    const afterCursor = this.cursorForEventUlid(afterEventUlid);
    const request = {
      ...(afterCursor ? { afterCursor } : {}),
      ...(operatorInstanceId ? { scopeRef: { reference: operatorInstanceId } } : {}),
    };
    const call = this.client.watchRunStatus(request, signal ? { abort: signal } : undefined);
    for await (const envelope of call.responses) {
      const mapped = this.mapStatusEnvelope(envelope);
      if (operatorInstanceId && mapped.operatorInstanceId !== operatorInstanceId) {
        throw new Error("Update does not belong to the connected operator scope");
      }
      yield mapped;
    }
  }

  async listLogPage(request: LogPageRequest, signal?: AbortSignal): Promise<LogDescriptorPage> {
    const entry = this.continuations.get(request.pageToken);
    if (!entry) {
      throw new Error("Log page token is not bound to a known run snapshot");
    }
    const page = await this.client.listRunActivity(
      {
        runId: entry.runId,
        pageSize: request.pageSize,
        continuation: entry.continuation,
        nodeId: "",
        order: mapPageOrder(request.order),
      },
      signal ? { abort: signal } : undefined,
    ).response;
    const operatorInstanceId = this.rememberScope(page.scopeRef);
    const asOfEventUlid = this.rememberCursor(page.cursor);
    if (
      operatorInstanceId !== request.expectedOperatorInstanceId ||
      asOfEventUlid !== request.expectedAsOfEventUlid
    ) {
      throw new Error("Log page does not belong to the selected run snapshot");
    }
    const records = page.activities.map((activity) => this.mapLogDescriptor(activity));
    const currentCursor =
      request.order === DescriptorPageOrder.NEWEST_FIRST
        ? request.beforeSequence
        : request.afterSequence;
    const nextCursor = records.at(-1)?.sequence ?? currentCursor;
    const nextPageToken = this.registerContinuation(page.nextPage, entry.runId, "");
    assertPageProgress(
      request.pageToken,
      nextPageToken,
      currentCursor,
      nextCursor,
      request.order,
      records.length,
      "Log",
    );
    return {
      operatorInstanceId,
      asOfEventUlid,
      records,
      nextPageToken,
      nextCursor,
    };
  }

  async listAgentEventPage(
    request: AgentEventPageRequest,
    signal?: AbortSignal,
  ): Promise<AgentEventDescriptorPage> {
    const entry = this.continuations.get(request.pageToken);
    if (!entry) {
      throw new Error("Agent event page token is not bound to a known node snapshot");
    }
    const page = await this.client.listRunActivity(
      {
        runId: entry.runId,
        pageSize: request.pageSize,
        continuation: entry.continuation,
        nodeId: entry.nodeId,
        order: mapPageOrder(request.order),
      },
      signal ? { abort: signal } : undefined,
    ).response;
    const operatorInstanceId = this.rememberScope(page.scopeRef);
    const asOfEventUlid = this.rememberCursor(page.cursor);
    if (
      operatorInstanceId !== request.expectedOperatorInstanceId ||
      asOfEventUlid !== request.expectedAsOfEventUlid ||
      page.runId !== request.expectedRunId ||
      entry.nodeId !== request.expectedNodeId
    ) {
      throw new Error("Agent event page does not belong to the selected node snapshot");
    }
    const records = page.activities.map((activity) => this.mapAgentEventDescriptor(activity));
    const currentCursor =
      request.order === DescriptorPageOrder.NEWEST_FIRST
        ? request.beforeEventSequence
        : request.afterEventSequence;
    const nextCursor = records.at(-1)?.eventSequence ?? currentCursor;
    const nextPageToken = this.registerContinuation(page.nextPage, entry.runId, entry.nodeId);
    assertPageProgress(
      request.pageToken,
      nextPageToken,
      currentCursor,
      nextCursor,
      request.order,
      records.length,
      "Agent event",
    );
    return {
      operatorInstanceId,
      asOfEventUlid,
      runId: page.runId,
      nodeId: entry.nodeId,
      records,
      nextPageToken,
      nextCursor,
    };
  }

  async listClassifierEventPage(
    request: ClassifierEventPageRequest,
    signal?: AbortSignal,
  ): Promise<ClassifierEventDescriptorPage> {
    const entry = this.continuations.get(request.pageToken);
    if (!entry) {
      throw new Error("Classifier event page token is not bound to a known node snapshot");
    }
    const baselineCursor = entry.continuation.cursor;
    if (
      entry.runId !== request.expectedRunId ||
      entry.nodeId !== request.expectedNodeId ||
      !entry.nodeId ||
      entry.continuation.scopeRef?.reference !== request.expectedOperatorInstanceId ||
      !baselineCursor ||
      baselineCursor.eventUlid !== request.expectedAsOfEventUlid
    ) {
      throw new Error(
        "Classifier event page token does not belong to the selected node snapshot",
      );
    }
    const page = await this.client.listRunActivity(
      {
        runId: entry.runId,
        pageSize: request.pageSize,
        continuation: entry.continuation,
        nodeId: entry.nodeId,
        order: mapPageOrder(request.order),
      },
      signal ? { abort: signal } : undefined,
    ).response;
    if (
      page.scopeRef?.reference !== request.expectedOperatorInstanceId ||
      !page.cursor ||
      !this.sameCursor(page.cursor, baselineCursor) ||
      page.runId !== entry.runId ||
      page.activities.some((activity) => activity.nodeId !== entry.nodeId) ||
      (page.nextPage?.continuationId &&
        (page.nextPage.scopeRef?.reference !== request.expectedOperatorInstanceId ||
          !page.nextPage.cursor ||
          !this.sameCursor(page.nextPage.cursor, baselineCursor)))
    ) {
      throw new Error("Classifier event page does not belong to the selected node snapshot");
    }
    const operatorInstanceId = this.rememberScope(page.scopeRef);
    const asOfEventUlid = this.rememberCursor(page.cursor);
    const records = page.activities.map((activity) =>
      this.mapClassifierEventDescriptor(activity, entry.runId, operatorInstanceId),
    );
    const currentCursor =
      request.order === DescriptorPageOrder.NEWEST_FIRST
        ? request.beforeEventSequence
        : request.afterEventSequence;
    const nextCursor = records.at(-1)?.eventSequence ?? currentCursor;
    const nextPageToken = this.registerContinuation(page.nextPage, entry.runId, entry.nodeId);
    assertPageProgress(
      request.pageToken,
      nextPageToken,
      currentCursor,
      nextCursor,
      request.order,
      records.length,
      "Classifier event",
    );
    return {
      operatorInstanceId,
      asOfEventUlid,
      runId: page.runId,
      nodeId: entry.nodeId,
      records,
      nextPageToken,
      nextCursor,
    };
  }

  async readJsonDetail(bodyToken: string, signal?: AbortSignal): Promise<unknown> {
    return JSON.parse(await this.readTextDetail(bodyToken, signal));
  }

  async readTextDetail(bodyToken: string, signal?: AbortSignal): Promise<string> {
    const detailRef = this.detailRefs.get(bodyToken);
    if (!detailRef) {
      throw new Error("Activity detail reference is not bound to a server-issued descriptor");
    }
    const decoder = new TextDecoder();
    const decoded: string[] = [];
    for await (const chunk of this.client.readActivityDetail(
      { detailRef },
      signal ? { abort: signal } : undefined,
    ).responses) {
      decoded.push(decoder.decode(chunk.data, { stream: true }));
    }
    decoded.push(decoder.decode());
    return decoded.join("");
  }

  async startRun(
    workflowSelector: string,
    input?: Record<string, unknown>,
    inputFiles: InputFileAttachment[] = [],
  ): Promise<string> {
    const runId = `run_${crypto.randomUUID().replaceAll("-", "").slice(0, 8)}`;
    const response = await this.client.startRun({
      runId,
      workflowSelector,
      inputJson: input === undefined ? "" : JSON.stringify(input),
      contextJson: "",
      inputFiles: inputFiles.map(fileAttachmentV2),
      // A person pressed Run in this UI.
      trigger: StartRunTriggerV2.MANUAL,
    }).response;
    return response.runId;
  }

  async startRerun(request: RerunRequest): Promise<string> {
    const runId = `run_${request.requestId.slice(0, 8)}`;
    try {
      const response = await this.client.startRun({
        runId,
        workflowSelector: request.workflowSelector,
        inputJson: "",
        contextJson: "",
        inputFiles: [],
        trigger: StartRunTriggerV2.MANUAL,
        rerun: {
          sourceRunId: request.sourceRunId,
          start: request.start,
          mode: request.mode === "lazy" ? RunRerunModeV2.LAZY : RunRerunModeV2.AUTORUN,
        },
      }).response;
      return response.runId;
    } catch (error) {
      if (!(error instanceof RpcError)) throw error;
      // A retry whose first attempt did start: that run is this request's run.
      if (error.code === "ALREADY_EXISTS") return runId;
      const trailer = error.meta[RERUN_REFUSAL_TRAILER];
      if (typeof trailer !== "string") throw error;
      const refusal = RerunRefusalV2.fromBinary(base64decode(trailer));
      throw new RerunRefusedError(
        refusal.problems.map(({ step, reason, detail }) => ({
          ...(step === undefined ? {} : { step }),
          reason,
          detail,
        })),
        refusal.earliestStart,
      );
    }
  }

  async setScheduleEnabled(
    workflowSelector: string,
    enabled: boolean,
    input?: Record<string, unknown>,
    inputFiles: InputFileAttachment[] = [],
  ): Promise<FlowInfoMsg> {
    const flow = await this.client.setScheduleEnabled({
      workflowSelector,
      enabled,
      inputJson: input === undefined ? undefined : JSON.stringify(input),
      inputFiles: inputFiles.map(fileAttachmentV2),
    }).response;
    return mapFlowInfo(flow);
  }

  async listDataflows(signal?: AbortSignal): Promise<DataflowInfo[]> {
    const { dataflows } = await this.client.listDataflows(
      {},
      signal ? { abort: signal } : undefined,
    ).response;
    return dataflows.map((flow) => ({
      name: flow.name,
      workflowId: flow.workflowId,
      ...(flow.schedule ? { schedule: flow.schedule } : {}),
      onCommit: flow.onCommit,
      enabled: flow.enabled,
      ...(flow.runningRunId ? { runningRunId: flow.runningRunId } : {}),
      followUp: flow.followUp,
      tables: flow.tables.map((table) => ({
        name: table.name,
        latestVersion: Number(table.latestVersion),
      })),
      refreshes: flow.refreshes.map((refresh) => ({
        runId: refresh.runId,
        trigger: refresh.trigger,
        status: refresh.status,
      })),
    }));
  }

  async refreshDataflow(name: string, full = false): Promise<DataflowRefreshAnswer> {
    const answer = await this.client.refreshDataflow({ name, full, force: false }).response;
    return { runId: answer.runId, queuedFollowUp: answer.queuedFollowUp };
  }

  async listQuarantine(signal?: AbortSignal): Promise<QuarantinedCommit[]> {
    const { commits } = await this.client.listQuarantine(
      { table: "" },
      signal ? { abort: signal } : undefined,
    ).response;
    return commits.map((c) => ({
      table: c.table,
      commitId: c.commitId,
      version: Number(c.version),
    }));
  }

  async retryInputCommit(table: string, version: number): Promise<DataflowRefreshAnswer> {
    const answer = await this.client.retryInputCommit({ table, version: String(version) })
      .response;
    return { runId: answer.runId, queuedFollowUp: answer.queuedFollowUp };
  }

  /** Upload the file to the operator's staging folder. */
  async stageInputFile(file: File, target: InputFileTarget): Promise<StagedInputFile> {
    // StageInputFileRequestV2 has no event field yet; never stage a payload file as an input file.
    if (target.event !== undefined)
      throw new Error("This operator cannot upload files for machine events yet");
    const staged = await this.client.stageInputFile({
      workflowSelector: target.workflow,
      fieldName: target.field,
      name: file.name,
      mediaType: file.type,
      content: new Uint8Array(await file.arrayBuffer()),
    }).response;
    return {
      name: staged.name,
      mediaType: staged.mediaType,
      sizeBytes: Number(staged.sizeBytes),
      sha256: staged.sha256,
      objectUri: staged.objectUri,
      objectKey: staged.objectKey,
    };
  }

  /**
   * A machine state entry's waits are those of its state-entry-qualified steps (`e<entry>.<step>`);
   * the host's list holds every state entry of the run, so cards of other state entries are dropped
   * here and never reach the state entry section.
   */
  async listRunWaits(runId: string, entry?: number): Promise<WaitCard[]> {
    const wires: string[] = [];
    let offset = 0;
    for (;;) {
      const response = await this.client.controlWait({
        runId,
        kind: "list",
        address: "",
        payloadJson: "{}",
        idempotencyKey: "",
        offset,
        limit: 64,
      }).response;
      wires.push(...response.waitsJson);
      if (response.nextOffset === undefined) break;
      if (response.nextOffset <= offset) throw new Error("Invalid wait page offset");
      offset = response.nextOffset;
    }
    const cards = wires.map((wire) => {
      const card: unknown = JSON.parse(wire);
      if (
        !isUnknownRecord(card) ||
        typeof card.node_id !== "string" ||
        (card.kind !== "sleep" && card.kind !== "event" && card.kind !== "decision") ||
        (card.state !== "pending" &&
          card.state !== "waiting" &&
          card.state !== "resolved" &&
          card.state !== "withdrawn") ||
        (card.prompt !== null && typeof card.prompt !== "string")
      ) {
        throw new Error("Invalid pinned wait card");
      }
      const schema = parseNullableSchema(card.schema, "wait schema");
      if (schema === null) throw new Error("Missing wait schema");
      return {
        nodeId: card.node_id,
        kind: card.kind,
        state: card.state,
        prompt: card.prompt,
        schema,
        show: parseJsonValue(card.show, "reviewed artifact"),
        ...(card.audit != null ? { audit: mapWaitAudit(card.audit) } : {}),
        ...(card.timed_out === true ? { timedOut: true } : {}),
        ...(isUnknownRecord(card.hold_answer) && typeof card.hold_answer.kind === "string"
          ? {
              holdAnswer: {
                kind: card.hold_answer.kind,
                ...(typeof card.hold_answer.note === "string"
                  ? { note: card.hold_answer.note }
                  : {}),
              },
            }
          : {}),
        ...(typeof card.remaining_seconds === "number"
          ? { remainingSeconds: card.remaining_seconds }
          : {}),
        ...(card.machine_decision != null
          ? { machineDecision: mapMachineDecision(card.machine_decision) }
          : {}),
      } satisfies WaitCard;
    });
    return entry === undefined
      ? cards
      : cards.filter((card) => card.nodeId.startsWith(`e${entry}.`));
  }

  async submitDecision(
    runId: string,
    nodeId: string,
    outcome: Record<string, unknown>,
    idempotencyKey: string,
  ): Promise<void> {
    await this.client.controlWait({
      runId,
      kind: "decision",
      offset: 0,
      address: nodeId,
      payloadJson: JSON.stringify(outcome),
      idempotencyKey,
    }).response;
  }

  async cancelRun(runId: string): Promise<void> {
    await this.client.cancelRun({ runId }).response;
  }

  async listIntegrations(signal?: AbortSignal): Promise<IntegrationStatus[]> {
    return (await this.readIntegrations({ offered: false }, signal)).statuses;
  }

  async readIntegrations(
    request: { offered: boolean; project?: string },
    signal?: AbortSignal,
  ): Promise<IntegrationList> {
    const response = await this.client.listIntegrations(
      { offered: request.offered, project: request.project ?? "" },
      signal ? { abort: signal } : undefined,
    ).response;
    return parseIntegrationList(response.integrationsJson);
  }

  /** The env names each flow of a local project declares. Not part of `OperatorApi`. */
  async listProjectEnvironment(
    project: string,
    signal?: AbortSignal,
  ): Promise<FlowEnvironment[]> {
    return (await this.client.listProjectEnvironment({ project }, { abort: signal }).response)
      .flows;
  }

  // The cloud account of the local operator. Not part of `OperatorApi`: only the local UI
  // has one, and the operator answers only its own machine.
  async getCloudAccount(): Promise<CloudAccount> {
    return cloudAccountFrom(await this.client.getCloudAccount({}).response);
  }

  async startCloudSignIn(): Promise<CloudSignIn> {
    return cloudSignInFrom(await this.client.startCloudSignIn({}).response);
  }

  /** Waits up to 20 seconds for the sign-in to end. */
  async getCloudSignIn(signInId: string, signal?: AbortSignal): Promise<CloudSignIn> {
    return cloudSignInFrom(
      await this.client.getCloudSignIn({ signInId, waitSeconds: 20 }, { abort: signal })
        .response,
    );
  }

  async signOutCloud(): Promise<CloudAccount> {
    return cloudAccountFrom(await this.client.signOutCloud({}).response);
  }

  async listCloudProjects(): Promise<CloudProject[]> {
    return (await this.client.listCloudProjects({}).response).projects;
  }

  async listCloudLinks(): Promise<CloudLink[]> {
    return (await this.client.listCloudLinks({}).response).links;
  }

  /** Without `cloudProjectId`, uses or creates the cloud project of the local one's name. */
  async linkCloudProject(project: string, cloudProjectId?: string): Promise<CloudProject> {
    return this.client.linkCloudProject({ project, cloudProjectId }).response;
  }

  /** Runs the project's code to find its flows, and changes nothing in the cloud. */
  async previewCloudDeploy(project: string, signal?: AbortSignal): Promise<CloudDeployPreview> {
    return cloudDeployPreviewFrom(
      await this.client.previewCloudDeploy({ project }, { abort: signal }).response,
    );
  }

  /** Returns the project's running deploy when there is one. */
  async startCloudDeploy(project: string): Promise<CloudDeploy> {
    return cloudDeployFrom(await this.client.startCloudDeploy({ project }).response);
  }

  /** Waits up to 20 seconds for the deploy's next step or end. */
  async getCloudDeploy(deployId: string, signal?: AbortSignal): Promise<CloudDeploy> {
    return cloudDeployFrom(
      await this.client.getCloudDeploy({ deployId, waitSeconds: 20 }, { abort: signal })
        .response,
    );
  }

  /** The project's deploy that is running, also one another page started. */
  async getRunningCloudDeploy(
    project: string,
    signal?: AbortSignal,
  ): Promise<CloudDeploy | undefined> {
    const { deploy } = await this.client.getRunningCloudDeploy({ project }, { abort: signal })
      .response;
    return deploy && cloudDeployFrom(deploy);
  }

  /** The newest deployment of a linked project, whoever made it. */
  async getLastCloudDeployment(
    project: string,
    signal?: AbortSignal,
  ): Promise<CloudDeployment | undefined> {
    const { deployment } = await this.client.getLastCloudDeployment(
      { project },
      { abort: signal },
    ).response;
    return deployment && cloudDeploymentFrom(deployment);
  }

  async connectIntegration(
    name: string,
    credential: IntegrationCredential,
  ): Promise<IntegrationStatus> {
    const response = await this.client.connectIntegration({
      requestJson: JSON.stringify({
        name,
        credential: {
          kind: credential.kind,
          key: credential.key,
          header: credential.header ?? null,
        },
      }),
    }).response;
    return parseIntegrationStatus(response.statusJson);
  }

  async startIntegrationLogin(
    name: string,
    client?: IntegrationLoginClient,
  ): Promise<IntegrationLogin> {
    const response = await this.client.startIntegrationLogin({
      requestJson: JSON.stringify({
        name,
        client_id: client?.clientId ?? null,
        client_secret: client?.clientSecret ?? null,
        ...(client?.slug === undefined ? {} : { slug: client.slug, kind: client.kind }),
        ...(client?.project === undefined ? {} : { project: client.project }),
      }),
    }).response;
    return parseIntegrationLogin(response.loginJson);
  }

  async getIntegrationLogin(loginId: string, signal?: AbortSignal): Promise<IntegrationLogin> {
    const response = await this.client.getIntegrationLogin(
      { loginId, waitSeconds: 20 },
      signal ? { abort: signal } : undefined,
    ).response;
    return parseIntegrationLogin(response.loginJson);
  }

  async disconnectIntegration(
    name: string,
    slug?: string,
    project?: string,
  ): Promise<IntegrationStatus> {
    const response = await this.client.disconnectIntegration({
      name,
      connectionSlug: slug ?? "",
      project: project ?? "",
    }).response;
    return parseIntegrationStatus(response.statusJson);
  }

  /**
   * The icon as a `data:` URL. A browser does not open a `data:` URL as a page
   * of this origin, so the image stays an image wherever its address ends up.
   */
  async getIntegrationIconUrl(name: string, signal?: AbortSignal): Promise<string> {
    const icon = await this.client.getIntegrationIcon(
      { name },
      signal ? { abort: signal } : undefined,
    ).response;
    let binary = "";
    for (let offset = 0; offset < icon.content.length; offset += 0x8000) {
      binary += String.fromCharCode(...icon.content.subarray(offset, offset + 0x8000));
    }
    return `data:${icon.mediaType};base64,${btoa(binary)}`;
  }

  isUnanswered(cause: unknown): boolean {
    if (!(cause instanceof RpcError)) return false;
    return (
      cause.code === "UNAVAILABLE" ||
      cause.code === "DEADLINE_EXCEEDED" ||
      // The transport reports a failed fetch as INTERNAL; an operator's own INTERNAL has metadata.
      (cause.code === "INTERNAL" && Object.keys(cause.meta).length === 0)
    );
  }

  // Machine sections and controls: one ControlMachine RPC carrying typed JSON.
  private async controlMachine(
    request: Record<string, JsonValue>,
    signal?: AbortSignal,
  ): Promise<unknown> {
    const response = await this.client.controlMachine(
      { requestJson: JSON.stringify(request) },
      signal ? { abort: signal } : undefined,
    ).response;
    return response.resultJson ? (JSON.parse(response.resultJson) as unknown) : null;
  }

  async getMachineInstance(runId: string, signal?: AbortSignal): Promise<MachineInstance> {
    const head = await this.controlMachine({ op: "get", run_id: runId }, signal);
    if (!isUnknownRecord(head) || head.run_id !== runId || typeof head.state !== "string")
      throw new Error("Invalid machine instance");
    return head as unknown as MachineInstance;
  }

  async getMachineHistory(
    runId: string,
    page: MachinePageRequest = {},
    signal?: AbortSignal,
  ): Promise<MachinePage<MachineTransition>> {
    return machinePage<MachineTransition>(
      await this.controlMachine(
        { op: "history", run_id: runId, cursor: page.cursor ?? null, limit: page.limit ?? 20 },
        signal,
      ),
    );
  }

  async getMachineStateEntry(
    runId: string,
    entry: number,
    signal?: AbortSignal,
  ): Promise<MachineStateEntry> {
    const result = await this.controlMachine({ op: "entry", run_id: runId, entry }, signal);
    if (!isUnknownRecord(result)) throw new Error("Invalid machine state entry");
    if (result.read_state === "expired") {
      return {
        entry,
        state: "",
        entered_at: null,
        left_at: null,
        disposition: "expired",
        transition: null,
        nodes: {},
      };
    }
    if (result.entry !== entry || typeof result.state !== "string")
      throw new Error("Invalid machine state entry");
    const { snapshot, ...rest } = result;
    return {
      ...(rest as unknown as MachineStateEntry),
      // The host's own scoped snapshot of this state entry, in the RunSnapshotV2 wire form.
      snapshot:
        snapshot == null
          ? undefined
          : this.mapRunSnapshot(
              RunSnapshotV2Message.fromJson(snapshot as never, { ignoreUnknownFields: true }),
            ),
    };
  }

  async getMachineStateEntryEvents(
    runId: string,
    entry: number,
    page: MachinePageRequest = {},
    signal?: AbortSignal,
  ): Promise<MachinePage<MachineStateEntryEvent>> {
    return machinePage<MachineStateEntryEvent>(
      await this.controlMachine(
        {
          op: "events",
          run_id: runId,
          entry,
          cursor: page.cursor ?? null,
          limit: page.limit ?? 20,
        },
        signal,
      ),
    );
  }

  async listMachineReactionRuns(
    runId: string,
    entry: number,
    page: MachinePageRequest = {},
    signal?: AbortSignal,
  ): Promise<MachinePage<MachineReactionRun>> {
    return machinePage<MachineReactionRun>(
      await this.controlMachine(
        {
          op: "reactions",
          run_id: runId,
          entry,
          cursor: page.cursor ?? null,
          limit: page.limit ?? 20,
        },
        signal,
      ),
    );
  }

  async getMachineExitRun(
    runId: string,
    entry: number,
    signal?: AbortSignal,
  ): Promise<MachineReactionRunDetail> {
    const result = await this.controlMachine({ op: "exit", run_id: runId, entry }, signal);
    if (!isUnknownRecord(result) || result.entry !== entry || result.hook !== "exit")
      throw new Error("Invalid machine exit hook run");
    const { snapshot, ...rest } = result;
    return {
      ...(rest as unknown as MachineReactionRunDetail),
      snapshot:
        snapshot == null
          ? undefined
          : this.mapRunSnapshot(
              RunSnapshotV2Message.fromJson(snapshot as never, { ignoreUnknownFields: true }),
            ),
    };
  }
  async getMachineReactionRun(
    runId: string,
    entry: number,
    reaction: number,
    signal?: AbortSignal,
  ): Promise<MachineReactionRunDetail> {
    const result = await this.controlMachine(
      { op: "reaction", run_id: runId, entry, reaction },
      signal,
    );
    if (!isUnknownRecord(result) || result.entry !== entry || result.number !== reaction)
      throw new Error("Invalid machine reaction run");
    const { snapshot, ...rest } = result;
    return {
      ...(rest as unknown as MachineReactionRunDetail),
      // The host's snapshot of this reaction run's steps, in the RunSnapshotV2 wire form.
      snapshot:
        snapshot == null
          ? undefined
          : this.mapRunSnapshot(
              RunSnapshotV2Message.fromJson(snapshot as never, { ignoreUnknownFields: true }),
            ),
    };
  }

  async sendMachineEvent(
    runId: string,
    event: string,
    payload: JsonValue,
    idempotencyKey: string,
    inputFiles: InputFileAttachment[] = [],
  ): Promise<MachineEventReceipt> {
    // ControlMachine carries no file attachments; refuse rather than drop them.
    if (inputFiles.length > 0)
      throw new Error("This operator cannot attach files to machine events yet");
    const receipt = await this.controlMachine({
      op: "send",
      run_id: runId,
      event,
      payload,
      idempotency_key: idempotencyKey,
    });
    if (!isUnknownRecord(receipt) || typeof receipt.receipt_id !== "string")
      throw new Error("Invalid machine event receipt");
    return receipt as unknown as MachineEventReceipt;
  }

  async retryMachineStateEntry(runId: string): Promise<void> {
    await this.controlMachine({ op: "retry", run_id: runId });
  }

  async retryMachineFromEntry(runId: string, entry?: number): Promise<string> {
    const result = await this.controlMachine({
      op: "retry_from",
      run_id: runId,
      from_entry: entry ?? null,
    });
    if (!isUnknownRecord(result) || typeof result.run_id !== "string")
      throw new Error("Invalid machine retry");
    return result.run_id;
  }

  async getRunResult(
    runId: string,
    target: RunResultTarget = {},
    signal?: AbortSignal,
  ): Promise<JsonValue> {
    const response = await this.client.getRunResult(
      {
        runId,
        ...(target.entry !== undefined ? { entry: target.entry } : {}),
        ...(target.nodeId !== undefined ? { nodeId: target.nodeId } : {}),
      },
      signal ? { abort: signal } : undefined,
    ).response;
    if (response.runId !== runId || !response.value) throw new Error("Invalid run result");
    return parseRunResultDocument(response.value.valueJson);
  }

  async previewFrame(ref: FrameRef, signal?: AbortSignal): Promise<FramePreview> {
    const response = await this.client.previewFrame(
      { frameRefJson: JSON.stringify(ref.json), maxRows: FRAME_PREVIEW_ROWS },
      signal ? { abort: signal } : undefined,
    ).response;
    return mapFramePreview(response);
  }

  async getRunLinks(runId: string, signal?: AbortSignal): Promise<RunLinks> {
    return mapRunLinks(await this.controlMachine({ op: "links", run_id: runId }, signal));
  }

  private rememberScope(scopeRef: ScopeReferenceV2 | undefined): string {
    const reference = scopeRef?.reference ?? "";
    if (reference && this.scopeReference && reference !== this.scopeReference) {
      throw new Error("Response does not belong to the connected operator scope");
    }
    if (reference) this.scopeReference = reference;
    return reference || this.scopeReference;
  }

  private rememberCursor(cursor: LifecycleCursorV2 | undefined): string {
    if (!cursor) return "";
    if (!this.isCompleteCursor(cursor)) {
      throw new Error("Lifecycle cursor is not a complete baseline binding");
    }
    this.eventCursorsByUlid.set(cursor.eventUlid, cursor);
    return cursor.eventUlid;
  }

  private cursorForEventUlid(eventUlid: string): LifecycleCursorV2 | undefined {
    return this.eventCursorsByUlid.get(eventUlid);
  }

  private validateProjectSummaryCursor(
    page: RunSummaryPageV2,
    chain: ProjectSummaryCursorChain,
  ): void {
    const cursor = page.projectSummaryCursor;
    if (!chain.initialized) {
      chain.cursor = cursor;
      chain.initialized = true;
    } else if (Boolean(cursor) !== Boolean(chain.cursor)) {
      throw new Error(
        "Project summary cursor appeared or disappeared across run summary pages",
      );
    } else if (cursor && chain.cursor && !this.sameProjectSummaryCursor(cursor, chain.cursor)) {
      throw new Error("Project summary cursor changed across run summary pages");
    }

    const nextPage = page.nextPage;
    if (!nextPage?.continuationId) return;
    const continuationCursor = nextPage.projectSummaryCursor;
    if (
      Boolean(continuationCursor) !== Boolean(cursor) ||
      (cursor &&
        continuationCursor &&
        !this.sameProjectSummaryCursor(continuationCursor, cursor))
    ) {
      throw new Error("Project summary continuation cursor does not match its page");
    }
  }

  private sameProjectSummaryCursor(
    left: ProjectSummaryCursorV2,
    right: ProjectSummaryCursorV2,
  ): boolean {
    return (
      left.stream === right.stream &&
      left.topologyFingerprint === right.topologyFingerprint &&
      left.sourceGeneration === right.sourceGeneration &&
      left.retainedFloorSequence === right.retainedFloorSequence &&
      left.targetHeadSequence === right.targetHeadSequence &&
      left.checkpointWatermark === right.checkpointWatermark &&
      left.checkpointDigest === right.checkpointDigest
    );
  }

  private registerContinuation(
    continuation: ContinuationRefV2 | undefined,
    runId: string,
    nodeId: string,
  ): string {
    if (!continuation || !continuation.continuationId) return "";
    if (
      !continuation.scopeRef?.reference ||
      !continuation.cursor ||
      !this.isCompleteCursor(continuation.cursor)
    ) {
      throw new Error("Continuation is not a complete server-issued binding");
    }
    const existing = this.continuations.get(continuation.continuationId);
    if (
      existing &&
      (!this.sameContinuation(existing.continuation, continuation) ||
        existing.runId !== runId ||
        existing.nodeId !== nodeId)
    ) {
      throw new Error("Continuation binding was replaced by a different target");
    }
    this.continuations.set(continuation.continuationId, { continuation, runId, nodeId });
    if (continuation.cursor) this.rememberCursor(continuation.cursor);
    return continuation.continuationId;
  }

  private registerDetailRef(detailRef: ActivityDetailRefV2 | undefined): string {
    if (!detailRef || !detailRef.objectKey) return "";
    if (
      !detailRef.runId ||
      !detailRef.scopeRef?.reference ||
      !detailRef.activityId ||
      !detailRef.objectUri ||
      detailRef.sha256.length !== 64
    ) {
      throw new Error("Activity detail reference is not a complete immutable binding");
    }
    const existing = this.detailRefs.get(detailRef.objectKey);
    if (existing && !this.sameDetailRef(existing, detailRef)) {
      throw new Error("Activity detail reference binding was replaced");
    }
    this.detailRefs.set(detailRef.objectKey, detailRef);
    return detailRef.objectKey;
  }

  private isCompleteCursor(cursor: LifecycleCursorV2): boolean {
    return Boolean(
      cursor.stream &&
      cursor.stream === "operator-events" &&
      cursor.topologyFingerprint &&
      cursor.streamGeneration !== "0" &&
      EVENT_ULID_PATTERN.test(cursor.retainedFloorEventUlid) &&
      EVENT_ULID_PATTERN.test(cursor.eventUlid) &&
      cursor.eventUlid >= cursor.retainedFloorEventUlid,
    );
  }

  private validateCatalogPage(
    page: FlowListV2,
    baseline: CatalogPageBaseline | undefined,
  ): CatalogPageBaseline {
    const operatorInstanceId = page.scopeRef?.reference ?? "";
    const cursor = page.cursor;
    if (!operatorInstanceId || !cursor || !this.isCompleteCursor(cursor)) {
      throw new Error("Flow catalog page is not a complete baseline binding");
    }
    const resolvedBaseline = baseline ?? {
      operatorInstanceId,
      cursor,
      revision: page.revision,
    };
    if (
      resolvedBaseline.operatorInstanceId !== operatorInstanceId ||
      resolvedBaseline.revision !== page.revision ||
      !this.sameCursor(resolvedBaseline.cursor, cursor)
    ) {
      throw new Error("Flow catalog changed while loading pages");
    }
    const continuation = page.nextPage;
    if (
      continuation?.continuationId &&
      (continuation.scopeRef?.reference !== operatorInstanceId ||
        !continuation.cursor ||
        !this.sameCursor(continuation.cursor, cursor))
    ) {
      throw new Error("Flow catalog continuation does not match its page baseline");
    }
    return resolvedBaseline;
  }

  private sameCursor(left: LifecycleCursorV2, right: LifecycleCursorV2): boolean {
    return (
      left.stream === right.stream &&
      left.topologyFingerprint === right.topologyFingerprint &&
      left.streamGeneration === right.streamGeneration &&
      left.retainedFloorEventUlid === right.retainedFloorEventUlid &&
      left.eventUlid === right.eventUlid
    );
  }

  /**
   * The same page re-issued later still matches when only its cursor's retained floor
   * differs: an operator names a re-read snapshot's pages by their as-of sequence,
   * while the floor follows its bounded update history.
   */
  private sameContinuation(left: ContinuationRefV2, right: ContinuationRefV2): boolean {
    if (!left.cursor || !right.cursor) return false;
    return (
      left.scopeRef?.reference === right.scopeRef?.reference &&
      left.continuationId === right.continuationId &&
      this.sameCursor(
        { ...left.cursor, retainedFloorEventUlid: right.cursor.retainedFloorEventUlid },
        right.cursor,
      )
    );
  }

  private sameDetailRef(left: ActivityDetailRefV2, right: ActivityDetailRefV2): boolean {
    return (
      left.runId === right.runId &&
      left.scopeRef?.reference === right.scopeRef?.reference &&
      left.activityId === right.activityId &&
      left.runSequence === right.runSequence &&
      left.objectUri === right.objectUri &&
      left.objectKey === right.objectKey &&
      left.sha256 === right.sha256 &&
      left.sizeBytes === right.sizeBytes
    );
  }

  private catalogFromFlowLists(pages: FlowListV2[]): CatalogSnapshotMsg {
    const flows: FlowInfoV2[] = [];
    const scanTargets: CatalogSnapshotMsg["scanTargets"] = [];
    const diagnostics: CatalogSnapshotMsg["diagnostics"] = [];
    let baseline: CatalogPageBaseline | undefined;
    for (const page of pages) {
      baseline = this.validateCatalogPage(page, baseline);
    }
    if (!baseline) {
      throw new Error("Flow catalog did not return a page");
    }
    for (const page of pages) {
      flows.push(...page.flows);
      scanTargets.push(...page.scanTargets);
      diagnostics.push(...page.diagnostics);
      this.rememberScope(page.scopeRef);
      this.rememberCursor(page.cursor);
    }
    return {
      operatorInstanceId: baseline.operatorInstanceId,
      asOfEventUlid: baseline.cursor.eventUlid,
      revision: baseline.revision,
      workflows: flows.map(mapFlowInfo),
      scanTargets,
      diagnostics,
      startedIn: pages[0].startedIn,
    };
  }

  private mapRunSnapshot(snapshot: RunSnapshotV2): RunSnapshotMsg {
    const runId = snapshot.summary?.runId ?? "";
    const mapped: RunSnapshotMsg = {
      operatorInstanceId: this.rememberScope(snapshot.scopeRef),
      asOfEventUlid: this.rememberCursor(snapshot.cursor),
      nodes: snapshot.nodes.map((node) => this.mapNodeSnapshot(runId, node)),
      latestLogSequence: snapshot.latestLogSequence,
      expansions: snapshot.expansions,
      logPageToken: this.registerContinuation(snapshot.logContinuation, runId, ""),
    };
    if (snapshot.summary) mapped.summary = mapRunSummary(snapshot.summary);
    if (snapshot.topology) mapped.topology = snapshot.topology;
    if (snapshot.terminalSeal) {
      mapped.terminalSeal = this.mapTerminalSealDescriptor(snapshot.terminalSeal);
    }
    if (snapshot.input) {
      mapped.input = {
        valuesJson: snapshot.input.valuesJson,
        suppliedFields: snapshot.input.suppliedFields,
      };
    }
    return mapped;
  }

  private mapNodeSnapshot(runId: string, node: NodeSnapshotV2): NodeSnapshotMsg {
    const mapped: NodeSnapshotMsg = {
      nodeId: node.nodeId,
      mapParent: node.mapParent,
      mapIndex: node.mapIndex,
      label: node.label,
      name: node.name,
      nodeType: node.nodeType,
      status: node.status,
      startedAt: node.startedAt,
      endedAt: node.endedAt,
      revision: node.revision,
      eventPageToken: this.registerContinuation(node.activityContinuation, runId, node.nodeId),
    };
    if (node.trace) mapped.trace = this.mapTraceDescriptor(node.trace);
    if (node.error !== undefined) mapped.error = node.error;
    if (node.runningElapsedSeconds !== undefined) {
      mapped.runningElapsedSeconds = node.runningElapsedSeconds;
    }
    if (node.stepIo) mapped.stepIo = mapStepIo(node.stepIo);
    if (node.reusedFromRunId !== undefined) mapped.reusedFromRunId = node.reusedFromRunId;
    if (node.skipReason !== undefined) mapped.skipReason = node.skipReason;
    if (node.errorCode !== undefined) mapped.errorCode = node.errorCode;
    if (node.attempt !== undefined) mapped.attempt = node.attempt;
    if (node.maxAttempts !== undefined) mapped.maxAttempts = node.maxAttempts;
    if (node.lastAttemptError !== undefined) mapped.lastAttemptError = node.lastAttemptError;
    return mapped;
  }

  private mapLogDescriptor(activity: RunActivityDescriptorV2): LogRecordDescriptorMsg {
    if (activity.kind !== "log") {
      throw new Error(`Expected log activity, received ${activity.kind || "missing kind"}`);
    }
    if (!activity.detailRef) {
      throw new Error("Log activity is missing its detail reference");
    }
    return {
      sequence: activity.runSequence,
      timestamp: activity.timestamp,
      level: activity.level,
      nodeId: activity.nodeId,
      sizeBytes: activity.sizeBytes,
      bodyToken: this.registerDetailRef(activity.detailRef),
    };
  }

  private mapTraceDescriptor(trace: TraceDescriptorV2): TraceDescriptorMsg {
    const mapped: TraceDescriptorMsg = {
      status: trace.status,
      revision: trace.revision,
      available: trace.available,
      complete: trace.complete,
      eventCount: trace.eventCount,
      sizeBytes: trace.sizeBytes,
      latestEventSequence: trace.latestEventSequence,
    };
    if (trace.header) mapped.header = mapTraceHeader(trace.header);
    if (trace.detailRef) mapped.bodyToken = this.registerDetailRef(trace.detailRef);
    return mapped;
  }

  private mapAgentEventDescriptor(activity: RunActivityDescriptorV2): AgentEventDescriptorMsg {
    if (activity.kind !== "agent_event") {
      throw new Error(
        `Expected agent event activity, received ${activity.kind || "missing kind"}`,
      );
    }
    if (!activity.detailRef) {
      throw new Error("Agent event activity is missing its detail reference");
    }
    const agentEventKind = AGENT_EVENT_KINDS[activity.agentEventKind];
    if (!agentEventKind) {
      throw new Error(`Unsupported agent event kind ${activity.agentEventKind}`);
    }
    const mapped: AgentEventDescriptorMsg = {
      eventSequence: activity.runSequence,
      sizeBytes: activity.sizeBytes,
      bodyToken: this.registerDetailRef(activity.detailRef),
      invocationId: activity.invocationId,
      nativeEventKind: activity.nativeEventKind,
      agentEventKind,
      error: activity.error,
      toolCallCount: activity.toolCallCount,
    };
    if (activity.turn !== undefined) mapped.turn = activity.turn;
    if (activity.durationMs !== undefined) mapped.durationMs = activity.durationMs;
    return mapped;
  }

  private mapClassifierEventDescriptor(
    activity: RunActivityDescriptorV2,
    runId: string,
    operatorInstanceId: string,
  ): ClassifierEventDescriptorMsg {
    if (activity.kind !== "classifier_event") {
      throw new Error(
        `Expected classifier event activity, received ${activity.kind || "missing kind"}`,
      );
    }
    const detailRef = activity.detailRef;
    if (
      !activity.nodeId ||
      !activity.invocationId ||
      (detailRef !== undefined &&
        (!detailRef.objectKey ||
          detailRef.runId !== runId ||
          detailRef.scopeRef?.reference !== operatorInstanceId ||
          detailRef.activityId !== activity.activityId ||
          detailRef.runSequence !== activity.runSequence ||
          detailRef.sizeBytes !== activity.sizeBytes))
    ) {
      throw new Error("Classifier event activity is missing its bound detail reference");
    }
    const summary = activity.classifierSummary;
    if (
      !summary ||
      !Number.isSafeInteger(summary.invocationIndex) ||
      summary.invocationIndex < 0 ||
      summary.invocationIndex > 0xffffffff ||
      (activity.eventKind !== "success" && summary.answers.length !== 0)
    ) {
      throw new Error("Classifier event activity has an invalid invocation summary");
    }
    const questionIds = new Set<string>();
    const answers = summary.answers.map((entry): ClassifierAnswerSummary => {
      if (!entry.questionId || questionIds.has(entry.questionId)) {
        throw new Error("Classifier answer summary has an invalid question ID");
      }
      questionIds.add(entry.questionId);
      const answer = entry.answer;
      switch (answer.oneofKind) {
        case "choice":
          if (typeof answer.choice === "string" && answer.choice.length > 0) {
            return { questionId: entry.questionId, type: "choice", choice: answer.choice };
          }
          break;
        case "noul":
          if (Number.isFinite(answer.noul) && answer.noul >= 0 && answer.noul <= 1) {
            return { questionId: entry.questionId, type: "noul", noul: answer.noul };
          }
          break;
        case "score":
          if (Number.isFinite(answer.score) && answer.score >= 0) {
            return { questionId: entry.questionId, type: "score", score: answer.score };
          }
          break;
      }
      throw new Error("Classifier answer summary has an invalid typed answer");
    });
    return {
      eventSequence: activity.runSequence,
      sizeBytes: activity.sizeBytes,
      bodyToken: this.registerDetailRef(detailRef),
      invocationId: activity.invocationId,
      invocationIndex: summary.invocationIndex,
      answers,
      eventKind: activity.eventKind,
      ...(activity.durationMs !== undefined ? { durationMs: activity.durationMs } : {}),
      error: activity.error,
    };
  }

  private mapTerminalSealDescriptor(activity: RunActivityDescriptorV2): TerminalSealMsg {
    if (activity.kind !== "terminal_seal") {
      throw new Error(
        `Expected terminal seal activity, received ${activity.kind || "missing kind"}`,
      );
    }
    const seal = activity.terminalSeal;
    let hasPositiveRunSequence: boolean;
    try {
      hasPositiveRunSequence = BigInt(activity.runSequence) > 0n;
    } catch {
      hasPositiveRunSequence = false;
    }
    if (
      !activity.activityId ||
      !hasPositiveRunSequence ||
      !Number.isFinite(activity.timestamp) ||
      activity.sizeBytes !== "0" ||
      activity.detailRef ||
      activity.nodeId ||
      activity.level ||
      activity.invocationId ||
      activity.turn !== undefined ||
      activity.durationMs !== undefined ||
      activity.error ||
      activity.toolCallCount !== 0 ||
      activity.agentEventKind !== AgentEventKindV2.UNSPECIFIED ||
      activity.nativeEventKind ||
      activity.eventKind ||
      activity.trace ||
      !seal ||
      !["success", "failed", "cancelled"].includes(seal.terminalStatus)
    ) {
      throw new Error("Terminal seal activity is not a complete typed descriptor");
    }
    return {
      activityId: activity.activityId,
      runSequence: activity.runSequence,
      timestamp: activity.timestamp,
      terminalStatus: seal.terminalStatus as TerminalSealMsg["terminalStatus"],
      ...(seal.reason !== undefined ? { reason: seal.reason } : {}),
    };
  }

  private mapStatusEnvelope(envelope: RunStatusEnvelopeV2): OperatorUpdateEnvelope {
    const operatorInstanceId = this.rememberScope(envelope.scopeRef);
    if (!operatorInstanceId) {
      throw new Error("Update omitted its operator scope reference");
    }
    const eventUlid = this.rememberCursor(envelope.cursor);
    if (envelope.eventUlid !== eventUlid) {
      throw new Error("Update event ULID does not match its cursor");
    }
    const payload = envelope.payload;
    const update = (change: OperatorUpdate["change"]): OperatorUpdateEnvelope => ({
      operatorInstanceId,
      payload: { oneofKind: "update", update: { eventUlid, change } },
    });
    switch (payload.oneofKind) {
      case "runCreated": {
        const created = payload.runCreated;
        const runId = created.summary?.runId ?? "";
        return update({
          oneofKind: "runCreated",
          runCreated: {
            nodes: created.nodes.map((node) => this.mapNodeSnapshot(runId, node)),
            ...(created.summary ? { summary: mapRunSummary(created.summary) } : {}),
            ...(created.topology ? { topology: created.topology } : {}),
          },
        });
      }
      case "nodesExpanded": {
        const expanded = payload.nodesExpanded;
        return update({
          oneofKind: "nodesExpanded",
          nodesExpanded: {
            runId: expanded.runId,
            nodes: expanded.nodes.map((node) => this.mapNodeSnapshot(expanded.runId, node)),
            topology: expanded.topology,
            expansions: expanded.expansions,
          },
        });
      }
      case "runStatusChanged": {
        const summary = payload.runStatusChanged.summary;
        if (!summary) throw new Error("Run status update omitted its summary");
        return update({
          oneofKind: "runStatusChanged",
          runStatusChanged: {
            summary: mapRunSummary(summary),
            runId: summary.runId,
            status: summary?.status ?? "",
            startedAt: summary?.startedAt ?? 0,
            endedAt: summary?.endedAt ?? 0,
            revision: summary?.revision ?? "0",
          },
        });
      }
      case "nodeStatusChanged": {
        const node = payload.nodeStatusChanged.node;
        return update({
          oneofKind: "nodeStatusChanged",
          nodeStatusChanged: {
            runId: payload.nodeStatusChanged.runId,
            nodeId: node?.nodeId ?? "",
            status: node?.status ?? "",
            startedAt: node?.startedAt ?? 0,
            endedAt: node?.endedAt ?? 0,
            revision: node?.revision ?? "0",
            ...(node?.error !== undefined ? { error: node.error } : {}),
            ...(node?.runningElapsedSeconds !== undefined
              ? { runningElapsedSeconds: node.runningElapsedSeconds }
              : {}),
            ...(node?.stepIo ? { stepIo: mapStepIo(node.stepIo) } : {}),
            ...(node?.reusedFromRunId !== undefined
              ? { reusedFromRunId: node.reusedFromRunId }
              : {}),
            ...(node?.skipReason !== undefined ? { skipReason: node.skipReason } : {}),
            ...(node?.errorCode !== undefined ? { errorCode: node.errorCode } : {}),
            ...(node?.attempt !== undefined ? { attempt: node.attempt } : {}),
            ...(node?.maxAttempts !== undefined ? { maxAttempts: node.maxAttempts } : {}),
            ...(node?.lastAttemptError !== undefined
              ? { lastAttemptError: node.lastAttemptError }
              : {}),
          },
        });
      }
      case "activityAppended": {
        const activity = payload.activityAppended.activity;
        const runId = payload.activityAppended.runId;
        if (!activity || !runId) {
          throw new Error("Activity update omitted its run or descriptor");
        }
        if (activity.kind === "log") {
          return update({
            oneofKind: "logAppended",
            logAppended: { runId, log: this.mapLogDescriptor(activity) },
          });
        }
        if (activity.kind === "agent_event") {
          return update({
            oneofKind: "agentEventAppended",
            agentEventAppended: {
              runId,
              nodeId: activity.nodeId,
              event: this.mapAgentEventDescriptor(activity),
            },
          });
        }
        if (activity.kind === "classifier_event") {
          return update({
            oneofKind: "classifierEventAppended",
            classifierEventAppended: {
              runId,
              nodeId: activity.nodeId,
              event: this.mapClassifierEventDescriptor(activity, runId, operatorInstanceId),
            },
          });
        }
        if (activity.kind === "trace") {
          if (!activity.trace) {
            throw new Error("Trace activity is missing its descriptor");
          }
          return update({
            oneofKind: "traceFinalized",
            traceFinalized: {
              runId,
              nodeId: activity.nodeId,
              trace: this.mapTraceDescriptor(activity.trace),
            },
          });
        }
        if (activity.kind === "terminal_seal") {
          return update({
            oneofKind: "terminalSealAppended",
            terminalSealAppended: {
              runId,
              terminalSeal: this.mapTerminalSealDescriptor(activity),
            },
          });
        }
        throw new Error(`Unknown activity kind: ${activity.kind || "missing kind"}`);
      }
      case "flowListChanged": {
        const flowList = payload.flowListChanged.flowList;
        return update({
          oneofKind: "catalogReplaced",
          catalogReplaced: {
            ...(flowList ? { catalog: this.catalogFromFlowLists([flowList]) } : {}),
          },
        });
      }
      case "catalogReloadRequired": {
        const deploymentId = payload.catalogReloadRequired.deploymentId;
        if (!deploymentId) {
          throw new Error("Catalog reload notice omitted its deployment ID");
        }
        return update({
          oneofKind: "catalogReloadRequired",
          catalogReloadRequired: { deploymentId },
        });
      }
      case "flowReloadStatus": {
        return update({
          oneofKind: "workflowReloadStatus",
          workflowReloadStatus: { reloading: payload.flowReloadStatus.reloading },
        });
      }
      case "integrationAccountsChanged": {
        return update({ oneofKind: "integrationAccountsChanged" });
      }
      case "resetRequired": {
        const reset = payload.resetRequired;
        if (
          !reset.historyFloor ||
          !reset.latestCursor ||
          !this.isCompleteCursor(reset.historyFloor) ||
          !this.isCompleteCursor(reset.latestCursor) ||
          reset.latestCursor.eventUlid !== envelope.eventUlid ||
          reset.latestCursor.eventUlid !== envelope.cursor?.eventUlid ||
          reset.historyFloor.eventUlid > reset.latestCursor.eventUlid
        ) {
          throw new Error("Reset cursors are not a complete event binding");
        }
        if (reset.historyFloor) this.rememberCursor(reset.historyFloor);
        if (reset.latestCursor) this.rememberCursor(reset.latestCursor);
        return {
          operatorInstanceId,
          payload: {
            oneofKind: "resetRequired",
            resetRequired: {
              historyFloorEventUlid: reset.historyFloor?.eventUlid ?? "",
              latestEventUlid: reset.latestCursor?.eventUlid ?? "",
            },
          },
        };
      }
      default:
        throw new Error("Unknown run status payload");
    }
  }
}

function mapPageOrder(order: DescriptorPageOrder): PageOrderV2 {
  return order === DescriptorPageOrder.NEWEST_FIRST
    ? PageOrderV2.NEWEST_FIRST
    : PageOrderV2.FORWARD;
}

function isTriggerKind(value: string): value is TriggerKind {
  return (TRIGGER_KINDS as readonly string[]).includes(value);
}

function mapTriggerKind(value: string): TriggerKind {
  if (!isTriggerKind(value)) throw new Error(`Unknown run trigger: ${JSON.stringify(value)}`);
  return value;
}

function mapRunSummary(summary: RunSummaryV2): RunSummaryMsg {
  return {
    runId: summary.runId,
    flowName: summary.workflowSelector,
    status: summary.status,
    lifecycle: summary.lifecycle,
    kind: summary.kind,
    waitingOn: summary.waitingOn
      ? [
          summary.waitingOn.operator,
          summary.waitingOn.decision,
          summary.waitingOn.event,
          summary.waitingOn.run,
          summary.waitingOn.sleep,
        ]
      : undefined,
    errorCode: summary.errorCode,
    errorStep: summary.errorStep,
    errorMessage: summary.errorMessage,
    startedAt: summary.startedAt,
    endedAt: summary.endedAt,
    triggeredBy: mapTriggerKind(summary.triggeredBy),
    workflowId: summary.workflowSelector,
    workflowDisplayName: summary.workflowDisplayName,
    createdSequence: summary.createdSequence,
    revision: summary.revision,
    triggeredAt: summary.triggeredAt,
    ...(summary.runName !== undefined
      ? { label: summary.runName }
      : summary.keyJson
        ? { label: runKeyLabel(parseRunKey(summary.keyJson)) }
        : summary.kind === "dataflow"
          ? { label: DATAFLOW_REFRESH_LABEL }
          : {}),
    ...(summary.readState === "expired" ? { expired: true } : {}),
    ...(summary.rerunOfRunId !== undefined ? { rerunOfRunId: summary.rerunOfRunId } : {}),
    ...(summary.parentRunId !== undefined ? { parentRunId: summary.parentRunId } : {}),
    ...(summary.childRunCount ? { childRunCount: summary.childRunCount } : {}),
    ...(summary.costUsd !== undefined || summary.costPartial
      ? {
          cost: {
            ...(summary.costUsd !== undefined ? { usd: summary.costUsd } : {}),
            partial: summary.costPartial ?? false,
          },
        }
      : {}),
    ...(summary.stepMs ? { stepMs: Number(summary.stepMs) } : {}),
    ...(summary.skips
      ? {
          skips: {
            count: summary.skips.count,
            firstStep: summary.skips.firstStep,
            firstReason: summary.skips.firstReason,
          },
        }
      : {}),
  };
}

function parseRunKey(keyJson: string): JsonValue[] {
  const key: unknown = JSON.parse(keyJson);
  if (!Array.isArray(key)) throw new Error("Run key must be a JSON array");
  return key.map((part) => parseJsonValue(part, "run key part"));
}

function machinePage<T>(result: unknown): MachinePage<T> {
  if (
    !isUnknownRecord(result) ||
    !Array.isArray(result.items) ||
    (result.next_cursor !== null &&
      result.next_cursor !== undefined &&
      typeof result.next_cursor !== "string")
  )
    throw new Error("Invalid machine page");
  return { items: result.items as T[], next_cursor: result.next_cursor ?? null };
}

/** The host's retained decision receipt. It records the payload digest, not the payload. */
function mapWaitAudit(audit: unknown): NonNullable<WaitCard["audit"]> {
  if (
    !isUnknownRecord(audit) ||
    typeof audit.accepted_at !== "string" ||
    typeof audit.payload_digest !== "string"
  )
    throw new Error("Invalid wait audit");
  return {
    outcome: { payload_digest: audit.payload_digest },
    // Only a record written while an answer still carried a reason has one.
    ...(typeof audit.reason === "string" && audit.reason ? { reason: audit.reason } : {}),
    at: Date.parse(audit.accepted_at) / 1000,
    ...(typeof audit.principal === "string" ? { principal: audit.principal } : {}),
  };
}

/** A machine decision state's record on its card. */
function mapMachineDecision(record: unknown): MachineDecisionCard {
  if (
    !isUnknownRecord(record) ||
    typeof record.state !== "string" ||
    typeof record.entry !== "number" ||
    (record.due !== null && typeof record.due !== "number") ||
    (record.route !== null && typeof record.route !== "string") ||
    typeof record.timed_out !== "boolean"
  )
    throw new Error("Invalid machine decision card");
  return {
    state: record.state,
    entry: record.entry,
    due: record.due,
    answer: parseJsonValue(record.answer ?? null, "decision answer"),
    route: record.route,
    timedOut: record.timed_out,
  };
}

function parseScheduleInput(payload: string): Record<string, unknown> {
  const value: unknown = JSON.parse(payload);
  if (!isUnknownRecord(value)) throw new Error("Schedule input must be a JSON object");
  return value;
}

function fileAttachmentV2(attachment: InputFileAttachment): FileAttachmentV2 {
  return {
    attachmentId: "",
    fieldName: attachment.fieldName,
    name: attachment.name,
    mediaType: attachment.mediaType,
    objectUri: attachment.objectUri,
    objectKey: attachment.objectKey,
    sha256: attachment.sha256,
    sizeBytes: String(attachment.sizeBytes),
    inlineBytes: attachment.inlineBytes ?? new Uint8Array(),
  };
}

function mapFlowInfo(flow: FlowInfoV2): FlowInfoMsg {
  return {
    ...(flow.dataflowSpecJson ? { dataflow: true } : {}),
    name: flow.workflowSelector,
    filePath: flow.filePath,
    nodeIds: flow.nodeIds,
    graph: flow.topology?.graph ?? {},
    nodeTypes: flow.topology?.nodeTypes ?? {},
    displayNames: flow.topology?.displayNames ?? {},
    ...(() => {
      const waits = Object.fromEntries(
        Object.entries(flow.nodeWaitsJson).map(([nodeId, json]) => [nodeId, JSON.parse(json)]),
      );
      return { callStarts: callStarts(waits), waitSpecs: waits };
    })(),
    standardStepDocstringLines: flow.topology?.standardStepDocstringLines ?? {},
    cron: flow.cron,
    nextRunAt: flow.nextRunAt,
    lastRunAt: flow.lastRunAt,
    scheduleEnabled: flow.scheduleEnabled,
    scheduleInput:
      flow.scheduleInputJson === undefined
        ? undefined
        : parseScheduleInput(flow.scheduleInputJson),
    inputSchemaJson: flow.inputSchemaJson,
    nodeSlugs: flow.nodeSlugs,
    workflowId: flow.workflowId,
    displayName: flow.displayName,
    project: flow.project,
    flowName: flow.flowName,
    rootAlias: "",
    relativeFile: flow.filePath,
    builderSymbol: "",
    agentNodeIds: flow.agentNodeIds,
    agentDeclarationsJson: flow.agentDeclarationsJson,
    classifierMetadataJson: flow.classifierMetadataJson,
    evaluationMetadataJson: flow.evaluationMetadataJson,
    stepInterfaceJson: flow.topology?.stepInterfaceJson ?? {},
    integrationDeclarationsJson: flow.integrationDeclarationsJson,
    mapSpecs: flow.topology?.mapSpecs ?? {},
    inputDeclarationJson: flow.topology?.inputDeclarationJson ?? "",
    webhookPath: flow.webhookPath,
    webhookUrl: flow.webhookUrl,
    webhookActive: flow.webhookActive,
    ...(flow.machineSpecJson
      ? { machineSpec: JSON.parse(flow.machineSpecJson) as MachineSpec }
      : {}),
  };
}

function assertPageProgress(
  pageToken: string,
  nextPageToken: string,
  currentCursor: string,
  nextCursor: string,
  order: DescriptorPageOrder,
  recordCount: number,
  kind: string,
): void {
  if (!nextPageToken) return;
  if (
    nextPageToken === pageToken ||
    recordCount === 0 ||
    nextCursor === currentCursor ||
    (order === DescriptorPageOrder.FORWARD && BigInt(nextCursor) <= BigInt(currentCursor)) ||
    (order === DescriptorPageOrder.NEWEST_FIRST &&
      currentCursor !== "0" &&
      BigInt(nextCursor) >= BigInt(currentCursor))
  ) {
    throw new Error(`${kind} pagination made no progress`);
  }
}
