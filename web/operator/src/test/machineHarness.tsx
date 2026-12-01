import { createRoot } from "react-dom/client";
import { useState } from "react";
import { WorkflowWorkspace } from "../WorkflowWorkspace";
import { runKeyLabel } from "../runKey";
import type { LogPageRequest, OperatorApi } from "../api";
import type { WaitCard } from "../RunWaitPanel";
import type {
  JsonValue,
  MachineEventReceipt,
  MachineInstance,
  MachinePageRequest,
  MachineReactionRun,
  MachineSpec,
  MachineTransition,
  MachineStateEntry,
  MachineStateEntryEvent,
} from "../machine";
import {
  CatalogSnapshotMsg,
  FlowInfoMsg,
  LogRecordDescriptorMsg,
  OperatorUpdateEnvelope,
  OperatorUpdate,
  type InputFileAttachment,
  type InputFileTarget,
  NodeSnapshotMsg,
  RunSnapshotMsg,
  RunSummaryMsg,
  WorkflowTopologyMsg,
} from "../model";
import "../style.css";

const spec: MachineSpec = {
  schema_version: "avalanche.machine/v1",
  name: "review",
  key_fields: ["repo", "pr"],
  input_schema: {
    type: "object",
    properties: {
      repo: { type: "string" },
      pr: { type: "integer", minimum: 1 },
      priority: { type: "integer", minimum: 1, maximum: 5 },
      document: { $ref: "#/$defs/File" },
      workspace: { type: "object", additionalProperties: true },
      reviewer: { anyOf: [{ $ref: "#/$defs/Reviewer" }, { type: "null" }], default: null },
    },
    required: ["repo", "pr", "priority"],
    $defs: {
      File: { type: "object", properties: { kind: { const: "file" } } },
      Reviewer: {
        type: "object",
        properties: {
          name: { anyOf: [{ type: "string" }, { type: "null" }], default: null },
          team: { anyOf: [{ type: "string" }, { type: "null" }], default: null },
        },
      },
    },
  },
  initial: "review",
  states: {
    review: {
      initial: true,
      final: false,
      work: "review_work",
      defer: ["later"],
      timers: [],
      transitions: [
        {
          event: "amend",
          target: "review",
          payload_schema: {
            type: "object",
            properties: {
              note: { type: "string", minLength: 2 },
              score: { type: "integer", minimum: 0 },
              approved: { type: "boolean" },
              // R2: payloads carry File/Workspace values like run inputs.
              evidence: { anyOf: [{ $ref: "#/$defs/File" }, { type: "null" }], default: null },
              workspace: { type: "object", additionalProperties: true },
            },
            required: ["note", "score", "approved"],
            $defs: {
              File: { type: "object", properties: { kind: { const: "file" } } },
            },
          },
        },
        { event: "advance", target: "ready", payload_schema: null },
      ],
    },
    ready: {
      initial: false,
      final: false,
      work: "ready_work",
      defer: [],
      transitions: [{ event: "back", target: "review", payload_schema: null }],
      timers: [{ target: "closed", delay_seconds: 6 }],
    },
    closed: {
      initial: false,
      final: true,
      work: "cleanup",
      defer: [],
      transitions: [],
      timers: [],
    },
  },
  work_graphs: {},
};
const flow = FlowInfoMsg.create({
  name: "review",
  displayName: "Review machine",
  workflowId: "review",
  machineSpec: spec,
  inputDeclarationJson: JSON.stringify({
    type_name: "ReviewInput",
    json_schema: spec.input_schema,
    consumer_node_ids: [],
  }),
});
// docs/state-machines.md's pr_lifecycle, definition only: a back arc from a shared
// rank and three triggers (two events and a timer) into one state.
const lifecycleState = (
  work: string,
  transitions: [string, string][],
  extra: Partial<MachineSpec["states"][string]> = {},
) => ({
  work,
  initial: false,
  final: false,
  defer: [],
  timers: [],
  transitions: transitions.map(([event, target]) => ({ event, target, payload_schema: null })),
  ...extra,
});
const lifecycleSpec: MachineSpec = {
  schema_version: "avalanche.machine/v1",
  name: "pr_lifecycle",
  key_fields: ["repo", "number"],
  input_schema: {
    type: "object",
    properties: {
      repo: { type: "string" },
      number: { type: "integer" },
      head_sha: { type: "string" },
    },
    required: ["repo", "number", "head_sha"],
  },
  initial: "in_review",
  states: {
    in_review: lifecycleState(
      "review_round",
      [
        ["review_done_with_nits", "amend"],
        ["review_done", "ready_to_merge"],
      ],
      { initial: true },
    ),
    amend: lifecycleState("amend_round", [["amended", "in_review"]]),
    ready_to_merge: lifecycleState(
      "notify_ready",
      [
        ["merged", "closed"],
        ["closed_without_merge", "closed"],
      ],
      { timers: [{ target: "closed", delay_seconds: 2_592_000 }] },
    ),
    closed: lifecycleState("cleanup", [], { final: true }),
  },
  work_graphs: {},
};
const lifecycle = FlowInfoMsg.create({
  name: "pr_lifecycle",
  displayName: "PR lifecycle",
  workflowId: "pr_lifecycle",
  machineSpec: lifecycleSpec,
  inputDeclarationJson: JSON.stringify({
    type_name: "PR",
    json_schema: lifecycleSpec.input_schema,
    consumer_node_ids: [],
  }),
});
// A poller: its first state checks CI every 2 minutes without being left, and gives
// up after 12 hours. `?reactions` opens a run of it with reaction runs.
const pollerSpec: MachineSpec = {
  schema_version: "avalanche.machine/v1",
  name: "poller",
  key_fields: ["build"],
  input_schema: {
    type: "object",
    properties: { build: { type: "string" } },
    required: ["build"],
  },
  initial: "waiting_for_ci",
  states: {
    waiting_for_ci: lifecycleState("start_ci", [["ci_passed", "passed"]], {
      initial: true,
      timers: [{ target: "gave_up", delay_seconds: 43_200 }],
      reactions: [
        { work: "check_ci", interval_seconds: 120 },
        { work: "morning_report", cron: "0 9 * * 1-5" },
        {
          work: "triage",
          event: "comment",
          payload_schema: {
            type: "object",
            properties: { text: { type: "string" } },
            required: ["text"],
          },
        },
      ],
    }),
    passed: lifecycleState("announce", [], { final: true }),
    gave_up: lifecycleState("report_timeout", [], { final: true }),
  },
  work_graphs: {},
};
// A deployer whose `deploying` state releases a lock on the way out (an exit hook)
// and can go back to itself. `?exit` opens a run of it that left `deploying` twice:
// once after a successful exit hook, once after a failed one.
const deployerSpec: MachineSpec = {
  schema_version: "avalanche.machine/v1",
  name: "deployer",
  key_fields: ["release"],
  input_schema: {
    type: "object",
    properties: { release: { type: "string" } },
    required: ["release"],
  },
  initial: "deploying",
  states: {
    deploying: lifecycleState(
      "deploy",
      [
        ["retry", "deploying"],
        ["deployed", "live"],
      ],
      {
        initial: true,
        exit_work: "release_lock",
        timers: [{ target: "live", delay_seconds: 3600 }],
      },
    ),
    live: lifecycleState("announce", [], { final: true }),
  },
  work_graphs: {},
};
const deployer = FlowInfoMsg.create({
  name: "deployer",
  displayName: "Deployer",
  workflowId: "deployer",
  machineSpec: deployerSpec,
  inputDeclarationJson: JSON.stringify({
    type_name: "Release",
    json_schema: deployerSpec.input_schema,
    consumer_node_ids: [],
  }),
});
const poller = FlowInfoMsg.create({
  name: "poller",
  displayName: "CI poller",
  workflowId: "poller",
  machineSpec: pollerSpec,
  inputDeclarationJson: JSON.stringify({
    type_name: "Build",
    json_schema: pollerSpec.input_schema,
    consumer_node_ids: [],
  }),
});
const ordinary = FlowInfoMsg.create({
  name: "ordinary",
  displayName: "Ordinary flow",
  workflowId: "ordinary",
  nodeIds: ["fetch", "score", "notify"],
  graph: { fetch: { children: ["score"] }, score: { children: ["notify"] } },
  nodeTypes: { fetch: "step", score: "step", notify: "step" },
  displayNames: { fetch: "fetch", score: "score", notify: "notify" },
  standardStepDocstringLines: {
    fetch: "Load the document under review.",
    score: "Score the document.",
    notify: "Tell the reviewer.",
  },
  // A keyed flow (`key=("id",)`): its runs carry the key as their label, like machines.
  inputDeclarationJson: JSON.stringify({
    type_name: "DocumentInput",
    json_schema: { type: "object", properties: { id: { type: "string" } } },
    consumer_node_ids: ["fetch"],
  }),
});
/** The host's own scoped snapshot for one state entry: qualified steps, I/O, logs and .map. */
function stateEntrySnapshot(runId: string, entry: number, status: string): RunSnapshotMsg {
  const id = (name: string) => `e${entry}.${name}`;
  const output = (value: JsonValue) => ({
    inputs: [],
    output: { kind: "json" as const, typeName: "dict", value, truncated: false },
  });
  const now = Date.now() / 1000;
  const step = (name: string, extra: Partial<NodeSnapshotMsg> = {}) =>
    NodeSnapshotMsg.create({
      nodeId: id(name),
      name,
      nodeType: "step",
      status: "success",
      startedAt: now - 3,
      endedAt: now - 1,
      ...extra,
    });
  const interrupted = status === "indeterminate";
  return RunSnapshotMsg.create({
    operatorInstanceId: catalog.operatorInstanceId,
    asOfEventUlid: String(sequence).padStart(26, "0"),
    summary: RunSummaryMsg.create({ runId, workflowId: "review", status }),
    logPageToken: `logs:${runId}:${entry}`,
    expansions: interrupted ? {} : { [id("fanout")]: 2 },
    topology: WorkflowTopologyMsg.create(
      interrupted
        ? { nodeIds: [id("check")], nodeTypes: { [id("check")]: "step" } }
        : {
            nodeIds: [id("check"), id("fanout"), id("notify")],
            graph: {
              [id("check")]: { children: [id("fanout")] },
              [id("fanout")]: { children: [id("notify")] },
            },
            nodeTypes: {
              [id("check")]: "step",
              [id("fanout")]: "step",
              [id("notify")]: "step",
            },
            displayNames: {
              [id("check")]: "check",
              [id("fanout")]: "fanout",
              [id("notify")]: "notify",
            },
            mapSpecs: {
              [id("fanout")]: {
                mappedArgs: ["item"],
                broadcastArgs: [],
                maxItems: 0,
                inherited: false,
                failFast: true,
              },
            },
          },
    ),
    nodes: interrupted
      ? [step("check", { status: "indeterminate", attempt: 2, endedAt: 0 })]
      : [
          step("check", { attempt: 3, stepIo: output({ entry, score: 7 }) }),
          step("fanout"),
          ...[0, 1].map((index) =>
            step(`fanout[${index}]`, {
              mapParent: id("fanout"),
              mapIndex: index,
              stepIo: output({ item: index }),
            }),
          ),
          step("notify", { attempt: 1, stepIo: output({ sent: true }) }),
        ],
  });
}
/**
 * The host's snapshot of one reaction run or exit hook run: its own steps, qualified
 * `e<entry>.r<M>.` or `e<entry>.x.`.
 */
function reactionSnapshot(runId: string, run: MachineReactionRun): RunSnapshotMsg {
  const exit = run.hook === "exit";
  const work = exit
    ? "release_lock"
    : ["check_ci", "morning_report", "triage"][run.reaction ?? 0];
  const nodeId = exit ? `e${run.entry}.x.${work}` : `e${run.entry}.r${run.number}.${work}`;
  const status =
    run.outcome === "failed" ? "failed" : run.outcome === "succeeded" ? "success" : "running";
  return RunSnapshotMsg.create({
    operatorInstanceId: catalog.operatorInstanceId,
    asOfEventUlid: String(sequence).padStart(26, "0"),
    summary: RunSummaryMsg.create({ runId, workflowId: "poller", status }),
    logPageToken: `logs:${runId}:${run.entry}:${exit ? "x" : `r${run.number}`}`,
    topology: WorkflowTopologyMsg.create({
      nodeIds: [nodeId],
      nodeTypes: { [nodeId]: "step" },
      displayNames: { [nodeId]: work },
    }),
    nodes: [
      NodeSnapshotMsg.create({
        nodeId,
        name: work,
        nodeType: "step",
        status,
        startedAt: run.started_at,
        endedAt: run.ended_at ?? 0,
        error: run.outcome === "failed" ? "CI API answered 503" : undefined,
        stepIo:
          run.outcome === "succeeded"
            ? {
                inputs: [],
                output: {
                  kind: "json" as const,
                  typeName: "dict",
                  value: { reaction: run.number, ci: "running" },
                  truncated: false,
                },
              }
            : undefined,
      }),
    ],
  });
}
const catalog = CatalogSnapshotMsg.create({
  operatorInstanceId: "machine-browser",
  revision: "1",
  asOfEventUlid: "00000000000000000000000001",
  workflows: [flow, ordinary, lifecycle, poller, deployer],
});
const calls: { method: string; args: JsonValue[] }[] = [];
const instances = new Map<string, MachineInstance>();
const entries = new Map<string, Map<number, MachineStateEntry>>();
const facts = new Map<string, MachineStateEntryEvent[]>();
/** Reaction runs per `${runId}:${entry}`, oldest first. */
const reactionRuns = new Map<string, MachineReactionRun[]>();
const receipts = new Map<string, MachineEventReceipt>();
const runs = new Map<string, RunSummaryMsg>();
const updates: OperatorUpdate[] = [];
let sequence = 1;
function publish(change: OperatorUpdate["change"]) {
  updates.push(
    OperatorUpdate.create({ eventUlid: String(++sequence).padStart(26, "0"), change }),
  );
}
// `?host`: a host with its own run vocabulary (queue/admission statuses, 64-hex
// receipt ids) whose first snapshot arrives late, behind the host's loading fallback.
// It reports no terminal seals, deferred events or receipts.
const foreignHost = new URLSearchParams(location.search).has("host");
let failSend = !foreignHost;
let failRead = false;

function record(method: string, ...args: JsonValue[]) {
  calls.push({ method, args });
}
function instance(runId: string) {
  const result = instances.get(runId);
  if (!result) throw new Error("Machine run not found");
  return result;
}
function enter(
  runId: string,
  state: string,
  source: MachineTransition["source"],
  event: string | null,
) {
  const item = instance(runId);
  const previous = entries.get(runId)!.get(item.entry)!;
  const now = Date.now() / 1000;
  const transition: MachineTransition = {
    from: item.state!,
    to: state,
    entry: item.entry,
    event,
    source,
  };
  previous.left_at = now;
  previous.disposition = "archived";
  previous.transition = transition;
  item.entry++;
  item.state = state;
  item.status = source === "cancel" ? "cancelled" : state === "closed" ? "final" : "waiting";
  item.finished = state === "closed";
  item.reason = null;
  item.accepts = spec.states[state].transitions.map((t) => t.event);
  item.due = state === "ready" ? now + 6 : null;
  entries.get(runId)!.set(item.entry, {
    snapshot: stateEntrySnapshot(runId, item.entry, "success"),
    entry: item.entry,
    state,
    entered_at: now,
    left_at: null,
    disposition: "current",
    transition: null,
    catalog_revision: String(item.entry + 10),
    nodes: {
      [`e${item.entry}.check`]: {
        state: "succeeded",
        kind: "step",
        deps: [],
        g: 2,
        attempts: 3,
      },
      [`e${item.entry}.notify`]: {
        state: "succeeded",
        kind: "step",
        deps: [`e${item.entry}.check`],
        g: 0,
        attempts: 1,
      },
    },
  });
  const summary = runs.get(runId)!;
  summary.status = source === "cancel" ? "cancelled" : item.finished ? "succeeded" : "waiting";
  summary.revision = String(item.entry);
  publish({
    oneofKind: "runStatusChanged",
    runStatusChanged: {
      runId,
      status: summary.status,
      revision: summary.revision,
      startedAt: summary.startedAt,
      endedAt: item.finished ? now : 0,
    },
  });
  if (state === "ready") {
    const entry = item.entry;
    setTimeout(() => {
      if (item.entry === entry && !item.finished) enter(runId, "closed", "timer", null);
    }, 6000);
  }
}
function page<T>(items: T[], request?: MachinePageRequest) {
  const offset = request?.cursor ? Number(request.cursor) : 0;
  const count = request?.limit ?? 25;
  return {
    items: items.slice(offset, offset + count),
    next_cursor: offset + count < items.length ? String(offset + count) : null,
  };
}

class FakeOperatorApi implements OperatorApi {
  async getCatalog() {
    return catalog;
  }
  async loadBaseline() {
    record("baseline");
    return {
      catalog,
      asOfEventUlid: String(sequence).padStart(26, "0"),
      runs: structuredClone([...runs.values()]),
    };
  }
  async getWorkflowNodeSource() {
    return "def work():\n    return 42";
  }
  async getLatestRunSnapshot(runId: string) {
    record("snapshot", runId);
    // The foreign host answers slowly: the page renders before this first snapshot.
    if (foreignHost) await new Promise((resolve) => setTimeout(resolve, 800));
    // Retention removed the history; the summary (status, label) stays readable.
    if (runs.get(runId)?.expired)
      return RunSnapshotMsg.create({
        operatorInstanceId: catalog.operatorInstanceId,
        asOfEventUlid: String(sequence).padStart(26, "0"),
        summary: structuredClone(runs.get(runId)),
      });
    return RunSnapshotMsg.create({
      operatorInstanceId: catalog.operatorInstanceId,
      asOfEventUlid: String(sequence).padStart(26, "0"),
      summary: structuredClone(
        runs.get(runId) ??
          RunSummaryMsg.create({ runId, workflowId: "ordinary", status: "succeeded" }),
      ),
      logPageToken: instances.has(runId) ? "" : `flowlogs:${runId}`,
      topology: WorkflowTopologyMsg.create(
        instances.has(runId)
          ? {}
          : {
              nodeIds: ordinary.nodeIds,
              graph: ordinary.graph,
              nodeTypes: ordinary.nodeTypes,
              displayNames: ordinary.displayNames,
              standardStepDocstringLines: ordinary.standardStepDocstringLines,
              inputDeclarationJson: ordinary.inputDeclarationJson,
            },
      ),
      nodes: instances.has(runId)
        ? []
        : ordinary.nodeIds.map((nodeId, index) =>
            NodeSnapshotMsg.create({
              nodeId,
              name: nodeId,
              nodeType: "step",
              status: "success",
              startedAt: (runs.get(runId)?.startedAt ?? 0) + index,
              endedAt: (runs.get(runId)?.startedAt ?? 0) + index + 1,
              stepIo: {
                inputs: [],
                output: {
                  kind: "json",
                  typeName: "dict",
                  value: { step: nodeId },
                  truncated: false,
                },
              },
            }),
          ),
    });
  }
  async *streamUpdates(_operator: string, _after: string, signal?: AbortSignal) {
    let index = updates.length;
    while (!signal?.aborted) {
      while (index < updates.length) {
        yield OperatorUpdateEnvelope.create({
          operatorInstanceId: catalog.operatorInstanceId,
          payload: { oneofKind: "update", update: updates[index++] },
        });
      }
      await new Promise<void>((resolve) => setTimeout(resolve, 25));
    }
  }
  async listLogPage(request: LogPageRequest) {
    const [scope, runId, entry] = request.pageToken.split(":");
    record("logs", runId ?? "", Number(entry));
    if (scope === "flowlogs")
      return {
        operatorInstanceId: request.expectedOperatorInstanceId,
        asOfEventUlid: request.expectedAsOfEventUlid,
        records: [
          LogRecordDescriptorMsg.create({
            sequence: "1",
            timestamp: Date.now() / 1000,
            level: "INFO",
            nodeId: "fetch",
            sizeBytes: "18",
            bodyToken: "log:flow",
          }),
        ],
        nextCursor: "",
        nextPageToken: "",
      };
    return {
      operatorInstanceId: request.expectedOperatorInstanceId,
      asOfEventUlid: request.expectedAsOfEventUlid,
      records: entry
        ? [
            LogRecordDescriptorMsg.create({
              sequence: "1",
              timestamp: Date.now() / 1000,
              level: "INFO",
              nodeId: `e${entry}.check`,
              sizeBytes: "32",
              bodyToken: `log:${entry}`,
            }),
          ]
        : [],
      nextCursor: "",
      nextPageToken: "",
    };
  }
  async listRunWaits(runId: string, entry?: number): Promise<WaitCard[]> {
    record("waits", runId, entry ?? null);
    const item = instances.get(runId);
    if (!item) return [];
    // Without a state entry, the run's waits of every state entry (as the local operator lists them).
    if (entry === undefined) {
      const entries = Array.from({ length: item.entry }, (_, index) => index + 1);
      return (
        await Promise.all(entries.map((each) => this.stateEntryWaits(item, each)))
      ).flat();
    }
    return this.stateEntryWaits(item, entry);
  }
  private async stateEntryWaits(
    item: { entry: number; finished: boolean },
    entry: number,
  ): Promise<WaitCard[]> {
    if (entry < 2) return [];
    const current = entry === item.entry && !item.finished;
    return [
      {
        nodeId: `e${entry}.approve`,
        kind: "decision",
        state: current ? "waiting" : "resolved",
        schema: {
          type: "object",
          properties: { approve: { type: "boolean" } },
          required: ["approve"],
        },
        prompt: `Approve entry ${entry}?`,
        show: { entry },
        audit: current
          ? undefined
          : { outcome: { approve: true }, reason: "reviewed in proof", at: Date.now() / 1000 },
      },
    ];
  }
  async listAgentEventPage() {
    return {
      operatorInstanceId: catalog.operatorInstanceId,
      asOfEventUlid: catalog.asOfEventUlid,
      runId: "",
      nodeId: "",
      records: [],
      nextCursor: "",
      nextPageToken: "",
    };
  }
  async listClassifierEventPage() {
    return {
      operatorInstanceId: catalog.operatorInstanceId,
      asOfEventUlid: catalog.asOfEventUlid,
      runId: "",
      nodeId: "",
      records: [],
      nextCursor: "",
      nextPageToken: "",
    };
  }
  async listRunEvaluations() {
    return [];
  }
  async readJsonDetail() {
    return null;
  }
  async readTextDetail(token: string) {
    if (token === "log:flow") return "fetched document\n";
    return token.startsWith("log:") ? `entry ${token.slice(4)} check finished\n` : "";
  }
  async cancelRun(runId: string) {
    if (!instances.has(runId)) {
      record("flow-cancel");
      return;
    }
    // A waiting instance closes through the normal run cancel.
    record("cancel", runId);
    enter(runId, "closed", "cancel", null);
  }
  async setScheduleEnabled() {
    return ordinary;
  }
  async getMachineInstance(runId: string) {
    record("get", runId);
    if (failRead) {
      throw new Error("Fixture transient read failure");
    }
    return structuredClone(instance(runId));
  }
  async getMachineHistory(runId: string, request?: MachinePageRequest) {
    record("history", runId, request?.cursor ?? null);
    return structuredClone(
      page(
        [...entries.get(runId)!.values()]
          .flatMap((entry) => (entry.transition ? [entry.transition] : []))
          .reverse(),
        request,
      ),
    );
  }
  async getMachineStateEntry(runId: string, entry: number) {
    record("entry", runId, entry);
    const result = entries.get(runId)?.get(entry);
    if (!result) throw new Error("State entry unavailable");
    return structuredClone(result);
  }
  async listMachineReactionRuns(runId: string, entry: number, request?: MachinePageRequest) {
    record("reactions", runId, entry, request?.cursor ?? null);
    // Newest first; the cursor pages back to older runs.
    return structuredClone(
      page([...(reactionRuns.get(`${runId}:${entry}`) ?? [])].reverse(), request),
    );
  }
  async getMachineExitRun(runId: string, entry: number) {
    record("exit", runId, entry);
    const run = entries.get(runId)?.get(entry)?.exit;
    if (!run) throw new Error("Exit hook run unavailable");
    const snapshot = reactionSnapshot(runId, run);
    return structuredClone({
      ...run,
      snapshot,
      nodes: Object.fromEntries(
        snapshot.nodes.map((node) => [
          node.nodeId,
          { state: node.status, kind: "step", deps: [], g: 0, attempts: 1 },
        ]),
      ),
    });
  }
  async getMachineReactionRun(runId: string, entry: number, reaction: number) {
    record("reaction", runId, entry, reaction);
    const run = reactionRuns.get(`${runId}:${entry}`)?.find((item) => item.number === reaction);
    if (!run) throw new Error("Reaction run unavailable");
    const snapshot = reactionSnapshot(runId, run);
    return structuredClone({
      ...run,
      snapshot,
      nodes: Object.fromEntries(
        snapshot.nodes.map((node) => [
          node.nodeId,
          { state: node.status, kind: "step", deps: [], g: 0, attempts: 1 },
        ]),
      ),
    });
  }
  async getMachineStateEntryEvents(runId: string, entry: number, request?: MachinePageRequest) {
    record("facts", runId, entry, request?.cursor ?? null);
    if (instances.get(runId)?.machine === "poller")
      return {
        items: structuredClone(facts.get(`${runId}:${entry}`) ?? []),
        next_cursor: null,
      };
    // The first archived window is legitimately empty but still advances.
    // (Not once a send recorded facts for the state entry: those read on the first page.)
    if (entry === 1 && request?.cursor === undefined && !facts.has(`${runId}:${entry}`))
      return { items: [], next_cursor: "facts-2" };
    return {
      items: structuredClone(
        facts.get(`${runId}:${entry}`) ?? [
          {
            tseq: 1,
            at: Date.now() / 1000,
            status: "ignored" as const,
            event: "irrelevant",
            receipt_id: "ignored-1",
            source: "external" as const,
          },
          {
            tseq: 2,
            at: Date.now() / 1000,
            status: "dropped" as const,
            event: "later",
            receipt_id: "drop-1",
            source: "external" as const,
          },
        ],
      ),
      next_cursor: null,
    };
  }
  async stageInputFile(file: File, target: InputFileTarget) {
    record(
      "stage",
      target.workflow,
      target.field,
      target.event ?? null,
      file.name,
      await file.text(),
    );
    return {
      name: file.name,
      mediaType: file.type,
      sizeBytes: file.size,
      sha256: "25c6fc35afa1d0990da2ab9bded19e53184cc29a14e1e19c440122c8b1fe3c88",
      objectUri: "",
      objectKey: "",
      inlineBytes: new Uint8Array(await file.arrayBuffer()),
    };
  }
  async startRun(
    machine: string,
    input?: Record<string, unknown>,
    inputFiles?: InputFileAttachment[],
  ) {
    if (machine !== "review") {
      record("flow-start", machine, JSON.parse(JSON.stringify(input ?? null)));
      // R4 for keyed flows: an existing key returns its run, new input ignored.
      const label = typeof input?.id === "string" ? runKeyLabel([input.id]) : undefined;
      const existing = [...runs.values()].find(
        (run) => label !== undefined && run.workflowId === machine && run.label === label,
      );
      if (existing) return existing.runId;
      const runId = `flow-${runs.size + 1}`;
      const now = Date.now() / 1000;
      const summary = RunSummaryMsg.create({
        runId,
        workflowId: machine,
        flowName: machine,
        label,
        status: "succeeded",
        createdSequence: String(runs.size + 1),
        revision: "1",
        triggeredAt: now,
        startedAt: now,
        endedAt: now + 4,
      });
      runs.set(runId, summary);
      publish({
        oneofKind: "runCreated",
        runCreated: { summary: structuredClone(summary), nodes: [] },
      });
      return runId;
    }
    const parsed = input ?? {};
    if (
      typeof parsed.repo !== "string" ||
      typeof parsed.pr !== "number" ||
      typeof parsed.priority !== "number"
    )
      throw new Error("Machine input requires repo, pr and priority");
    const key = [parsed.repo, parsed.pr];
    record(
      "run-start",
      machine,
      JSON.parse(JSON.stringify(parsed)),
      (inputFiles ?? []).map((file) => ({
        field: file.fieldName,
        name: file.name,
        bytes: Array.from(file.inlineBytes ?? []),
      })),
    );

    const existing = [...instances.values()].find(
      (item) => JSON.stringify(item.key) === JSON.stringify(key),
    );
    if (existing) return existing.run_id;
    const run_id = `machine-${instances.size + 1}`;
    const item: MachineInstance = {
      machine,
      key,
      run_id,
      deployment_id: "",
      state: "review",
      // What the local operator reports after a restart interrupted the entry's work.
      status: "waiting",
      reason: "outcome_unknown",
      entry: 1,
      version: 1,
      accepts: ["amend", "advance"],
      due: null,
      finished: false,
      machine_spec: spec,
      // The foreign host omits the optional deferred-events and receipts capability.
      ...(foreignHost
        ? {}
        : {
            pending_events: [
              { event: "later", receipt_id: "pending-1", payload: { note: "deferred" } },
            ],
            receipts: [],
          }),
    };
    instances.set(run_id, item);
    entries.set(
      run_id,
      new Map([
        [
          1,
          {
            entry: 1,
            state: "review",
            snapshot: stateEntrySnapshot(run_id, 1, "indeterminate"),
            entered_at: Date.now() / 1000,
            left_at: null,
            disposition: "indeterminate",
            transition: null,
            catalog_revision: "10",
            nodes: {
              "e1.check": { kind: "step", state: "indeterminate", deps: [], g: 1, attempts: 2 },
            },
          },
        ],
      ]),
    );
    const summary = RunSummaryMsg.create({
      runId: run_id,
      workflowId: machine,
      flowName: machine,
      label: runKeyLabel(key),
      status: "waiting",
      createdSequence: String(instances.size),
      revision: "1",
      triggeredAt: Date.now() / 1000,
    });
    runs.set(run_id, summary);
    publish({
      oneofKind: "runCreated",
      runCreated: { summary: structuredClone(summary), nodes: [] },
    });
    return run_id;
  }
  async sendMachineEvent(
    runId: string,
    event: string,
    payload: JsonValue,
    idempotencyKey: string,
    inputFiles?: InputFileAttachment[],
  ) {
    record(
      "send",
      runId,
      event,
      payload,
      idempotencyKey,
      (inputFiles ?? []).map((file) => ({
        field: file.fieldName,
        name: file.name,
        bytes: Array.from(file.inlineBytes ?? []),
      })),
    );
    // Files bind before the receipt: an unknown payload field is refused, not dropped.
    const current = instances.get(runId)?.machine_spec?.states[instance(runId).state!];
    const reaction = current?.reactions?.findIndex((item) => item.event === event) ?? -1;
    const declared = (
      reaction >= 0
        ? current!.reactions![reaction].payload_schema
        : spec.states[instance(runId).state!]?.transitions.find((t) => t.event === event)
            ?.payload_schema
    )?.properties;
    for (const file of inputFiles ?? [])
      if (!declared || !Object.hasOwn(declared, file.fieldName))
        throw new Error(`Event ${event} declares no payload field ${file.fieldName}`);
    const prior = receipts.get(idempotencyKey);
    if (prior) return { ...prior, duplicate: true };
    const item = instance(runId);
    if (
      event === "amend" &&
      (payload === null ||
        Array.isArray(payload) ||
        typeof payload !== "object" ||
        typeof payload.note !== "string" ||
        typeof payload.score !== "number" ||
        typeof payload.approved !== "boolean")
    )
      throw new Error("Payload did not satisfy the event schema");
    const result: MachineEventReceipt = {
      receipt_id: foreignHost
        ? (receipts.size + 1).toString(16).padStart(64, "c")
        : `receipt-${receipts.size + 1}`,
      key: event,
      accepted_at: Date.now() / 1000,
      // The current state's `defer=` names are buffered and acknowledged as accepted.
      status:
        item.accepts.includes(event) ||
        reaction >= 0 ||
        (current ?? spec.states[item.state!]!).defer.includes(event)
          ? "accepted"
          : "ignored",
      duplicate: false,
    };
    receipts.set(idempotencyKey, result);
    item.receipts?.push(result);
    // The state entry's event facts accumulate (a later send never erases an earlier fact).
    const atStateEntry = item.entry;
    const stateEntryFacts = facts.get(`${runId}:${atStateEntry}`) ?? [];
    facts.set(`${runId}:${atStateEntry}`, [
      ...stateEntryFacts,
      {
        tseq: stateEntryFacts.length + 1,
        at: result.accepted_at,
        status: result.status,
        event,
        receipt_id: result.receipt_id,
        source: "external",
      },
    ]);
    if (reaction >= 0) {
      // The state handles it with a reaction: a new reaction run, no transition.
      const started = reactionRuns.get(`${runId}:${atStateEntry}`) ?? [];
      started.push({
        entry: atStateEntry,
        hook: "reaction",
        number: started.length + 1,
        reaction,
        tick_at: null,
        receipt_id: result.receipt_id,
        started_at: result.accepted_at + 0.1,
        ended_at: result.accepted_at + 1.3,
        outcome: "succeeded",
        skipped_ticks: 0,
        returned_event: null,
      });
      reactionRuns.set(`${runId}:${atStateEntry}`, started);
      const summary = runs.get(runId)!;
      summary.revision = String(Number(summary.revision || "0") + 1);
      publish({
        oneofKind: "runStatusChanged",
        runStatusChanged: {
          runId,
          status: summary.status,
          revision: summary.revision,
          startedAt: summary.startedAt,
          endedAt: 0,
        },
      });
    } else if (result.status === "accepted" && !item.accepts.includes(event))
      item.pending_events?.push({ event, receipt_id: result.receipt_id, payload });
    else if (result.status === "accepted")
      enter(
        runId,
        spec.states[item.state!].transitions.find((t) => t.event === event)!.target,
        "external",
        event,
      );
    // Simulate a committed send whose response was lost. Retrying must use the same key.
    if (failSend) {
      failSend = false;
      throw new Error("Fixture lost response; retry the same payload");
    }
    return structuredClone(result);
  }
  async retryMachineStateEntry(runId: string) {
    record("retry", runId);
    enter(runId, instance(runId).state!, "internal", null);
  }
  async fireNextMachineTimer(runId: string) {
    record("fire", runId);
    enter(runId, "closed", "timer", null);
  }
}

const api: OperatorApi = new FakeOperatorApi();
const params = new URLSearchParams(location.search);
const readOnly = params.has("readonly");
const expired = params.has("expired");
if (expired) {
  // R5: a finished machine run and a keyed flow run whose history expired by run
  // policy. Their run, status and key label stay; history reads back `expired`.
  await api.startRun("review", { repo: "acme/api", pr: 7, priority: 1 });
  enter("machine-1", "closed", "external", "advance");
  for (const entry of entries.get("machine-1")!.values()) {
    entry.disposition = "expired";
    delete entry.snapshot;
    entry.nodes = {};
  }
  runs.get("machine-1")!.expired = true;
  await api.startRun("ordinary", { id: "doc-3" });
  runs.get("flow-2")!.expired = true;
  calls.length = 0;
}
const withReactions = params.has("reactions");
if (withReactions) {
  // A poller in its first state for a little over four hours: 127 reaction runs,
  // one every 2 minutes, with a failed one, an interrupted one, one that followed
  // two skipped ticks, and the latest still running.
  const now = Date.now() / 1000;
  const entered = now - 127 * 120 - 45;
  const outcomes: Record<number, MachineReactionRun["outcome"]> = {
    96: "interrupted",
    120: "failed",
    127: null,
  };
  // The comment event that reaction run 122 handled, with its send receipt.
  const commentReceipt: MachineEventReceipt = {
    receipt_id: "c0ffee42-comment",
    key: "comment-1",
    accepted_at: entered + 122 * 120,
    status: "accepted",
    duplicate: false,
  };
  facts.set("machine-1:1", [
    {
      tseq: 1,
      at: commentReceipt.accepted_at,
      status: "accepted",
      event: "comment",
      receipt_id: commentReceipt.receipt_id,
      source: "external",
    },
  ]);
  reactionRuns.set(
    "machine-1:1",
    Array.from({ length: 127 }, (_, index): MachineReactionRun => {
      const number = index + 1;
      const tick = entered + number * 120;
      const outcome = number in outcomes ? outcomes[number] : "succeeded";
      return {
        entry: 1,
        hook: "reaction",
        number,
        // One run of the cron reaction and one of the event reaction among the
        // interval's.
        reaction: number === 124 ? 1 : number === 122 ? 2 : 0,
        tick_at: number === 122 ? null : tick,
        receipt_id: number === 122 ? commentReceipt.receipt_id : null,
        started_at: tick + 0.2,
        ended_at: outcome === null ? null : tick + 1.6,
        outcome,
        skipped_ticks: number === 125 ? 2 : 0,
        returned_event: null,
      };
    }),
  );
  instances.set("machine-1", {
    machine: "poller",
    key: ["build-42"],
    run_id: "machine-1",
    deployment_id: "",
    state: "waiting_for_ci",
    status: "waiting",
    entry: 1,
    version: 1,
    // As the local operator lists them: the transition's event, then the reaction's.
    accepts: ["ci_passed", "comment"],
    due: entered + 43_200,
    next_tick: now + 75,
    finished: false,
    machine_spec: pollerSpec,
    pending_events: [],
    receipts: [commentReceipt],
  });
  entries.set(
    "machine-1",
    new Map([
      [
        1,
        {
          entry: 1,
          state: "waiting_for_ci",
          snapshot: stateEntrySnapshot("machine-1", 1, "success"),
          entered_at: entered,
          left_at: null,
          disposition: "current",
          transition: null,
          catalog_revision: "11",
          nodes: {},
        },
      ],
    ]),
  );
  runs.set(
    "machine-1",
    RunSummaryMsg.create({
      runId: "machine-1",
      workflowId: "poller",
      flowName: "poller",
      label: runKeyLabel(["build-42"]),
      status: "waiting",
      createdSequence: "1",
      revision: "1",
      triggeredAt: entered,
      startedAt: entered,
    }),
  );
}
if (params.has("exit")) {
  // machine-3: `deploying` entered three times. Entries 1 and 2 left it on `retry`,
  // after their exit hook ran: it succeeded the first time and failed the second.
  const now = Date.now() / 1000;
  const start = now - 600;
  const exitRun = (entry: number, at: number, outcome: "succeeded" | "failed") => ({
    entry,
    hook: "exit" as const,
    number: 1,
    reaction: null,
    tick_at: null,
    receipt_id: null,
    started_at: at,
    ended_at: at + 2.4,
    outcome,
    skipped_ticks: 0,
    returned_event: null,
  });
  const left = (entry: number, at: number) => ({
    entry,
    state: "deploying",
    snapshot: stateEntrySnapshot("machine-3", entry, "success"),
    entered_at: at,
    left_at: at + 120 + 2.5,
    disposition: "retained" as const,
    transition: {
      from: "deploying",
      to: "deploying",
      entry,
      event: "retry",
      source: "external" as const,
    },
    catalog_revision: "21",
    nodes: {},
    exit: exitRun(entry, at + 120, entry === 1 ? "succeeded" : "failed"),
  });
  entries.set(
    "machine-3",
    new Map<number, MachineStateEntry>([
      [1, left(1, start)],
      [2, left(2, start + 200)],
      [
        3,
        {
          entry: 3,
          state: "deploying",
          snapshot: stateEntrySnapshot("machine-3", 3, "success"),
          entered_at: start + 400,
          left_at: null,
          disposition: "current",
          transition: null,
          catalog_revision: "21",
          nodes: {},
        },
      ],
    ]),
  );
  instances.set("machine-3", {
    machine: "deployer",
    key: ["v42"],
    run_id: "machine-3",
    deployment_id: "",
    state: "deploying",
    status: "waiting",
    entry: 3,
    version: 1,
    accepts: ["retry", "deployed"],
    due: null,
    finished: false,
    machine_spec: deployerSpec,
    pending_events: [],
    receipts: [],
  });
  runs.set(
    "machine-3",
    RunSummaryMsg.create({
      runId: "machine-3",
      workflowId: "deployer",
      flowName: "deployer",
      label: runKeyLabel(["v42"]),
      status: "waiting",
      createdSequence: "3",
      revision: "1",
      triggeredAt: start,
      startedAt: start,
    }),
  );
}
if (readOnly) {
  await api.startRun("review", { repo: "acme/api", pr: 1, priority: 1 });
  calls.length = 0;
  Object.assign(api, {
    sendMachineEvent: undefined,
    retryMachineStateEntry: undefined,
    fireNextMachineTimer: undefined,
  });
}
if (foreignHost) {
  // All hosts publish the shared human vocabulary.
  // machine-1 is admitted (a state entry executing); machine-2 already closed.
  await api.startRun("review", { repo: "acme/api", pr: 8, priority: 1 });
  runs.get("machine-1")!.status = "running";
  await api.startRun("review", { repo: "acme/api", pr: 9, priority: 1 });
  enter("machine-2", "closed", "external", "advance");
  calls.length = 0;
}
/** A host change the run page learns only from the update stream (a new revision). */
function touch(runId: string) {
  const summary = runs.get(runId)!;
  summary.revision = String(Number(summary.revision) + 1);
  publish({
    oneofKind: "runStatusChanged",
    runStatusChanged: {
      runId,
      status: summary.status,
      revision: summary.revision,
      startedAt: summary.startedAt,
      endedAt: summary.endedAt,
    },
  });
}
declare global {
  interface Window {
    machineHarness: {
      calls: typeof calls;
      failNextRead: () => void;
      recoverRead: () => void;
      touch: (runId: string) => void;
    };
  }
}
window.machineHarness = {
  calls,
  touch,
  failNextRead: () => {
    failRead = true;
  },
  recoverRead: () => {
    failRead = false;
  },
};
function App() {
  const [selectedRunId, select] = useState<string | undefined>(
    readOnly || expired || withReactions ? "machine-1" : (params.get("run") ?? undefined),
  );
  const [workflowId, setWorkflow] = useState(
    params.get("workflow") ?? (withReactions ? "poller" : "review"),
  );
  return (
    <div className="avalanche-operator-ui h-screen bg-canvas text-ink">
      <nav className="flex h-10 gap-4 border-b border-line px-4 text-xs">
        <button
          data-testid="machine-nav"
          onClick={() => {
            setWorkflow("review");
            select(undefined);
          }}
        >
          Machine
        </button>
        <button
          data-testid="flow-nav"
          onClick={() => {
            setWorkflow("ordinary");
            select(undefined);
          }}
        >
          Flow
        </button>
      </nav>
      <div style={{ height: "calc(100vh - 40px)" }}>
        <WorkflowWorkspace
          api={api}
          workflowId={workflowId}
          navigation={{ selectedRunId, onSelectRun: select }}
          runActionsEnabled={!readOnly}
          loadingFallback={
            foreignHost ? <p data-testid="host-loading">Loading run…</p> : undefined
          }
        />
      </div>
    </div>
  );
}
createRoot(document.getElementById("root")!).render(<App />);
