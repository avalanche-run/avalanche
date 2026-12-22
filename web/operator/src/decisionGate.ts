import type { WaitCard } from "./RunWaitPanel";
import type { StepIo } from "./stepIo";
import type { JsonSchema, JsonValue } from "./stepInterface";

/** A decision's declaration, from the definition's wait spec (`ava.decision`). */
export interface DecisionSpec {
  prompt: string | null;
  schema: JsonSchema;
  /** Undefined: no timeout. */
  timeoutSeconds?: number;
  /** The outcome applied when the timeout passes; undefined fails the run instead. */
  onTimeout?: Record<string, JsonValue>;
  assignees: string[];
  approvers?: string[];
  /** `ava.decision.map`: one decision per item. */
  map: boolean;
}

/** The decision specs among a definition's wait specs, by node ID. */
export function decisionSpecs(
  waits: Record<string, unknown> | undefined,
  prefix = "",
): Record<string, DecisionSpec> {
  const specs: Record<string, DecisionSpec> = {};
  for (const [nodeId, raw] of Object.entries(waits ?? {})) {
    const spec = decisionSpec(raw);
    if (spec) specs[`${prefix}${nodeId}`] = spec;
  }
  return specs;
}

export function decisionSpec(raw: unknown): DecisionSpec | undefined {
  if (!isRecord(raw) || raw.kind !== "decision") return undefined;
  const strings = (value: unknown) =>
    Array.isArray(value)
      ? value.filter((item): item is string => typeof item === "string")
      : [];
  return {
    prompt: typeof raw.prompt === "string" ? raw.prompt : null,
    // A machine's work graphs spell the field `schema_` (the model's name, not its alias).
    schema: isRecord(raw.schema)
      ? (raw.schema as JsonSchema)
      : isRecord(raw.schema_)
        ? (raw.schema_ as JsonSchema)
        : {},
    ...(typeof raw.timeout_seconds === "number" ? { timeoutSeconds: raw.timeout_seconds } : {}),
    ...(isRecord(raw.on_timeout)
      ? { onTimeout: raw.on_timeout as Record<string, JsonValue> }
      : {}),
    assignees: strings(raw.assignees),
    ...(Array.isArray(raw.approvers) ? { approvers: strings(raw.approvers) } : {}),
    map: raw.map_items != null || raw.map_source_node_id != null,
  };
}

/**
 * The values a field lets a person pick from: an enum's (its own, or a local `$ref`
 * to one, as a Python Enum is spelled) or a boolean's. Undefined: a free field.
 */
export function fieldChoices(schema: JsonSchema, property: unknown): JsonValue[] | undefined {
  if (!isRecord(property)) return undefined;
  const ref =
    typeof property.$ref === "string"
      ? /^#\/\$defs\/(.+)$/.exec(property.$ref)?.[1]
      : undefined;
  const target =
    ref === undefined ? property : isRecord(schema.$defs) ? schema.$defs[ref] : undefined;
  if (!isRecord(target)) return undefined;
  if (Array.isArray(target.enum)) return target.enum as JsonValue[];
  return target.type === "boolean" ? [true, false] : undefined;
}

/** A choice as the page words it: a string as is, any other value as JSON. */
export function choiceText(value: JsonValue): string {
  return typeof value === "string" ? value : JSON.stringify(value);
}

/**
 * What a person picks: the outcome's first required field with choices (its options,
 * such as approve / request changes), and the other fields they may add ("feedback").
 * `values` are the options as the answer carries them.
 */
export function decisionChoices(schema: JsonSchema): {
  field?: string;
  options: string[];
  values: JsonValue[];
  extras: string[];
} {
  const properties = schema.properties ?? {};
  const required = schema.required ?? [];
  const choices = Object.entries(properties).flatMap(([name, property]) => {
    const values = fieldChoices(schema, property);
    return values ? [[name, values] as const] : [];
  });
  const [field, values = []] =
    choices.find(([name]) => required.includes(name)) ?? choices[0] ?? ([] as never[]);
  return {
    ...(field ? { field } : {}),
    options: values.map(choiceText),
    values,
    extras: Object.keys(properties).filter((name) => name !== field),
  };
}

export type DecisionStatus = "waiting" | "decided" | "timed out" | "withdrawn" | "pending";

/** A machine decision state's latest card in a run: the highest entry's. */
export function latestDecisionCards(cards: readonly WaitCard[]): Record<string, WaitCard> {
  const latest: Record<string, WaitCard> = {};
  for (const card of cards) {
    const record = card.machineDecision;
    if (!record) continue;
    const seen = latest[record.state]?.machineDecision;
    if (!seen || record.entry > seen.entry) latest[record.state] = card;
  }
  return latest;
}

/** A decision in a run: what happened to it, from its wait card. */
export interface DecisionRun {
  status: DecisionStatus;
  /** Who decided: a person, or `system` when the timeout applied the outcome. */
  principal?: string;
  /** When it was decided (Unix seconds). */
  at?: number;
  reason?: string;
  /** While waiting: seconds left before the timeout. */
  remainingSeconds?: number;
  /** The outcome's fields, when the run shows them (see decisionOutcome). */
  outcome?: Record<string, JsonValue>;
}

export function decisionRun(
  card: WaitCard | undefined,
  outcome: Record<string, JsonValue> | undefined,
): DecisionRun | undefined {
  if (!card || card.kind !== "decision") return undefined;
  const status: DecisionStatus =
    card.state === "waiting"
      ? "waiting"
      : card.state === "withdrawn"
        ? "withdrawn"
        : card.state === "pending"
          ? "pending"
          : card.timedOut ||
              card.machineDecision?.timedOut ||
              // A record written before the card said so itself.
              (card.audit?.reason === "decision_timeout" && card.audit.principal === "system")
            ? "timed out"
            : "decided";
  // A machine decision state's card keeps its answer, and an answered hold's card its
  // choice and note; any other workflow card keeps only the answer's digest.
  const answer = card.machineDecision?.answer;
  const shown =
    outcome ??
    (isRecord(answer) ? (answer as Record<string, JsonValue>) : undefined) ??
    card.holdAnswer;
  return {
    status,
    ...(card.audit
      ? {
          ...(card.audit.principal ? { principal: card.audit.principal } : {}),
          at: card.audit.at,
          ...(card.audit.reason && status !== "timed out" ? { reason: card.audit.reason } : {}),
        }
      : {}),
    ...(card.remainingSeconds != null ? { remainingSeconds: card.remainingSeconds } : {}),
    ...(shown ? { outcome: shown } : {}),
  };
}

/**
 * The decided outcome, read from the step that receives it: the host's wait card
 * holds only the outcome's digest, but a standard step's argument preview holds the
 * value it was called with. The argument whose type is the outcome's class (the
 * schema title) is the decision; only the schema's fields are kept, and a cut
 * preview is not used.
 */
export function decisionOutcome(
  schema: JsonSchema,
  children: readonly string[],
  stepIo: (nodeId: string) => StepIo | undefined,
): Record<string, JsonValue> | undefined {
  const title = schema.title;
  if (!title) return undefined;
  const fields = Object.keys(schema.properties ?? {});
  for (const child of children) {
    for (const { value } of stepIo(child)?.inputs ?? []) {
      if (value.typeName !== title && !value.typeName.endsWith(`.${title}`)) continue;
      if (value.kind !== "json" || value.truncated || !isRecord(value.value)) continue;
      const outcome = value.value;
      return Object.fromEntries(
        fields.filter((name) => name in outcome).map((name) => [name, outcome[name]]),
      );
    }
  }
  return undefined;
}

/** "1 h", "20 s", "1 h 30 min": a declared timeout in plain units. */
export function formatTimeout(seconds: number): string {
  const parts: string[] = [];
  let rest = Math.round(seconds);
  for (const [unit, size] of [
    ["d", 86_400],
    ["h", 3_600],
    ["min", 60],
  ] as const) {
    if (rest >= size) {
      parts.push(`${Math.floor(rest / size)} ${unit}`);
      rest %= size;
    }
  }
  if (rest || !parts.length) parts.push(`${rest} s`);
  return parts.join(" ");
}

/** An outcome in a line: its choice first, then the other non-empty fields. */
export function outcomeSummary(
  outcome: Record<string, JsonValue> | undefined,
  field: string | undefined,
): { choice?: string; extras: [string, string][] } {
  if (!outcome) return { extras: [] };
  return {
    ...(field && outcome[field] != null ? { choice: choiceText(outcome[field]) } : {}),
    extras: Object.entries(outcome)
      .filter(([name, value]) => name !== field && value !== "" && value != null)
      .map(([name, value]) => [name, choiceText(value)]),
  };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
