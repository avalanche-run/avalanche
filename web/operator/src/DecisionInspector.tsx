import type { ReactNode } from "react";
import { Diamond, X } from "lucide-react";

import {
  decisionChoices,
  formatTimeout,
  outcomeSummary,
  type DecisionRun,
  type DecisionSpec,
} from "./decisionGate";
import { formatRemaining } from "./machineGraph";
import { DecisionForm, JsonBlock, type WaitCard } from "./RunWaitPanel";
import type { JsonSchema } from "./stepInterface";

/**
 * A decision gate's side panel: the question and its choices, its timeout and who
 * may answer; in a run, where it stands, the outcome, who chose it, when and why, the
 * artifact that was reviewed, and the decision form while it waits.
 */
export function DecisionInspector({
  label,
  spec,
  card,
  run,
  submit,
  onClose,
}: {
  label: string;
  spec?: DecisionSpec;
  card?: WaitCard;
  run?: DecisionRun;
  /** Present while the decision waits and this page may answer it. */
  submit?: (outcome: Record<string, unknown>, reason: string, key: string) => Promise<void>;
  onClose: () => void;
}) {
  const schema: JsonSchema = spec?.schema ?? card?.schema ?? {};
  const prompt = spec?.prompt ?? card?.prompt;
  const { field, options, extras } = decisionChoices(schema);
  const properties = (schema.properties ?? {}) as Record<
    string,
    { title?: string; description?: string }
  >;
  const outcome = outcomeSummary(run?.outcome, field);
  const onTimeout = spec?.onTimeout ? outcomeSummary(spec.onTimeout, field) : undefined;
  const formOpen = run?.status === "waiting" && card !== undefined && submit !== undefined;
  const statusTone =
    run?.status === "waiting"
      ? "text-amber"
      : run?.status === "decided"
        ? "text-[color:var(--color-run-status-success)]"
        : "text-secondary";
  return (
    <aside
      aria-label={`Decision ${label}`}
      className="inspector inspector-decision relative flex h-full min-h-0 w-full min-w-0 flex-col overflow-hidden border-l border-line bg-panel"
    >
      <header className="flex shrink-0 items-start justify-between gap-3 border-b border-line px-5 pt-[19px] pb-3.5">
        <div className="min-w-0 flex-1">
          <span className="inline-flex items-center gap-1 rounded-sm bg-gate px-1.5 py-0.5 font-mono text-[8px] tracking-[.14em] text-panel uppercase">
            <Diamond aria-hidden="true" className="size-3" />
            Decision gate
          </span>
          <div className="mt-1.5 flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-1">
            <h2 className="m-0 min-w-0 font-mono text-lg [overflow-wrap:anywhere]">{label}</h2>
            {run && (
              <span className={`font-mono text-[9px] tracking-[.12em] uppercase ${statusTone}`}>
                {run.status}
              </span>
            )}
          </div>
          {prompt && <p className="m-0 mt-1.5 font-mono text-[12px] text-ink">“{prompt}”</p>}
        </div>
        <button
          type="button"
          className="icon-button grid size-[30px] shrink-0 cursor-pointer place-items-center rounded border border-line bg-panel p-0 text-secondary hover:border-secondary hover:text-ink focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-acid"
          onClick={onClose}
          aria-label="Close"
        >
          <X aria-hidden="true" className="size-4" strokeWidth={1.8} />
        </button>
      </header>
      <div className="min-h-0 flex-1 overflow-y-auto px-5 py-5 font-mono text-[11px]">
        {run && run.status !== "pending" && (
          <Section title={run.status === "waiting" ? "Waiting" : "Outcome"}>
            <dl className="m-0 grid gap-2">
              {outcome.choice && (
                <Fact label={field ? title(properties, field) : "Choice"}>
                  {outcome.choice}
                </Fact>
              )}
              {outcome.extras.map(([name, value]) => (
                <Fact key={name} label={title(properties, name)}>
                  {value}
                </Fact>
              ))}
              {run.status === "decided" && run.principal && (
                <Fact label="Decided by">
                  {run.principal}
                  {run.at ? ` · ${new Date(run.at * 1000).toLocaleString()}` : ""}
                </Fact>
              )}
              {run.status === "timed out" && (
                <Fact label="Timed out">
                  {spec?.timeoutSeconds
                    ? `no answer within ${formatTimeout(spec.timeoutSeconds)}`
                    : "no answer in time"}
                  {run.at ? ` · ${new Date(run.at * 1000).toLocaleString()}` : ""}
                </Fact>
              )}
              {run.reason && <Fact label="Reason">“{run.reason}”</Fact>}
              {run.status === "waiting" && run.remainingSeconds !== undefined && (
                <Fact label="Time left">
                  {formatRemaining(run.remainingSeconds)}
                  {onTimeout?.choice ? `, then ${onTimeout.choice}` : ""}
                </Fact>
              )}
              {run.status !== "waiting" && !outcome.choice && (
                <p className="m-0 text-[10px] text-secondary">
                  The chosen outcome is not shown: no step of this run received it.
                </p>
              )}
            </dl>
            {formOpen && card && submit && (
              <div className="mt-4 rounded border border-amber/60 bg-amber/5 p-3">
                <DecisionForm card={card} submit={submit} />
              </div>
            )}
          </Section>
        )}
        <Section title="Choices">
          <ul className="m-0 grid list-none gap-2 p-0">
            {options.map((option) => (
              <li
                key={option}
                className={`rounded border px-3 py-2 ${outcome.choice === option ? "border-[color:var(--color-run-status-success)] bg-[color:var(--color-run-status-success)]/5" : "border-line"}`}
              >
                <span className="text-ink">{option}</span>
              </li>
            ))}
            {extras.map((name) => (
              <li key={name} className="rounded border border-dashed border-line px-3 py-2">
                <span className="block text-[9px] tracking-[.12em] text-muted uppercase">
                  with {title(properties, name)}
                </span>
                {properties[name]?.description && (
                  <span className="mt-0.5 block text-secondary">
                    {properties[name].description}
                  </span>
                )}
              </li>
            ))}
          </ul>
        </Section>
        <Section title="Rules">
          <dl className="m-0 grid gap-2">
            <Fact label="Timeout">
              {spec?.timeoutSeconds === undefined
                ? spec
                  ? "none: waits until someone answers"
                  : "not known for this run"
                : `${formatTimeout(spec.timeoutSeconds)}, then ${
                    onTimeout?.choice
                      ? `${onTimeout.choice}${onTimeout.extras.length ? ` (${onTimeout.extras.map(([name, value]) => `${name}: ${value}`).join(", ")})` : ""}`
                      : spec.onTimeout
                        ? "its default outcome"
                        : "the run fails"
                  }`}
            </Fact>
            {spec?.assignees.length ? (
              <Fact label="Assigned to">{spec.assignees.join(", ")}</Fact>
            ) : null}
            {spec?.approvers?.length ? (
              <Fact label="Approvers">{spec.approvers.join(", ")}</Fact>
            ) : null}
          </dl>
        </Section>
        {/* The open decision form shows the artifact itself, above its fields. */}
        {card && card.show !== null && card.show !== undefined && !formOpen && (
          <Section title="Reviewed artifact">
            <JsonBlock label="Shown to the person deciding" value={card.show} />
          </Section>
        )}
      </div>
    </aside>
  );
}

function title(properties: Record<string, { title?: string }>, name: string): string {
  return (properties[name]?.title ?? name).toLowerCase();
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section aria-label={title} className="min-w-0 [&+&]:mt-7">
      <h3 className="inspector-section-title">{title}</h3>
      {children}
    </section>
  );
}

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="min-w-0 rounded border border-line px-3 py-2">
      <dt className="text-[9px] tracking-[.12em] text-muted uppercase">{label}</dt>
      <dd className="m-0 mt-0.5 text-ink [overflow-wrap:anywhere]">{children}</dd>
    </div>
  );
}
