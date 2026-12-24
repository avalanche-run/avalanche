import type { JsonSchema, JsonValue } from "./stepInterface";
import type { RunSnapshotMsg } from "./model";

export type { JsonSchema, JsonValue } from "./stepInterface";
export type MachineKey = JsonValue[];
export interface MachineSpec {
  schema_version: "avalanche.machine/v1";
  name: string;
  input_schema: JsonSchema;
  key_fields: string[];
  initial: string;
  states: Record<string, MachineState>;
  work_graphs: Record<string, MachineWorkGraph>;
}
export interface MachineState {
  /** The entry hook's work graph; absent for a state with no entry hook. */
  work?: string;
  initial: boolean;
  final: boolean;
  defer: string[];
  transitions: { event: string; target: string; payload_schema: JsonSchema | null }[];
  timers: { delay_seconds: number; target: string }[];
  /** The exit hook's work graph; absent for a state with none. */
  exit_work?: string;
  /** Work the state runs without being left; absent for a state with none. */
  reactions?: MachineReaction[];
  /** A decision state: it runs no work, asks for an answer and leaves by its route. */
  decision?: MachineDecision;
}
/** A decision state's card and ways out: one transition per route value. */
export interface MachineDecision {
  /** The decision's wait spec (`kind: "decision"`, prompt, `schema_`, timeout). */
  wait: Record<string, JsonValue>;
  /** The answer field whose value names the way out. */
  route: string;
  /** That field's values, as the state's transition events. */
  routes: string[];
}
/** One reaction: its work graph and exactly one trigger. */
export interface MachineReaction {
  work: string;
  interval_seconds?: number;
  cron?: string;
  event?: string;
  payload_schema?: JsonSchema | null;
}
export interface MachineWorkGraph {
  node_ids: string[];
  graph: Record<string, string[]>;
  node_slugs: Record<string, string>;
  node_types: Record<string, string>;
  node_policies: Record<string, { retries: number; on_uncertain: string }>;
  node_waits: Record<string, JsonValue>;
  map_specs?: Record<string, JsonValue>;
  node_emits: Record<string, string[]>;
  node_output_schemas?: Record<string, JsonSchema>;
  emits: string[];
  output_node_id: string | null;
  output_schema: JsonSchema | null;
}
/** Public machine fields use the HTTP model's spelling, not protobuf camel case. */
export interface MachineTransition {
  from: string;
  to: string | null;
  event: string | null;
  source: "internal" | "external" | "timer" | "cancel";
  entry: number;
}
export interface MachineInstance {
  machine: string;
  key: MachineKey;
  run_id: string;
  deployment_id: string;
  status: string;
  state: string | null;
  entry: number;
  version: 1;
  accepts: string[];
  /** Absolute Unix seconds, never a relative delay. */
  due: number | null;
  /** Absolute Unix seconds of the current state's next tick; absent when it has none. */
  next_tick?: number | null;
  finished: boolean;
  /**
   * Why the host holds this unfinished run, when it does (local operator):
   * `outcome_unknown` when the state's work stopped before any step reported an
   * outcome (an operator restart, or its code would not load); a failed step fails
   * the run instead. `state_missing`
   * when the loaded definition no longer has the run's state. The run's status
   * stays `waiting`; the reason is the only sign.
   */
  reason?: string | null;
  /** Why the current entry's work could not start (local operator), with `outcome_unknown`. */
  error?: string | null;
  /** Host-resolved definition for this run (pinned for deployment-based hosts). */
  machine_spec?: MachineSpec;
  /** Local operator extension; receipt admission is distinct from later event facts. */
  /** `payload` is omitted by hosts that keep event payloads out of the run read (Delta). */
  pending_events?: { event: string; receipt_id: string; payload?: JsonValue }[];
  receipts?: MachineEventReceipt[];
  /** A retry from a state entry: the run and entry this run was started from. */
  retry_of?: MachineRetryLink | null;
  /** The run that retried this one from a state entry, and that entry. */
  retried_by?: MachineRetryLink | null;
}
export interface MachineRetryLink {
  run_id: string;
  entry: number;
}
/** Statuses whose machine run can be retried from a state entry (the fresh-start rule). */
export const MACHINE_RETRY_FROM_STATUSES = new Set(["failed", "cancelled"]);
/** The held runs a person resumes with a retry of the state entry, by host reason. */
export const MACHINE_HELD_REASONS: Record<string, { title: string; detail: string }> = {
  outcome_unknown: {
    title: "Interrupted",
    detail:
      "the state's work stopped before reporting an outcome (the operator restarted or its code did not load); retry the entry or cancel the run",
  },
  state_missing: {
    title: "Needs attention",
    detail: "this state is not in the current definition; restore it, then retry the entry",
  },
};
/** The entry of `MACHINE_HELD_REASONS` for an unfinished run the host holds. */
export function machineHeld(instance: MachineInstance) {
  if (instance.finished || !instance.reason) return undefined;
  if (instance.reason === "outcome_unknown" && instance.error)
    return {
      title: "Could not start",
      detail: `${instance.error}. Fix it, then retry the entry, or cancel the run`,
    };
  return MACHINE_HELD_REASONS[instance.reason];
}
export interface MachineStateEntryNode {
  state: string;
  kind: string;
  deps: string[];
  g: number;
  attempts: number;
}
/** The status of an entry hook, from its own steps in the state entry's record. */
export function stepsStatus(nodes: Record<string, MachineStateEntryNode>): string | undefined {
  const states = Object.values(nodes).map((node) => node.state);
  const some = (...of: string[]) => states.some((state) => of.includes(state));
  if (states.length === 0) return undefined;
  if (some("failed")) return "failed";
  // The host lost the step and cannot say how it ended.
  if (some("indeterminate")) return "indeterminate";
  if (some("running", "waiting", "queued", "admitted")) return "running";
  if (some("cancelled")) return "cancelled";
  // Steps not started yet: the hook runs once one of them has finished.
  const pending = ["pending", "blocked", "ready", "intended"];
  if (some(...pending))
    return states.every((state) => pending.includes(state)) ? "pending" : "running";
  return "succeeded";
}
export interface MachineStateEntry {
  /** Host-provided bounded snapshot: this run ID, only this state entry's qualified
   * nodes/topology/expansions, retained I/O/trace tokens, scoped log token and seal.
   * Never synthesize it from the status-only nodes below. Absent only when the
   * state entry's history expired (`disposition: "expired"`). */
  snapshot?: RunSnapshotMsg;
  entry: number;
  state: string;
  entered_at: number | null;
  left_at: number | null;
  /** `expired`: the run's retention policy removed this state entry's history and artifacts. */
  disposition: "current" | "retained" | "archived" | "indeterminate" | "expired";
  transition: MachineTransition | null;
  nodes: Record<string, MachineStateEntryNode>;
  /** Local operator extension: catalog revision that actually executed this state entry. */
  catalog_revision?: string;
  /** The exit hook's run ("entry N, exit"), without its steps; absent when it has none. */
  exit?: MachineReactionRun;
  /**
   * The state data the entry was entered with (local operator); absent on entries
   * recorded before hosts kept it, which a retry from the entry cannot use.
   */
  data?: { payload: JsonValue };
  /**
   * Set by a host that keeps every entry's data without returning it on this read
   * (Delta): the entry can be retried from although `data` is absent.
   */
  data_recorded?: boolean;
}
/** One run of a state entry's hooks: its entry hook (undefined), reaction M, or its exit hook. */
export type HookRun = number | "exit";
/**
 * One run of a reaction inside a state entry ("entry N, reaction M"): its timeline
 * line. `reaction` is the position of the reaction in the state's `reactions`.
 */
export interface MachineReactionRun {
  entry: number;
  hook: "reaction" | "exit";
  number: number;
  reaction: number | null;
  /** What triggered it: the time of its tick, or the receipt of its event. */
  tick_at: number | null;
  receipt_id: string | null;
  started_at: number;
  /** Null, with `outcome`, while the run is in progress. */
  ended_at: number | null;
  outcome: "succeeded" | "failed" | "interrupted" | null;
  /** Ticks skipped since the previous run of this reaction. */
  skipped_ticks: number;
  returned_event: string | null;
}
/** A reaction run with its steps, in the same form as a state entry's. */
export interface MachineReactionRunDetail extends MachineReactionRun {
  snapshot?: RunSnapshotMsg;
  nodes: Record<string, MachineStateEntryNode>;
}
export interface MachineStateEntryEvent {
  tseq: number;
  at: number;
  status: "accepted" | "consumed" | "ignored" | "dropped";
  event: string | null;
  receipt_id: string | null;
  source: "external" | "internal";
}
export interface MachineEventReceipt {
  receipt_id: string;
  key: string;
  accepted_at: number;
  status: "accepted" | "ignored";
  duplicate: boolean;
}
export interface MachinePage<T> {
  items: T[];
  /** Even an empty page can have a continuation. */
  next_cursor: string | null;
}
export interface MachinePageRequest {
  cursor?: string;
  limit?: number;
}
