import { useState } from "react";
import { choiceText, decisionChoices, fieldChoices } from "./decisionGate";
import type { JsonSchema, JsonValue, Schema } from "./stepInterface";

export interface WaitCard {
  nodeId: string;
  kind: "sleep" | "event" | "decision";
  state: "pending" | "waiting" | "resolved" | "withdrawn";
  schema: JsonSchema;
  prompt: string | null;
  show: JsonValue;
  /**
   * Retained terminal decision evidence, supplied by the host. `reason` is on old
   * records only: an answer no longer carries one.
   */
  audit?: { outcome: JsonValue; reason?: string; at: number; principal?: string };
  /** The timeout closed this decision, not a person. */
  timedOut?: boolean;
  /**
   * An answered hold's choice and note. A hold's answer reaches no step, so the
   * host keeps these on the card; a decision's answer shows on the step that takes it.
   */
  holdAnswer?: { kind: string; note?: string };
  /** While waiting with a timeout: the seconds left, when the host reports them. */
  remainingSeconds?: number;
  /** A machine decision state's card: its entry and, once answered, how it left. */
  machineDecision?: MachineDecisionCard;
}

/** What a machine decision state's card adds (local operator: `machine_decision`). */
export interface MachineDecisionCard {
  state: string;
  entry: number;
  /** Absolute Unix seconds when the timeout answers; null waits until answered. */
  due: number | null;
  answer: JsonValue;
  /** The route value it left by, once answered. */
  route: string | null;
  /** The timeout gave the answer. */
  timedOut: boolean;
}

/** A decision's pinned artifact or audit outcome, as indented JSON. */
export function JsonBlock({ label, value }: { label: string; value: JsonValue }) {
  return (
    <section aria-label={label} className="grid gap-1">
      <span className="text-[8px] tracking-[.12em] text-secondary uppercase">{label}</span>
      <pre className="m-0 max-h-40 overflow-auto rounded border border-line bg-canvas-shell p-1.5 text-[10px] whitespace-pre-wrap text-ink [overflow-wrap:anywhere]">
        {JSON.stringify(value, null, 2)}
      </pre>
    </section>
  );
}

/**
 * Answers a pending decision wait, showing the artifact under review first (never
 * answered blind). Uses the pinned server schema and server-side validation, never
 * a payload reviewer ID; the idempotency key is kept for retries. When the answer is
 * only a verdict (one field, with choices), each choice is a button that answers.
 */
export function DecisionForm({
  card,
  submit,
}: {
  card: WaitCard;
  submit: (outcome: Record<string, unknown>, key: string) => Promise<void>;
}) {
  const [values, setValues] = useState<Record<string, string>>({});
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [key] = useState(() =>
    Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) =>
      byte.toString(16).padStart(2, "0"),
    ).join(""),
  );
  const properties = card.schema.properties ?? {};
  // Hosts may store schema keys in any order; ask required fields first, then the rest.
  const required = card.schema.required ?? [];
  const fields = Object.entries(properties).sort(
    ([a], [b]) => Number(required.includes(b)) - Number(required.includes(a)),
  );
  const verdict = decisionChoices(card.schema);
  const verdictOnly = fields.length === 1 && verdict.field !== undefined;
  async function send(outcome: () => Record<string, unknown>) {
    setBusy(true);
    setError("");
    try {
      await submit(outcome(), key);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Decision could not be accepted");
    } finally {
      setBusy(false);
    }
  }
  function decide(event: React.FormEvent) {
    event.preventDefault();
    void send(() => {
      const outcome: Record<string, unknown> = {};
      for (const [name, raw] of Object.entries(values)) {
        // An optional field left empty is not part of the answer.
        if (raw === "") continue;
        const schema: Schema = properties[name];
        outcome[name] =
          typeof schema !== "boolean" && schema.type === "string" && !schema.enum
            ? raw
            : JSON.parse(raw);
      }
      return outcome;
    });
  }
  const artifact = card.show !== null && card.show !== undefined && (
    <JsonBlock label="Reviewed artifact" value={card.show} />
  );
  const refused = error && (
    <p role="alert" className="m-0 text-[10px] text-cancel-ink">
      {error}
    </p>
  );
  if (verdictOnly) {
    const name = verdict.field!;
    const schema = properties[name];
    const title = (typeof schema === "boolean" ? undefined : schema.title) ?? name;
    return (
      <div className="grid max-w-xl gap-2.5 pt-1">
        {artifact}
        <div role="group" aria-label={name} className="grid gap-1.5">
          <span className="text-[10px] font-medium text-ink">{title}</span>
          <div className="flex flex-wrap gap-2">
            {verdict.values.map((choice) => (
              <button
                key={JSON.stringify(choice)}
                type="button"
                className="cursor-pointer rounded border border-acid bg-panel px-3 py-1.5 text-[10px] font-medium text-ink hover:bg-acid hover:text-panel disabled:cursor-not-allowed disabled:opacity-50"
                disabled={busy}
                onClick={() => void send(() => ({ [name]: choice }))}
              >
                {choice === true ? "Yes" : choice === false ? "No" : choiceText(choice)}
              </button>
            ))}
          </div>
        </div>
        {refused}
      </div>
    );
  }
  return (
    <form onSubmit={decide} className="grid max-w-xl gap-2.5 pt-1">
      {artifact}
      {fields.map(([name, schema]) => {
        const field = typeof schema === "boolean" ? undefined : schema;
        const choices = fieldChoices(card.schema, schema);
        return (
          <label key={name} className="grid gap-1 text-[10px] font-medium text-ink">
            {field?.title ?? name}
            {choices ? (
              <select
                aria-label={name}
                className="h-8 min-w-0 rounded border border-line bg-panel px-2 text-[10px] font-normal text-ink outline-acid placeholder:text-input-muted"
                value={values[name] ?? ""}
                required={card.schema.required?.includes(name)}
                onChange={(event) => setValues({ ...values, [name]: event.target.value })}
              >
                <option value="">Choose…</option>
                {choices.map((choice) => (
                  <option key={JSON.stringify(choice)} value={JSON.stringify(choice)}>
                    {choiceText(choice)}
                  </option>
                ))}
              </select>
            ) : (
              <input
                aria-label={name}
                className="h-8 min-w-0 rounded border border-line bg-panel px-2 text-[10px] font-normal text-ink outline-acid placeholder:text-input-muted"
                value={values[name] ?? ""}
                placeholder={field?.type === "string" ? "Text" : "JSON value"}
                required={card.schema.required?.includes(name)}
                onChange={(event) => setValues({ ...values, [name]: event.target.value })}
              />
            )}
          </label>
        );
      })}
      <button
        type="submit"
        className="cursor-pointer justify-self-start rounded border border-acid bg-acid px-3 py-1.5 text-[10px] font-medium text-panel hover:bg-acid-hover disabled:cursor-not-allowed disabled:opacity-50"
        disabled={busy || required.some((name) => !values[name])}
      >
        {busy ? "Submitting…" : "Submit decision"}
      </button>
      {refused}
    </form>
  );
}
