import { capText } from "./capText";
import { useCallback, useMemo } from "react";

import type { OperatorApi } from "./api";
import { findFrames } from "./framePreview";
import { FramePreviewView } from "./FramePreviewView";
import { useRead } from "./MachineWorkspace";
import type { JsonValue } from "./machine";
import { WAITING_FOR_PLACE_REASON } from "./waitingSteps";
import type { NodeSnapshotMsg } from "./model";
import type { StepValuePreview } from "./stepIo";
import { ValueView } from "./ValueView";

/** A step's accepted typed result, read from the host's shared result route. */
export type StepResultRead =
  | { status: "loading" }
  | { status: "ready"; value: JsonValue }
  | { status: "unavailable"; error: string };

/**
 * Read the accepted result of a finished step: a flow run's step, or (with
 * `entry`) a machine state entry's step, whose snapshot node ID is state-entry-qualified
 * (`e<entry>.<step>`) while the result route takes the step's own ID.
 */
export function useStepResult(
  api: OperatorApi,
  runId: string | undefined,
  node: NodeSnapshotMsg | undefined,
  entry?: number,
): StepResultRead | undefined {
  const nodeId = node?.nodeId;
  const stepId =
    nodeId && entry !== undefined && nodeId.startsWith(`e${entry}.`)
      ? nodeId.slice(`e${entry}.`.length)
      : nodeId;
  const load = useCallback(
    (signal: AbortSignal) => api.getRunResult!(runId!, { entry, nodeId: stepId }, signal),
    [api, runId, entry, stepId],
  );
  // A finished step: `success` on the local operator, `succeeded` on Delta.
  const finished = node?.status === "success" || node?.status === "succeeded";
  const ready = Boolean(api.getRunResult && runId && stepId && finished);
  const read = useRead(ready ? load : undefined);
  if (!ready) return undefined;
  if (read.error !== undefined) return { status: "unavailable", error: read.error };
  return read.value === undefined
    ? { status: "loading" }
    : { status: "ready", value: read.value };
}

function StepValue({ label, preview }: { label: string; preview: StepValuePreview }) {
  return (
    <div className="step-run-value min-w-0" role="group" aria-label={label}>
      <div className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-1">
        <strong className="text-[11px] font-semibold text-ink">{label}</strong>
        <code className="min-w-0 flex-1 font-mono text-[10px] text-muted [overflow-wrap:anywhere]">
          {preview.typeName}
        </code>
        {preview.truncated && (
          <span
            className="avalanche-cap-center rounded border border-line px-1 font-mono text-[8px] text-muted uppercase"
            title="Large values are cut; '…' marks the omitted part."
          >
            {capText(<>Truncated preview</>)}
          </span>
        )}
      </div>
      <div className="mt-1.5 min-w-0 rounded bg-canvas p-2">
        {preview.kind === "json" ? (
          <ValueView value={preview.value} />
        ) : (
          <pre className="m-0 max-w-full overflow-x-auto font-mono text-[10px] whitespace-pre text-secondary">
            {preview.text}
          </pre>
        )}
      </div>
    </div>
  );
}

/**
 * The step's return value: a data frame it returned is shown by its preview; any
 * frames inside a returned value are previewed below the value.
 */
function StepOutput({
  api,
  preview,
  result,
}: {
  api?: OperatorApi;
  preview: StepValuePreview;
  result?: StepResultRead;
}) {
  const value = result?.status === "ready" ? result.value : undefined;
  const frames = useMemo(() => (value === undefined ? [] : findFrames(value)), [value]);
  if (!api || !frames.length) return <StepValue label="Return value" preview={preview} />;
  return (
    <div className="grid min-w-0 gap-3">
      {frames[0].path !== "" && <StepValue label="Return value" preview={preview} />}
      {frames.map((frame) => (
        <FramePreviewView key={frame.path} api={api} frame={frame} />
      ))}
    </div>
  );
}

/**
 * What a standard step received and returned in this run: bounded input previews,
 * and the step's accepted typed output from the shared result route when the host
 * has one (the same for a flow step and a machine state entry's step), else its preview.
 * A returned data frame shows its schema and first rows when the host previews frames.
 */
export function StepRunValues({
  api,
  node,
  result,
  waiting = false,
}: {
  api?: OperatorApi;
  node?: NodeSnapshotMsg;
  result?: StepResultRead;
  /** It could run now but has not started (waitingSteps). */
  waiting?: boolean;
}) {
  const stepIo = node?.stepIo;
  const output: StepValuePreview | undefined =
    result?.status === "ready"
      ? {
          kind: "json",
          typeName: stepIo?.output?.typeName ?? "",
          value: result.value,
          truncated: false,
        }
      : stepIo?.output;
  if (!stepIo && node && output) {
    return (
      <section aria-label="Output" className="min-w-0">
        <h3 className="inspector-section-title">Output</h3>
        <StepOutput api={api} preview={output} result={result} />
      </section>
    );
  }
  if (!stepIo) {
    return (
      <p className="m-0 text-[11px] text-muted" role="status">
        {waiting
          ? WAITING_FOR_PLACE_REASON
          : !node || node.status === "pending"
            ? "This step has not run yet."
            : "No inputs or output were captured for this step."}
      </p>
    );
  }
  return (
    <div className="grid min-w-0 gap-6">
      <section aria-label="Inputs" className="min-w-0">
        <h3 className="inspector-section-title">Inputs</h3>
        <div className="grid min-w-0 gap-3">
          {stepIo.inputs.length ? (
            stepIo.inputs.map((parameter) => (
              <StepValue
                key={parameter.name}
                label={parameter.name}
                preview={parameter.value}
              />
            ))
          ) : (
            <p className="m-0 text-[11px] text-muted">This step received no inputs.</p>
          )}
        </div>
      </section>
      <section aria-label="Output" className="min-w-0">
        <h3 className="inspector-section-title">Output</h3>
        {output ? (
          <StepOutput api={api} preview={output} result={result} />
        ) : (
          <p className="m-0 text-[11px] text-muted" role="status">
            {node.status === "running"
              ? "Running…"
              : node.status === "failed"
                ? "No output: the step raised an error."
                : "No output was captured."}
          </p>
        )}
      </section>
    </div>
  );
}
