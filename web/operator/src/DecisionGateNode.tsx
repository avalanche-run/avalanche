import { memo, type CSSProperties, type ReactNode } from "react";
import { Handle, Position, useStore, type Node, type NodeProps } from "@xyflow/react";
import { Diamond } from "lucide-react";

import {
  decisionChoices,
  formatTimeout,
  outcomeSummary,
  type DecisionRun,
  type DecisionSpec,
} from "./decisionGate";
import { formatRemaining } from "./machineGraph";
import type { JsonSchema } from "./stepInterface";

/** Below this zoom the gate is only its glyph: a mark on the line. */
const GLYPH_ONLY_ZOOM = 0.45;
/** A machine's gate keeps its prompt at least this size on screen, like a state's name. */
const MIN_STATE_GATE_TEXT_PX = 11.25;
/** The pill's own text size (`text-[12px]`). */
const GATE_TEXT_PX = 12;

export interface DecisionGateData extends Record<string, unknown> {
  label: string;
  identity?: string;
  /** From the definition; absent when only the run's wait card is known. */
  spec?: DecisionSpec;
  /** The prompt and outcome schema the run's wait card pinned, when the spec is absent. */
  prompt?: string | null;
  schema?: JsonSchema;
  run?: DecisionRun;
  /** The node's run status, before its wait card is read. */
  status?: string;
  /** While waiting: opens the decision form. */
  onDecide?: () => void;
  onOpen?: () => void;
  inspectionDisabled?: boolean;
  /** `decision.map` items: the count of per-item decisions. */
  mapCount?: number;
  /**
   * A machine's decision state: a state, so its prompt stays readable at every zoom
   * (the pill grows as the graph is fitted smaller) and never folds to its glyph.
   */
  machineState?: boolean;
}

const STATUS_LABEL: Record<DecisionRun["status"], string> = {
  waiting: "waiting",
  decided: "decided",
  "timed out": "timed out",
  withdrawn: "withdrawn",
  pending: "not open yet",
};

/** The gate's accent: slate in a definition, its status colour in a run. */
function gateColor(run: DecisionRun | undefined, status: string | undefined): string {
  if (run?.status === "waiting" || status === "waiting") return "var(--color-amber)";
  if (run?.status === "decided") return "var(--color-run-status-success)";
  if (run?.status === "timed out") return "var(--color-run-status-skipped)";
  if (status === "failed") return "var(--color-run-status-danger)";
  return "var(--color-gate)";
}

/**
 * A human decision as a checkpoint on the line between two steps: a small pill
 * with a gate glyph and the question, smaller than a step card. Its status is only
 * an accent (glyph and border); a decided gate adds its outcome, a waiting one a
 * Decide button. Choices, timeout, who, when and why are in its hover card and the
 * side panel.
 */
export const DecisionGateNode = memo(
  ({ data, selected }: NodeProps<Node<DecisionGateData>>) => {
    const zoom = useStore((state) => (state.panZoom ? state.transform[2] : 1));
    const glyphOnly = !data.machineState && zoom < GLYPH_ONLY_ZOOM;
    // CSS zoom, not a transform: the canvas measures the grown pill and routes arcs to it.
    const scale = data.machineState
      ? Math.max(1, MIN_STATE_GATE_TEXT_PX / (GATE_TEXT_PX * zoom))
      : 1;
    const { spec, run } = data;
    const schema = spec?.schema ?? data.schema ?? {};
    const prompt = spec?.prompt ?? data.prompt ?? data.label;
    const { field } = decisionChoices(schema);
    const outcome = outcomeSummary(run?.outcome, field);
    const color = gateColor(run, data.status);
    const status = run?.status ?? (data.status && data.status !== "pending" ? data.status : "");
    return (
      <article
        className="decision-gate group relative flex items-center font-mono"
        data-decision-gate
        data-gate-status={status || "definition"}
        style={
          { "--gate-color": color, zoom: scale === 1 ? undefined : scale } as CSSProperties
        }
        aria-disabled={data.inspectionDisabled || undefined}
      >
        {(["Left", "Bottom", "Top", "Right"] as const).map((side) => (
          <Handle
            key={side}
            id={`target-${side.toLowerCase()}`}
            className="node-handle pointer-events-none size-px! min-h-0! min-w-0! border-0! bg-transparent! opacity-0"
            type="target"
            position={Position[side]}
            isConnectable={false}
          />
        ))}
        <div
          className={`decision-gate-pill relative flex h-8 items-center gap-1.5 rounded-full border bg-panel text-[12px] text-ink shadow-[0_0_0_3px_var(--color-canvas)] ${glyphOnly ? "w-8 justify-center" : "max-w-[260px] pr-1.5 pl-2"}`}
          style={{
            // The same light border as every card; the status is the glyph and a faint tint.
            borderColor: "var(--color-line)",
            background: status
              ? "color-mix(in srgb, var(--gate-color) 7%, var(--color-panel))"
              : undefined,
            // The pill may be CSS-zoomed: the outline stays 2 px on screen.
            outline: selected ? `${2 / (zoom * scale)}px solid var(--color-acid)` : undefined,
            outlineOffset: selected ? `${2 / scale}px` : undefined,
          }}
        >
          {data.onOpen && (
            <button
              type="button"
              className="absolute inset-0 z-[2] cursor-pointer rounded-full border-0 bg-transparent p-0 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-acid"
              onClick={data.onOpen}
              disabled={data.inspectionDisabled}
              aria-label={`Inspect decision ${data.label}${data.identity ? ` ${data.identity}` : ""}: ${prompt}`}
            />
          )}
          <Diamond
            aria-hidden="true"
            className="size-3.5 shrink-0 text-[color:var(--gate-color)]"
            strokeWidth={2.5}
            fill={status === "waiting" ? "currentColor" : "none"}
          />
          {!glyphOnly && (
            <>
              <span data-gate-prompt className="min-w-0 truncate" title={prompt}>
                {prompt}
                {data.mapCount !== undefined && (
                  <span className="text-secondary"> ×{data.mapCount}</span>
                )}
              </span>
              {outcome.choice && (
                <span
                  data-gate-outcome
                  className="shrink-0 rounded-full px-1.5 py-px text-[10px] font-semibold text-panel"
                  style={{ background: "var(--gate-color)" }}
                >
                  ✓ {outcome.choice}
                </span>
              )}
              {data.onDecide && (
                <button
                  type="button"
                  data-gate-decide
                  className="nodrag nopan relative z-[3] shrink-0 cursor-pointer rounded-full border-0 bg-amber px-2 py-0.5 text-[10px] font-semibold text-panel hover:bg-amber/85 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-acid"
                  onClick={(event) => {
                    event.stopPropagation();
                    data.onDecide!();
                  }}
                >
                  Decide
                </button>
              )}
            </>
          )}
        </div>
        <GateHoverCard data={data} schema={schema} prompt={prompt} status={status} />
        {(["Right", "Bottom"] as const).map((side) => (
          <Handle
            key={side}
            id={`source-${side.toLowerCase()}`}
            className="node-handle pointer-events-none size-px! min-h-0! min-w-0! border-0! bg-transparent! opacity-0"
            type="source"
            position={Position[side]}
            isConnectable={false}
          />
        ))}
      </article>
    );
  },
);
DecisionGateNode.displayName = "DecisionGateNode";

/** Everything else about the gate, on hover or keyboard focus, above the pill. */
function GateHoverCard({
  data,
  schema,
  prompt,
  status,
}: {
  data: DecisionGateData;
  schema: JsonSchema;
  prompt: string;
  status: string;
}) {
  const { spec, run } = data;
  const { field, options, extras } = decisionChoices(schema);
  const titles = (schema.properties ?? {}) as Record<string, { title?: string }>;
  const fieldTitle = (name: string) => (titles[name]?.title ?? name).toLowerCase();
  const outcome = outcomeSummary(run?.outcome, field);
  const onTimeout = spec?.onTimeout ? outcomeSummary(spec.onTimeout, field) : undefined;
  const rows: [string, ReactNode][] = [];
  if (options.length)
    rows.push([
      "Choices",
      <>
        {options.map((option, index) => (
          <span key={option}>
            {index > 0 && " / "}
            <span className={outcome.choice === option ? "font-semibold" : undefined}>
              {outcome.choice === option ? `✓ ${option}` : option}
            </span>
          </span>
        ))}
        {extras.length > 0 && (
          <span className="text-secondary"> · with {extras.map(fieldTitle).join(", ")}</span>
        )}
      </>,
    ]);
  for (const [name, value] of outcome.extras) rows.push([fieldTitle(name), value]);
  if (run?.status === "decided" && run.principal)
    rows.push(["Decided by", `${run.principal}${run.at ? ` · ${clock(run.at)}` : ""}`]);
  if (run?.status === "timed out")
    rows.push([
      "Timed out",
      `no answer in ${spec?.timeoutSeconds ? formatTimeout(spec.timeoutSeconds) : "time"}${run.at ? ` · ${clock(run.at)}` : ""}`,
    ]);
  if (run?.reason) rows.push(["Reason", `“${run.reason}”`]);
  if (run?.status === "waiting" && run.remainingSeconds !== undefined)
    rows.push([
      "Time left",
      `${formatRemaining(run.remainingSeconds)}${onTimeout?.choice ? `, then ${onTimeout.choice}` : ""}`,
    ]);
  else if (spec && (!run || run.status === "waiting"))
    rows.push([
      "Timeout",
      spec.timeoutSeconds === undefined
        ? "none"
        : `${formatTimeout(spec.timeoutSeconds)}, then ${
            onTimeout?.choice ?? (spec.onTimeout ? "its default outcome" : "the run fails")
          }`,
    ]);
  if (spec?.assignees.length) rows.push(["Assigned to", spec.assignees.join(", ")]);
  if (spec?.approvers?.length) rows.push(["Approvers", spec.approvers.join(", ")]);
  return (
    <div
      role="tooltip"
      data-gate-hover
      className="pointer-events-none invisible absolute bottom-full left-1/2 z-50 mb-2 w-[280px] -translate-x-1/2 rounded border border-line bg-panel p-3 text-[11px] opacity-0 shadow-lg transition-opacity duration-100 group-focus-within:visible group-focus-within:opacity-100 group-hover:visible group-hover:opacity-100"
    >
      <div className="mb-1.5 flex items-center gap-1.5 text-[9px] tracking-[.12em] text-muted uppercase">
        <Diamond aria-hidden="true" className="size-3 text-[color:var(--gate-color)]" />
        Decision
        {status && (
          <span className="ml-auto text-[color:var(--gate-color)]">
            {STATUS_LABEL[status as DecisionRun["status"]] ?? status}
          </span>
        )}
      </div>
      <p className="m-0 mb-2 leading-snug font-semibold text-ink">{prompt}</p>
      <dl className="m-0 grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1">
        {rows.map(([label, value]) => (
          <div key={label} className="contents">
            <dt className="text-[9px] leading-[1.6] tracking-[.1em] text-muted uppercase">
              {label}
            </dt>
            <dd className="m-0 text-ink [overflow-wrap:anywhere]">{value}</dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

function clock(at: number): string {
  return new Date(at * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}
