import { capText } from "./capText";
import { AlertCircle, Clock } from "lucide-react";
import { useEffect, useRef } from "react";

import { subscribeRunningGlyph } from "./glyphClock";
import { AGENT_COULD_NOT_FINISH_LABEL, agentCouldNotFinish } from "./stepFailure";

export type StatusTone =
  "active" | "warning" | "success" | "danger" | "reused" | "skipped" | "neutral";
type Tone = StatusTone;
// Avalanche run/node states and Delta step states share one glyph set.
// Anything not listed is neutral (○), so a node never renders without a glyph.
const statusTones: Record<string, Tone> = {
  admitted: "active",
  running: "active",
  resumable: "active",
  ready: "warning",
  waiting: "warning",
  success: "success",
  succeeded: "success",
  accepted: "success",
  failed: "danger",
  rejected: "danger",
  integrity: "danger",
  indeterminate: "danger",
  expired: "danger",
  // Did not run in this run: its output comes from an earlier one.
  reused: "reused",
  // Did not do its work: it skipped itself, or a step it reads from was skipped.
  skipped: "skipped",
};

export function statusTone(status: string | undefined): StatusTone {
  const normalized = (status ?? "").toLowerCase();
  return Object.hasOwn(statusTones, normalized) ? statusTones[normalized] : "neutral";
}

/** A step's tone: its status's, except an agent that couldn't finish reads as a warning. */
export function stepTone(step: { status?: string; errorCode?: string }): StatusTone {
  return agentCouldNotFinish(step) ? "warning" : statusTone(step.status);
}

export const statusToneColor: Record<StatusTone, string> = {
  active: "var(--color-run-status-active)",
  warning: "var(--color-amber)",
  success: "var(--color-run-status-success)",
  danger: "var(--color-run-status-danger)",
  reused: "var(--color-run-status-reused)",
  skipped: "var(--color-run-status-skipped)",
  neutral: "var(--color-run-status-muted)",
};
const toneClasses: Record<Tone, string> = {
  active: "text-run-status-active",
  success: "text-run-status-success",
  danger: "text-run-status-danger",
  warning: "text-amber",
  reused: "text-run-status-reused",
  skipped: "text-run-status-skipped",
  neutral: "text-run-status-muted",
};

export type WaitKind = "decision" | "sleep" | "event" | "run";

/** Static by design: a wait is not executing work. */
export function WaitStatus({ kind }: { kind: WaitKind }) {
  const decision = kind === "decision";
  const Icon = decision ? AlertCircle : Clock;
  return (
    <span
      role="img"
      aria-label={decision ? "Waiting for decision" : "Waiting for time or event"}
      data-wait-kind={kind}
      className={`inline-flex align-middle ${decision ? "font-bold text-amber" : "text-secondary opacity-60"}`}
    >
      <Icon aria-hidden="true" className="size-[1em]" strokeWidth={decision ? 3 : 2} />
    </span>
  );
}

export function RunStatus({
  status,
  glyphOnly = false,
  expanded = false,
  waitKind,
  errorCode,
}: {
  status: string;
  /** A failed step's own failure code; an agent that couldn't finish reads as a warning. */
  errorCode?: string;
  glyphOnly?: boolean;
  /** The 11px word/glyph row used by the expanded runs panel. */
  expanded?: boolean;
  waitKind?: WaitKind;
}) {
  const normalized = status.toLowerCase();
  const waiting =
    normalized === "waiting" || (waitKind !== undefined && statusTone(status) === "active");
  const couldNotFinish = agentCouldNotFinish({ status: normalized, errorCode });
  const tone = waiting
    ? waitKind === "decision"
      ? "warning"
      : "neutral"
    : stepTone({ status: normalized, errorCode });
  const glyph = couldNotFinish
    ? "!"
    : tone === "active"
      ? "◐"
      : tone === "success"
        ? "✓"
        : tone === "danger"
          ? "✗"
          : tone === "reused"
            ? "↺"
            : tone === "skipped"
              ? "↷"
              : normalized === "cancelled"
                ? "⊘"
                : "○";
  const marker = useRef<HTMLSpanElement>(null);
  useEffect(() => {
    if (waiting || tone !== "active" || !marker.current) return;
    return subscribeRunningGlyph(marker.current);
  }, [tone, waiting]);
  return (
    <span
      aria-label={
        glyphOnly ? (couldNotFinish ? AGENT_COULD_NOT_FINISH_LABEL : status) : undefined
      }
      data-status={status}
      data-tone={tone}
      className={`run-status-text ${expanded ? "run-status-text--expanded" : ""} inline-flex items-center gap-1.5 whitespace-nowrap font-mono font-normal tracking-[0.06em] uppercase ${toneClasses[tone]}`}
    >
      {capText(
        <>
          {waiting ? (
            <WaitStatus kind={waitKind ?? "event"} />
          ) : (
            <span
              ref={marker}
              aria-hidden="true"
              className="run-status-glyph"
              data-glyph={tone === "active" ? "running" : tone}
              data-char={glyph}
            >
              {glyph}
            </span>
          )}
          {!glyphOnly && status}
        </>,
      )}
    </span>
  );
}
