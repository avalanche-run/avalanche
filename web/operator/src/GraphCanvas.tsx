import { capText } from "./capText";
import { DecisionGateNode, type DecisionGateData } from "./DecisionGateNode";
import {
  decisionOutcome,
  decisionRun,
  decisionSpec,
  decisionSpecs,
  type DecisionRun,
  type DecisionSpec,
} from "./decisionGate";
import {
  createContext,
  memo,
  type CSSProperties,
  type ReactNode,
  type RefObject,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  ArrowDown,
  ArrowRight,
  Bot,
  Clock,
  FlaskConical,
  Info,
  ListFilter,
} from "lucide-react";

import {
  Background,
  BackgroundVariant,
  BaseEdge,
  Controls,
  ControlButton,
  EdgeLabelRenderer,
  Handle,
  MarkerType,
  Panel,
  Position,
  ReactFlow,
  useReactFlow,
  useUpdateNodeInternals,
  useStore,
  getViewportForBounds,
  useViewport,
  type Edge,
  type EdgeProps,
  type FitViewOptions,
  type Node,
  type NodeChange,
  type NodeProps,
  type ReactFlowInstance,
  type Viewport,
  type XYPosition,
} from "@xyflow/react";

import {
  formatRemaining,
  stateHooks,
  layoutMachine,
  machineArcHandles,
  machineArcPath,
  machineLabelScale,
  routeMachineArcs,
  type MachineArcData,
  type MachineGraphView,
} from "./machineGraph";
import { arcMatches, type GraphHighlight } from "./timelineEntries";
import type { FlowInfoMsg, NodeSnapshotMsg, TriggerKind, WorkflowTopologyMsg } from "./model";
import { skipLabel } from "./skipLabel";
import { stepStatusLabel, useStillWaiting, WAITING_FOR_PLACE } from "./waitingSteps";
import { AGENT_COULD_NOT_FINISH_LABEL, agentCouldNotFinish } from "./stepFailure";
import {
  AgentDeclaration as AgentDeclarationSchema,
  type FieldDeclaration,
} from "./generated/agentSchemas";
import { isUnknownRecord } from "./guards";
import { decodeClassifierDeclaration, decodeEvaluationDeclaration } from "./classifier";
import { decodeStepInterface } from "./stepInterface";
import type { EvaluationRecord } from "./evaluations";
import { formatElapsedSeconds } from "./elapsedDuration";
import { useStepElapsedSeconds } from "./useStepElapsedSeconds";
import { CompositeSummary } from "./CompositeSummary";
import {
  arrangeGraph,
  createGraphLayout,
  DEFAULT_NODE_SIZE,
  type RoutedEdgeData,
} from "./graphLayout";
import {
  highlightConnectedEdges,
  INPUT_EDGE_MARKER,
  INPUT_EDGE_MARKER_CONNECTED,
} from "./graphSelection";
import {
  type CanvasSize,
  type GraphOrientation,
  useGraphOrientation,
} from "./useGraphOrientation";
import { PythonLogo } from "./PythonLogo";
import { ClaudeLogo, isClaudeRuntime } from "./ClaudeLogo";
import { ReusedFromLink } from "./RerunDialog";
import {
  RunStatus,
  statusTone,
  statusToneColor,
  stepTone,
  type WaitKind,
} from "./RunStatusBadge";
import type { WaitCard } from "./RunWaitPanel";
import { callNodeState, foldCalls } from "./callNodes";
import {
  INPUT_NODE_ID,
  decodeWorkflowInputDeclaration,
  runTriggerLabel,
  scheduledInputNote,
} from "./workflowInput";
import { NodeIntegrationBadges } from "./Integrations";
import { stepIntegrations, type StepIntegrationsResult } from "./integrationsView";

interface FieldMetadata {
  name: string;
  type?: string;
  description?: string;
}
export interface SkillMetadata {
  name: string;
  /** What an Agent Skill does and when to use it; PredictRLM skills have none. */
  description?: string;
  instructions: string;
  packages: string[];
  modules: string[];
  files: string[];
}

export interface ToolMetadata {
  name: string;
  sourceCode?: string;
}

export interface AgentFieldSchemas {
  inputs: FieldMetadata[];
  outputs: FieldMetadata[];
}

export interface AgentDeclaration extends AgentFieldSchemas {
  instructions: string;
  /** The runtime the step runs on, such as "predict_rlm", "claude_agent" or "openai_agent". */
  runtimeKind: string;
  model?: unknown;
  runtime?: unknown;
  skills: SkillMetadata[];
  tools: ToolMetadata[];
}

interface CardData extends Record<string, unknown> {
  label: string;
  /** Status "reused" only: the run holding this step's saved output. */
  reusedFromRunId?: string;
  onOpenReusedSource?: () => void;
  /** Status "skipped" only: why; unset when the run stopped before the step ran. */
  skipReason?: string;
  /** The status as words, where they differ from it (stepStatusLabel). */
  statusLabel?: string;
  /** It could run now but has not started for a few seconds. */
  waitingForPlace?: boolean;
  /** The current attempt and the most the host will run, when the host reports them. */
  attempt?: number;
  maxAttempts?: number;
  nodeType: string;
  isAgent: boolean;
  /** The agent runs on ClaudeAgent, the Claude Agent SDK runtime. */
  isClaude: boolean;
  isClassifier: boolean;
  classifierSummary?: string;
  evaluationCount?: number;
  evaluationDeclarationError?: boolean;
  composites?: Record<string, number>;
  identity?: string;
  status?: string;
  /** Status "failed" only: the code the failure names itself by. */
  errorCode?: string;
  waitKind?: WaitKind;
  error?: string;
  startedAt?: number;
  endedAt?: number;
  runningElapsedSeconds?: number;
  declaration?: AgentFieldSchemas;
  instructionLine?: string;
  mapItems?: { id: string; status?: string; errorCode?: string; waitKind?: WaitKind }[];
  /** A state machine's current state (machine mode only). */
  current?: boolean;
  /** Keeps state identity visible even when task details are collapsed. */
  machineState?: boolean;
  /** A state's hooks and reactions, one row each (machines that declare reactions). */
  hookRows?: { trigger: string; work: string; onOpenWork?: () => void }[];
  /** Absolute Unix seconds of the current state's next tick. */
  nextTick?: number;
  /** What the current state waits for ("Waiting for approval"), when the run waits. */
  waitLabel?: string;
  /** The run this start/call node started; opens that run's page. */
  childRun?: GraphChildRun;
  /** The integrations the step declares; absent when it declares none. */
  integrations?: StepIntegrationsResult;
  descriptionsExpanded: boolean;
  /** Absent on a read-only graph: the card opens nothing. */
  onOpen?: () => void;
  inspectionDisabled?: boolean;
}

type MapItemDot = NonNullable<CardData["mapItems"]>[number];

/** How a map item's dot reads: its run state, or not started yet. */
function mapItemTone(item: MapItemDot) {
  if (item.status === undefined) return undefined;
  const tone = stepTone(item);
  const waiting =
    item.status.toLowerCase() === "waiting" || (item.waitKind && tone === "active");
  return waiting ? (item.waitKind === "decision" ? "warning" : "neutral") : tone;
}

/**
 * A mapped step's items as small status dots, for a glance at how the map went;
 * clicking anywhere on the card inspects the step, whose Run I/O steps through items.
 */
function MapItemDots({ items }: { items: MapItemDot[] }) {
  const tones = items.map(mapItemTone);
  const count = (wanted: (tone: ReturnType<typeof mapItemTone>) => boolean) =>
    tones.filter(wanted).length;
  const summary = [
    `${count((tone) => tone === "success" || tone === "reused")} done`,
    ...(
      [
        [count((tone) => tone === "danger"), "failed"],
        [items.filter(agentCouldNotFinish).length, "couldn't finish"],
        [count((tone) => tone === "skipped"), "skipped"],
        [count((tone) => tone === "active"), "running"],
        [
          tones.filter(
            (tone, index) =>
              (tone === "warning" || tone === "neutral") && !agentCouldNotFinish(items[index]),
          ).length,
          "waiting",
        ],
        [count((tone) => tone === undefined), "not started"],
      ] as const
    )
      .filter(([value]) => value > 0)
      .map(([value, label]) => `${value} ${label}`),
  ].join(" · ");
  return (
    <div className="node-map-items pointer-events-none relative z-[3] grid gap-1.5">
      <div
        className="flex flex-wrap gap-[1.5px]"
        role="img"
        aria-label={`${items.length} map items: ${summary}`}
      >
        {items.map((item, index) => {
          const tone = tones[index];
          return (
            <span
              key={item.id}
              data-item-state={tone ?? "not-started"}
              className={`size-[5px] shrink-0 rounded-full ${tone === "active" ? "animate-pulse motion-reduce:animate-none" : ""}`}
              style={
                tone === undefined
                  ? { boxShadow: "inset 0 0 0 1px var(--color-line-strong)" }
                  : { background: statusToneColor[tone] }
              }
            />
          );
        })}
      </div>
      <span className="font-mono text-[9px] text-secondary">{summary}</span>
    </div>
  );
}

interface InputDotData extends Record<string, unknown> {
  typeName?: string;
  trigger?: TriggerKind;
  cron?: string;
  /** What scheduled runs start with; only for a cron workflow's definition. */
  scheduleNote?: string;
  error?: string;
  onOpen?: () => void;
  inspectionDisabled?: boolean;
}

function fields(value: unknown): FieldMetadata[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item) => {
    if (!isUnknownRecord(item) || typeof item.name !== "string") return [];
    return [
      {
        name: item.name,
        type:
          typeof item.type === "string"
            ? item.type
            : typeof item.annotation === "string"
              ? item.annotation
              : undefined,
        description: typeof item.description === "string" ? item.description : undefined,
      },
    ];
  });
}

/** Validate a published agent declaration; malformed declarations throw. */
export function parseAgentDeclaration(raw: string | undefined): AgentDeclaration | undefined {
  if (!raw) return undefined;
  const declaration = AgentDeclarationSchema.parse(JSON.parse(raw));
  const field = ({ name, annotation, description }: FieldDeclaration): FieldMetadata => ({
    name,
    type: annotation,
    description,
  });
  const signature = {
    instructions: declaration.signature.instructions,
    inputs: declaration.signature.inputs.map(field),
    outputs: declaration.signature.outputs.map(field),
  };
  const tool = ({ name, source_code }: { name: string; source_code: string }) => ({
    name,
    sourceCode: source_code || undefined,
  });
  const { runtime } = declaration;
  const stepSkills = declaration.skills.map(({ name, description, instructions, files }) => ({
    name,
    description,
    instructions,
    packages: [],
    modules: [],
    files,
  }));
  if (runtime.kind === "claude_agent") {
    return {
      ...signature,
      runtimeKind: runtime.kind,
      model: { main: { source: "step override", identity: runtime.model } },
      runtime: { ...runtime.settings, builtin_tools: runtime.builtin_tools },
      skills: stepSkills,
      tools: declaration.tools.map(tool),
    };
  }
  if (runtime.kind === "openai_agent") {
    return {
      ...signature,
      runtimeKind: runtime.kind,
      model: { main: { source: "step override", identity: runtime.model } },
      runtime: { ...runtime.settings, builtin_tools: runtime.builtin_tools },
      skills: stepSkills,
      tools: declaration.tools.map(tool),
    };
  }
  return {
    ...signature,
    runtimeKind: runtime.kind,
    model: runtime.models,
    runtime: runtime.settings,
    // The step's Agent Skills, then PredictRLM's own.
    skills: [
      ...stepSkills,
      ...runtime.skills.map(({ name, instructions, packages, modules }) => ({
        name,
        instructions,
        packages,
        modules,
        files: [],
      })),
    ],
    // Skill tools first, then the step's own, as the agent sees them.
    tools: [...runtime.skill_tools, ...declaration.tools].map(tool),
  };
}

export function parseAgentFieldSchemas(raw: string | undefined): AgentFieldSchemas | undefined {
  if (!raw) return undefined;
  try {
    const metadata: unknown = JSON.parse(raw);
    if (!isUnknownRecord(metadata)) return undefined;
    return {
      inputs: fields(metadata.inputs),
      outputs: fields(metadata.outputs),
    };
  } catch {
    return undefined;
  }
}
/**
 * An agent's description on its step card: the first non-empty line of its Signature's own
 * instructions, as the local operator records it for a run (`signature_instruction_line`).
 */
export function firstInstructionLine(instructions: string | undefined): string | undefined {
  return (
    instructions
      ?.split(/\r?\n/)
      .map((line) => line.trim())
      .find(Boolean) || undefined
  );
}

const NODE_DETAIL_ZOOM_THRESHOLD = 1.0;
const NODE_DESCRIPTION_ZOOM_THRESHOLD = 0.65;
// Zooms where a node card changes what it shows.
const NODE_DETAIL_ZOOM_STEPS = [NODE_DESCRIPTION_ZOOM_THRESHOLD, NODE_DETAIL_ZOOM_THRESHOLD];
const MIN_ZOOM = 0.25;
const RESERVED_MIN_ZOOM = 0.12;
// Machines keep their state identity and arc labels readable; beyond this floor
// the shared canvas uses its existing pan/zoom controls rather than shrinking.
const MACHINE_MIN_ZOOM = 0.4;
const MAX_ZOOM = 1.8;
/** Double-clicking a node zooms in to at least this (never out). */
const NODE_FOCUS_ZOOM = 1.5;
// Keep state identity readable independently of the arc-label fit. A small
// margin above 11 px avoids subpixel rounding below the readable screen size.
const MIN_STATE_TEXT_PX = 11.25;
/** A state's hook rows read smaller than its name, so the card stays light. */
const HOOK_TEXT_PX = 8.5;

export const NodeDuration = memo(
  ({
    startedAt,
    endedAt,
    runningElapsedSeconds,
    running,
    compact,
  }: {
    startedAt: number;
    endedAt?: number;
    running: boolean;
    runningElapsedSeconds: number;
    compact: boolean;
  }) => {
    const elapsedSeconds = useStepElapsedSeconds({
      startedAt,
      endedAt,
      running,
      runningElapsedSeconds,
    });
    return (
      <span
        className={`node-duration absolute font-mono text-muted transition-[font-size] duration-150 ease-out motion-reduce:transition-none ${compact ? "top-3 right-3 text-sm" : "top-4 right-4 text-[9px]"}`}
        title={`${elapsedSeconds.toFixed(1)} seconds`}
      >
        {formatElapsedSeconds(elapsedSeconds)}
      </span>
    );
  },
);
NodeDuration.displayName = "NodeDuration";

/** "↻ 2/8" on a step's card from its second attempt on; nothing before. */
function RetryBadge({
  attempt,
  max,
  className = "mr-1.5",
}: {
  attempt?: number;
  max?: number;
  className?: string;
}) {
  if (attempt === undefined || attempt < 2) return null;
  return (
    <span
      className={`node-retry-badge rounded border border-warning-line bg-warning-surface px-1 py-px font-mono text-warning-ink normal-case ${className}`}
      title={`Attempt ${attempt}${max ? ` of ${max}` : ""}`}
    >
      ↻ {attempt}
      {max ? `/${max}` : ""}
    </span>
  );
}

// The zoom of the graph's first frame, before React Flow's viewport is live.
const FirstFrameZoom = createContext<number | undefined>(undefined);

const WorkflowNodeCard = memo(({ data, selected }: NodeProps<Node<CardData>>) => {
  // React Flow applies its starting viewport in an effect after the nodes first
  // render, so until then its store reports a zoom of 1.
  const liveZoom = useStore((state) => (state.panZoom ? state.transform[2] : undefined));
  const firstFrameZoom = useContext(FirstFrameZoom);
  const zoom = liveZoom ?? firstFrameZoom ?? 1;
  const isCompact = zoom < NODE_DETAIL_ZOOM_THRESHOLD;
  // A plain step runs Python code: its kicker is a "Python" badge, not "step".
  const hasTitleGlyph = !data.machineState || !!data.status;
  const isPythonStep =
    !data.isClassifier && !data.isAgent && !data.machineState && data.nodeType === "step";
  const showDescription =
    Boolean(data.instructionLine) && zoom >= NODE_DESCRIPTION_ZOOM_THRESHOLD;
  const hasEvaluations = data.evaluationCount !== undefined || data.evaluationDeclarationError;
  const hasEvaluationRow = hasEvaluations || Boolean(data.composites);
  const designationClass = data.isClassifier
    ? "node-classifier"
    : data.isAgent
      ? `node-agent${data.isClaude ? " node-claude" : ""}`
      : "";
  const state = data.status ?? "pending";
  const waiting =
    state === "waiting" || (data.waitKind !== undefined && statusTone(state) === "active");
  const couldNotFinish = agentCouldNotFinish({ status: state, errorCode: data.errorCode });
  const stateColor =
    statusToneColor[
      waiting
        ? // A machine's waiting state reads amber whatever it waits for.
          data.waitKind === "decision" || data.machineState
          ? "warning"
          : "neutral"
        : stepTone({ status: state, errorCode: data.errorCode })
    ];
  return (
    <article
      className={`node-card ${data.machineState ? "node-card--machine" : ""} ${data.current ? "node-card--current" : ""} ${showDescription ? "node-card--description" : ""} ${isCompact ? `node-card--compact ${hasEvaluationRow ? "min-h-[130px]" : "min-h-[100px]"} justify-center gap-0 px-4 py-3` : "min-h-[130px] gap-2 p-4"} relative flex w-[360px] cursor-pointer flex-col items-stretch rounded border text-left motion-reduce:transition-none ${designationClass} ${state === "reused" ? "border-dashed" : state === "skipped" ? "border-dotted" : ""}`}
      data-node-state={state}
      data-could-not-finish={couldNotFinish || undefined}
      data-node-wait={waiting ? data.waitKind : undefined}
      data-current={data.current || undefined}
      style={
        {
          "--node-state-color": stateColor,
          // A fitted machine can be scaled well below 1x. Its card outline must
          // remain a full screen pixel, including non-current states.
          borderWidth: data.machineState ? `${1 / zoom}px` : undefined,
          outline: selected ? `${2 / zoom}px solid var(--color-acid)` : undefined,
          outlineOffset: selected ? "2px" : undefined,
        } as CSSProperties
      }
      data-node-kind={data.isClassifier ? "classifier" : data.isAgent ? "agent" : "standard"}
      aria-disabled={data.inspectionDisabled || undefined}
    >
      {data.isClaude && (
        <ClaudeLogo
          title="Runs on the Claude Agent SDK"
          className={`node-claude-logo pointer-events-none absolute z-[3] transition-[width,height] duration-150 ease-out motion-reduce:transition-none ${isCompact ? "top-3 left-3 size-7" : "top-[17px] left-4 size-4"}`}
        />
      )}
      <Handle
        id="target-left"
        className="node-handle pointer-events-none size-px! min-h-0! min-w-0! border-0! bg-transparent! opacity-0"
        type="target"
        position={Position.Left}
        isConnectable={false}
      />
      <Handle
        id="target-bottom"
        className="node-handle pointer-events-none size-px! min-h-0! min-w-0! border-0! bg-transparent! opacity-0"
        type="target"
        position={Position.Bottom}
        isConnectable={false}
      />
      <Handle
        id="target-top"
        className="node-handle pointer-events-none size-px! min-h-0! min-w-0! border-0! bg-transparent! opacity-0"
        type="target"
        position={Position.Top}
        isConnectable={false}
      />
      <Handle
        id="target-right"
        className="node-handle pointer-events-none size-px! min-h-0! min-w-0! border-0! bg-transparent! opacity-0"
        type="target"
        position={Position.Right}
        isConnectable={false}
      />
      {data.onOpen && (
        <button
          type="button"
          className="node-card-action absolute inset-0 z-[2] cursor-pointer rounded-[inherit] border-0 bg-transparent p-0 focus-visible:outline-3 focus-visible:outline-offset-3 focus-visible:outline-acid"
          onClick={data.onOpen}
          disabled={data.inspectionDisabled}
          aria-label={`Inspect ${data.label}${data.identity ? ` ${data.identity}` : ""}`}
          aria-description={
            data.evaluationDeclarationError
              ? "Evaluation declaration unavailable"
              : data.evaluationCount !== undefined
                ? `${data.evaluationCount} evaluation ${data.evaluationCount === 1 ? "metric" : "metrics"} configured`
                : undefined
          }
        />
      )}
      <header
        className={`node-header relative ${
          isCompact
            ? "grid min-h-0 flex-1 grid-cols-[minmax(0,1fr)] grid-rows-[1fr_auto_1fr] items-center gap-0 pr-0 text-center"
            : "flex min-h-10 flex-col items-start gap-1"
        }`}
      >
        <span
          style={
            data.machineState
              ? {
                  fontSize: `${Math.max(12, MIN_STATE_TEXT_PX / zoom)}px`,
                  letterSpacing: "0.04em",
                }
              : undefined
          }
          className={`${data.isClassifier || data.isAgent || isPythonStep ? `mb-1 inline-flex items-center gap-1 rounded px-1.5 py-0.5 ${data.isClassifier ? "node-classifier-identity bg-classifier-light text-classifier" : data.isClaude ? `node-agent-identity bg-claude/10 text-claude ${isCompact ? "" : "ml-6"}` : data.isAgent ? "node-agent-identity bg-agent/10 text-agent" : "node-python-identity bg-ink/[0.06] text-ink/80"}` : "node-card-meta text-secondary"} node-kicker font-mono ${isCompact && data.isAgent ? "text-sm" : "text-[8px]"} tracking-[.12em] uppercase`}
        >
          {capText(
            <>
              {data.isClassifier ? (
                <ListFilter aria-hidden="true" className="size-3" />
              ) : data.isAgent ? (
                <Bot aria-hidden="true" className={isCompact ? "size-4" : "size-3"} />
              ) : isPythonStep ? (
                <PythonLogo className="size-3 p-[1.5px]" />
              ) : null}
              {data.isClassifier
                ? "Classifier"
                : data.isAgent
                  ? "Agent"
                  : isPythonStep
                    ? "Python"
                    : data.nodeType}
            </>,
          )}
        </span>
        <strong
          style={
            data.machineState
              ? {
                  fontSize: `${Math.max(isCompact ? 20 : 14, MIN_STATE_TEXT_PX / zoom)}px`,
                  overflowWrap: "anywhere",
                }
              : undefined
          }
          className={`node-title block self-stretch font-mono ${isCompact ? "text-xl" : "pr-[76px] text-sm"} leading-tight text-ink`}
        >
          {capText(
            <>
              {hasTitleGlyph && (
                // The status glyph, a quarter-em from the title.
                <span className="mr-[0.25em] inline-flex">
                  <RunStatus
                    status={state}
                    errorCode={data.errorCode}
                    waitKind={data.waitKind}
                    glyphOnly
                  />
                </span>
              )}
              {data.label}
              {data.identity && ` ${data.identity}`}
            </>,
          )}
        </strong>
        {data.classifierSummary && (
          <span className="node-classifier-summary mt-1 min-w-0 self-stretch text-[9px] leading-relaxed text-classifier [overflow-wrap:anywhere]">
            {data.classifierSummary}
          </span>
        )}
        {data.instructionLine && (
          <span
            className={`node-card-meta node-instruction-line ${data.descriptionsExpanded ? "node-instruction-line--expanded" : "line-clamp-2"} min-w-0 self-stretch overflow-hidden text-ellipsis font-mono text-[9px] leading-[1.35] text-secondary`}
            title={data.instructionLine}
          >
            {data.instructionLine}
          </span>
        )}
        {data.status && (
          // The retry badge sits beside the status, not inside it: `.node-status`
          // holds only the step's state, which hosts and proofs read as its text.
          <span className="node-card-meta absolute top-[19px] right-0 inline-flex items-center font-mono text-[8px]">
            {!isCompact && <RetryBadge attempt={data.attempt} max={data.maxAttempts} />}
            <span className="node-status uppercase text-[color:var(--node-state-color)]">
              {capText(<>{data.statusLabel ?? data.status}</>)}
            </span>
          </span>
        )}
      </header>
      {data.waitLabel && (
        <p
          data-state-wait={data.waitKind}
          className="node-state-wait m-0 self-stretch font-mono leading-[1.35] font-medium text-amber [overflow-wrap:anywhere]"
          style={{ fontSize: `${Math.max(9, HOOK_TEXT_PX / zoom)}px` }}
        >
          {data.waitLabel}
        </p>
      )}
      {data.hookRows && (
        // Part of what the state is, like its name: shown at every zoom, smaller
        // than the name, and never as arrows. Each row is a key (its trigger, small
        // and muted) and a value (the work), in two aligned columns.
        <ul
          className="node-hook-rows m-0 list-none self-stretch p-0 font-mono leading-[1.35] text-secondary [overflow-wrap:anywhere]"
          style={{
            fontSize: `${Math.max(8, HOOK_TEXT_PX / zoom)}px`,
            display: "grid",
            gridTemplateColumns: "max-content minmax(0, 1fr)",
            columnGap: "0.8em",
            rowGap: "0.2em",
            alignItems: "baseline",
          }}
        >
          {data.hookRows.map((row) => (
            // textContent stays "on entry: deploy" (the colon is visually hidden).
            <li
              key={`${row.trigger}:${row.work}`}
              data-hook-row
              style={{ display: "contents" }}
            >
              {/* Not uppercased: proofs read the trigger's innerText as declared (cron). */}
              <span
                className="text-muted"
                style={{ fontSize: "0.85em", letterSpacing: "0.06em" }}
              >
                {row.trigger}
                <span className="sr-only">:</span>
              </span>{" "}
              {row.onOpenWork ? (
                <button
                  type="button"
                  className="nodrag nopan relative z-[3] min-w-0 cursor-pointer justify-self-start border-0 bg-transparent p-0 text-left font-[inherit] text-acid underline decoration-dotted underline-offset-2 hover:decoration-solid focus-visible:outline-2 focus-visible:outline-acid"
                  title={`Open workflow ${row.work}`}
                  onClick={row.onOpenWork}
                >
                  {row.work}
                </button>
              ) : (
                <span className="min-w-0 text-ink">{row.work}</span>
              )}
            </li>
          ))}
          {data.nextTick !== undefined && (
            <li data-next-tick style={{ gridColumn: "1 / -1" }}>
              next tick
              <TimerRemaining due={data.nextTick} />
            </li>
          )}
        </ul>
      )}
      {data.childRun && (
        <div className="node-child-run relative z-[3] flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 self-stretch font-mono text-[9px] text-secondary">
          <span className="tracking-[.12em] uppercase">Child run</span>
          {data.childRun.onOpen ? (
            <button
              type="button"
              onClick={data.childRun.onOpen}
              title={data.childRun.runId}
              aria-label={`Open child run ${data.childRun.name ? `${data.childRun.name}, ` : ""}${data.childRun.runId}`}
              className="nodrag nopan inline-flex min-w-0 cursor-pointer items-center gap-1 rounded border border-line bg-panel px-1.5 py-0.5 text-left text-acid [overflow-wrap:anywhere] hover:border-acid focus-visible:outline-2 focus-visible:outline-acid"
            >
              {capText(
                <>
                  {data.childRun.status && (
                    <RunStatus status={data.childRun.status} glyphOnly />
                  )}
                  {data.childRun.name || data.childRun.runId} →
                </>,
              )}
            </button>
          ) : (
            <span title={data.childRun.runId}>{data.childRun.runId}</span>
          )}
        </div>
      )}
      {data.reusedFromRunId && data.onOpenReusedSource && (
        <ReusedFromLink
          runId={data.reusedFromRunId}
          onOpen={data.onOpenReusedSource}
          className={`nodrag relative z-[3] ${isCompact ? "text-sm" : ""}`}
        />
      )}
      {couldNotFinish && (
        <span
          className={`node-could-not-finish pointer-events-none relative z-[3] font-mono text-amber ${isCompact ? "text-sm" : "text-[9px]"}`}
        >
          {AGENT_COULD_NOT_FINISH_LABEL}
        </span>
      )}
      {state === "skipped" && data.skipReason && (
        <span
          className={`node-skip-reason pointer-events-none relative z-[3] line-clamp-2 font-mono text-run-status-skipped [overflow-wrap:anywhere] ${isCompact ? "text-sm" : "text-[9px]"}`}
          title={data.skipReason}
        >
          {skipLabel(data.skipReason)}
        </span>
      )}
      {data.waitingForPlace && (
        <span
          className={`node-waiting-for-place pointer-events-none relative z-[3] font-mono text-secondary ${isCompact ? "text-sm" : "text-[9px]"}`}
        >
          {WAITING_FOR_PLACE}
        </span>
      )}
      {data.mapItems && <MapItemDots items={data.mapItems} />}
      {data.integrations &&
        ("error" in data.integrations ? (
          <span className="node-card-meta font-mono text-[9px] text-secondary">
            {data.integrations.error}
          </span>
        ) : (
          <NodeIntegrationBadges
            declarations={data.integrations.declarations}
            compact={isCompact}
          />
        ))}
      {hasEvaluationRow && (
        <div
          className={`node-evaluation-row flex min-w-0 items-center gap-2 ${isCompact ? "absolute inset-x-4 bottom-3" : "self-stretch"}`}
        >
          {hasEvaluations && (
            <span
              className={`node-evaluation-badge inline-flex shrink-0 items-center gap-1 rounded border border-classifier/20 bg-classifier-light px-1.5 py-0.5 font-mono text-classifier ${isCompact ? "text-sm" : "text-[9px]"}`}
              aria-label={
                data.evaluationDeclarationError
                  ? "Evaluation declaration unavailable"
                  : `${data.evaluationCount} evaluation metrics configured`
              }
              title={
                data.evaluationDeclarationError
                  ? "Evaluation declaration unavailable"
                  : "Configured operator-only evaluations; not a run result"
              }
            >
              {capText(
                <>
                  <FlaskConical
                    aria-hidden="true"
                    className={isCompact ? "size-4" : "size-3"}
                  />
                  {data.evaluationDeclarationError
                    ? isCompact
                      ? "!"
                      : "Evaluations · unavailable"
                    : isCompact
                      ? data.evaluationCount
                      : `Evaluations · ${data.evaluationCount}`}
                </>,
              )}
            </span>
          )}
          {data.composites && (
            <CompositeSummary
              composites={data.composites}
              compact={isCompact}
              maxVisible={3}
              className={`node-composite-summary flex min-w-0 flex-1 items-center justify-end gap-1 text-right font-mono ${isCompact ? "text-sm" : "text-[9px]"}`}
            />
          )}
        </div>
      )}
      {isCompact && (
        <RetryBadge
          attempt={data.attempt}
          max={data.maxAttempts}
          className="absolute right-3 bottom-3 text-sm"
        />
      )}
      {data.startedAt && (
        <NodeDuration
          startedAt={data.startedAt}
          endedAt={data.endedAt}
          runningElapsedSeconds={data.runningElapsedSeconds ?? 0}
          running={data.status === "running"}
          compact={isCompact}
        />
      )}
      {data.declaration && (
        <div
          className={`node-card-details field-grid grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)] overflow-hidden ${
            isCompact
              ? "min-h-0! max-h-0! gap-0! border-t-transparent! pt-0! opacity-0 pointer-events-none"
              : "gap-6 border-t border-line pt-2.5"
          }`}
        >
          <section
            className="node-fields node-inputs min-w-0 overflow-hidden [&>small]:mb-1.5 [&>small]:block [&>small]:font-mono [&>small]:text-[7px] [&>small]:tracking-[.08em] [&>small]:text-muted [&>small]:uppercase"
            aria-label="Inputs"
          >
            <small>Inputs</small>
            {data.declaration.inputs.map((field) => (
              <span
                className="field node-field mt-[3px] flex min-h-3.5 min-w-0 items-start justify-start gap-1 font-mono text-[7px]/[1.35] text-field-ink [&>code]:min-w-0 [&>code]:[overflow-wrap:break-word] [&>code]:text-[7px] [&>code]:text-muted"
                key={`input-${field.name}`}
              >
                <span
                  className="node-field-name max-w-full shrink-0 truncate"
                  title={field.name}
                >
                  {field.name}
                </span>
                {field.type && <code title={field.type}>{field.type}</code>}
              </span>
            ))}
          </section>
          <section
            className="node-fields node-outputs min-w-0 overflow-hidden text-right [&>small]:mb-1.5 [&>small]:block [&>small]:font-mono [&>small]:text-[7px] [&>small]:tracking-[.08em] [&>small]:text-muted [&>small]:uppercase"
            aria-label="Outputs"
          >
            <small>Outputs</small>
            {data.declaration.outputs.map((field) => (
              <span
                className="field node-field mt-[3px] flex min-h-3.5 min-w-0 items-start justify-end gap-1 font-mono text-[7px]/[1.35] text-field-ink [&>code]:min-w-0 [&>code]:[overflow-wrap:break-word] [&>code]:text-[7px] [&>code]:text-muted"
                key={`output-${field.name}`}
              >
                <span
                  className="node-field-name max-w-full shrink-0 truncate"
                  title={field.name}
                >
                  {field.name}
                </span>
                {field.type && <code title={field.type}>{field.type}</code>}
              </span>
            ))}
          </section>
        </div>
      )}
      <Handle
        id="source-right"
        className="node-handle pointer-events-none size-px! min-h-0! min-w-0! border-0! bg-transparent! opacity-0"
        type="source"
        position={Position.Right}
        isConnectable={false}
      />
      <Handle
        id="source-bottom"
        className="node-handle pointer-events-none size-px! min-h-0! min-w-0! border-0! bg-transparent! opacity-0"
        type="source"
        position={Position.Bottom}
        isConnectable={false}
      />
    </article>
  );
});
WorkflowNodeCard.displayName = "WorkflowNodeCard";

/**
 * The run input as a dot before the workflow's first steps, so it never reads as a
 * step. Clicking it opens the input panel, where its values can be edited.
 */
const WorkflowInputDot = memo(({ data, selected }: NodeProps<Node<InputDotData>>) => {
  const { zoom } = useViewport();
  const label = data.typeName ? `Inputs · ${data.typeName}` : "Run input";
  const note = data.error ?? (data.trigger ? runTriggerLabel(data.trigger) : data.scheduleNote);
  return (
    <div
      className="node-input relative grid size-7 place-items-center"
      data-node-kind="input"
      data-selected={selected || undefined}
      data-error={data.error ? true : undefined}
      data-run-trigger={data.trigger}
      data-cron={data.cron}
      title={note ? `${label}\n${note}` : label}
    >
      {data.onOpen && (
        <button
          type="button"
          className="node-card-action absolute inset-0 z-[2] cursor-pointer rounded-full border-0 bg-transparent p-0 focus-visible:outline-3 focus-visible:outline-offset-3 focus-visible:outline-acid"
          onClick={data.onOpen}
          disabled={data.inspectionDisabled}
          aria-label={`Inspect workflow input${data.typeName ? ` ${data.typeName}` : ""}`}
        />
      )}
      <span aria-hidden="true" className="node-input-dot size-6 rounded-full" />
      <span
        aria-hidden="true"
        // Under the dot, or above it in a top-to-bottom graph where its edge leaves below.
        className="node-input-label pointer-events-none absolute top-full left-1/2 mt-1 origin-top font-mono text-[11px] whitespace-nowrap [[data-orientation=vertical]_&]:top-auto [[data-orientation=vertical]_&]:bottom-full [[data-orientation=vertical]_&]:mt-0 [[data-orientation=vertical]_&]:mb-1 [[data-orientation=vertical]_&]:origin-bottom"
        // Readable at any canvas zoom.
        style={{ transform: `translateX(-50%) scale(${1 / zoom})` }}
      >
        inputs
      </span>
      <Handle
        id="source-right"
        className="node-handle pointer-events-none size-px! min-h-0! min-w-0! border-0! bg-transparent! opacity-0"
        type="source"
        position={Position.Right}
        isConnectable={false}
      />
      <Handle
        id="source-bottom"
        className="node-handle pointer-events-none size-px! min-h-0! min-w-0! border-0! bg-transparent! opacity-0"
        type="source"
        position={Position.Bottom}
        isConnectable={false}
      />
    </div>
  );
});
WorkflowInputDot.displayName = "WorkflowInputDot";

/** Diamond heads for input edges; edges refer to them by ID (see graphSelection). */
function InputEdgeMarkers() {
  return (
    <svg aria-hidden="true" className="pointer-events-none absolute size-0 overflow-hidden">
      <defs>
        {[
          [INPUT_EDGE_MARKER, "var(--color-ink)"],
          [INPUT_EDGE_MARKER_CONNECTED, "var(--color-acid)"],
        ].map(([id, color]) => (
          <marker
            key={id}
            id={id}
            viewBox="0 0 10 10"
            refX="9"
            refY="5"
            markerWidth="12"
            markerHeight="12"
            markerUnits="userSpaceOnUse"
            orient="auto"
          >
            <path d="M0 5 L5 0 L10 5 L5 10 Z" style={{ fill: color }} />
          </marker>
        ))}
      </defs>
    </svg>
  );
}

// Paths come from the layout, which routes every edge around cards and other edges.
const RoutedEdge = memo(
  ({ data, markerEnd, style }: EdgeProps<Edge<RoutedEdgeData, "routed">>) => {
    if (data === undefined) throw new Error("Routed edge is missing its path");
    return <BaseEdge path={data.path} markerEnd={markerEnd} style={style} />;
  },
);
RoutedEdge.displayName = "RoutedEdge";

function TimerRemaining({ due }: { due: number }) {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now() / 1000), 250);
    return () => window.clearInterval(timer);
  }, []);
  const remaining = Math.max(0, Math.ceil(due - now));
  return (
    <span className="machine-arc-countdown text-amber" data-arc-remaining={remaining}>
      {" "}
      · {remaining > 0 ? `${formatRemaining(remaining)} left` : "due"}
    </span>
  );
}

// Machine mode: arcs may cycle back or loop on a state, so they are cubic curves
// between card handles rather than routed DAG paths.
const MachineArc = memo(
  ({
    id,
    sourceX,
    sourceY,
    targetX,
    targetY,
    data,
    markerEnd,
    style,
  }: EdgeProps<Edge<MachineArcData, "machine">>) => {
    if (data === undefined) throw new Error("Machine arc is missing its data");
    // State arcs come routed around the cards; only the input dot's edge uses handles.
    const { path, label, anchor } =
      data.route ??
      machineArcPath(data, { x: sourceX, y: sourceY }, { x: targetX, y: targetY });
    return (
      <>
        <BaseEdge id={id} path={path} markerEnd={markerEnd} style={style} />
        {data.label && (
          <EdgeLabelRenderer>
            <div
              className={`machine-arc-label nodrag nopan pointer-events-none absolute inline-flex items-center gap-1 rounded border bg-panel font-mono whitespace-nowrap ${data.highlighted ? "machine-arc-label--highlight border-amber text-ink" : data.live ? "border-line-strong text-ink" : "border-line text-secondary"}`}
              style={{
                transform: `translate(${anchor === "start" ? "0" : anchor === "end" ? "-100%" : "-50%"}, -50%) translate(${label.x}px, ${label.y}px)`,
                // Sized for the readable zoom floor; routing reserves the same label size.
                fontSize: `${10 * (data.labelScale ?? 1)}px`,
                padding: `${2 * (data.labelScale ?? 1)}px ${6 * (data.labelScale ?? 1)}px`,
              }}
              data-arc-id={id}
              data-arc-kind={data.kind}
              data-arc-live={data.live || undefined}
            >
              {capText(
                <>
                  {data.timer && <Clock aria-hidden="true" className="size-3" />}
                  {data.label}
                  {data.timer?.due !== undefined && <TimerRemaining due={data.timer.due} />}
                </>,
              )}
            </div>
          </EdgeLabelRenderer>
        )}
      </>
    );
  },
);
MachineArc.displayName = "MachineArc";

const NODE_TYPES = {
  workflow: WorkflowNodeCard,
  workflowInput: WorkflowInputDot,
  decisionGate: DecisionGateNode,
};
const NODE_ORIGIN: [number, number] = [0, 0.5];
const EDGE_TYPES = { routed: RoutedEdge, machine: MachineArc };
const FIT_VIEW_OPTIONS = { padding: 0.24 };
// The floating timeline's measured reserve supplies its own clearance. Keep the
// vertical margin modest so a floor-clamped graph does not push its last labels
// under the bottom-right actions on short canvases.
const VERTICAL_FIT_VIEW_OPTIONS: FitViewOptions = {
  padding: { top: "80px", bottom: "90px", left: "40px", right: "80px" },
};

interface FirstFrame {
  viewport: Viewport;
  fitViewOptions: FitViewOptions;
}

// Node cards pick their detail level from the zoom, and React Flow fits the view
// only after it has measured the rendered cards. Mounted at its default zoom of 1,
// a large graph rendered full cards first and then switched to compact cards,
// animating the hidden content away in visible frames. Instead, start at the fit
// computed from the layout React Flow is given, and keep its measured fit at the
// same detail level, so the first frame is already final.
export function firstFrameFor(
  nodes: readonly Node[],
  canvas: CanvasSize | undefined,
  options: FitViewOptions,
  minZoom = MIN_ZOOM,
): FirstFrame | undefined {
  if (!canvas?.width || !canvas.height || nodes.length === 0) return undefined;
  const fitMax = options.maxZoom ?? MAX_ZOOM;
  const viewport = getViewportForBounds(
    nodeBounds(nodes),
    canvas.width,
    canvas.height,
    minZoom,
    fitMax,
    options.padding ?? 0.1,
  );
  const below = NODE_DETAIL_ZOOM_STEPS.filter((step) => step <= viewport.zoom);
  const above = NODE_DETAIL_ZOOM_STEPS.filter((step) => step > viewport.zoom);
  return {
    viewport,
    fitViewOptions: {
      ...options,
      minZoom: Math.max(minZoom, ...below),
      // Detail thresholds are inclusive, so stay just under the next one.
      maxZoom: Math.min(fitMax, above.length > 0 ? Math.min(...above) - 0.001 : MAX_ZOOM),
    },
  };
}

/** The cards' bounding box in flow coordinates, as React Flow fits it. */
function nodeBounds(nodes: readonly Node[]) {
  let left = Infinity;
  let top = Infinity;
  let right = -Infinity;
  let bottom = -Infinity;
  for (const node of nodes) {
    const width = node.measured?.width ?? DEFAULT_NODE_SIZE.width;
    const height = node.measured?.height ?? DEFAULT_NODE_SIZE.height;
    const x = node.position.x - NODE_ORIGIN[0] * width;
    const y = node.position.y - NODE_ORIGIN[1] * height;
    left = Math.min(left, x);
    top = Math.min(top, y);
    right = Math.max(right, x + width);
    bottom = Math.max(bottom, y + height);
  }
  return { x: left, y: top, width: right - left, height: bottom - top };
}

/** Where a machine's input dot sits, before its initial state. */
function machineInputPosition(initial: XYPosition, orientation: GraphOrientation): XYPosition {
  return orientation === "horizontal"
    ? { x: initial.x - 150, y: initial.y }
    : { x: initial.x + DEFAULT_NODE_SIZE.width / 2 - 14, y: initial.y - 170 };
}

/**
 * The panel floating over the canvas's top-left corner (the runs panel): its right
 * edge (`width`) and, when known, its bottom edge (`height`), from the canvas origin.
 */
export interface CanvasReserve {
  width: number;
  height?: number;
}

/** Which side of the floating panel the graph is fitted on: beside it or below it. */
export type ReserveSide = "beside" | "below";

const RESERVE_GAP = 16;
/**
 * Left margin a graph fitted below the runs panel keeps clear of the canvas
 * controls (bottom left, 15 px in and 32 px wide), with room for the input dot's
 * label, which is centred under the dot at a fixed screen size.
 */
export const CONTROLS_CLEARANCE = 76;

/**
 * Keeps the fitted graph clear of a panel floating over the canvas's left edge (the
 * run timeline): the layout's own left margin starts past the panel's right edge.
 * Only the panel's width counts, and it is fixed, so the graph never re-fits when
 * the panel grows (runs, state entries or waits loading).
 */
export function reserveFit(
  options: FitViewOptions,
  reserve: CanvasReserve | undefined,
  side: ReserveSide = "beside",
): FitViewOptions {
  if (!reserve) return options;
  const padding = options.padding ?? 0.1;
  // A ratio padding (the flow layouts) becomes an even pixel margin.
  const even =
    typeof padding === "number" ? (`${Math.round(padding * 200)}px` as const) : undefined;
  if (!even && typeof padding !== "object") return options;
  const base = (
    even ? { top: even, right: even, bottom: even, left: even } : padding
  ) as Record<"top" | "right" | "bottom" | "left", `${number}px`>;
  if (side === "below" && reserve.height !== undefined) {
    const top = Number.parseFloat(base.top ?? "0") || 0;
    const left = Number.parseFloat(base.left ?? "0") || 0;
    return {
      ...options,
      padding: {
        ...base,
        top: `${reserve.height + RESERVE_GAP + top}px` as const,
        // Below the panel the graph reaches the bottom-left canvas controls.
        left: `${Math.max(left, CONTROLS_CLEARANCE)}px` as const,
      },
    };
  }
  const left = Number.parseFloat(base.left ?? "0") || 0;
  return {
    ...options,
    padding: { ...base, left: `${reserve.width + RESERVE_GAP + left}px` as const },
  };
}

/**
 * The side of the floating panel that costs the graph less zoom. A wide, short graph
 * (a horizontal machine) fits larger below the panel than beside it; a tall one beside.
 * Beside is kept unless below is clearly larger, so small changes do not flip it.
 */
export function reserveSide(
  options: FitViewOptions,
  reserve: CanvasReserve | undefined,
  nodes: readonly Node[],
  canvas: CanvasSize | undefined,
  minZoom: number,
): ReserveSide {
  if (reserve?.height === undefined) return "beside";
  const beside = firstFrameFor(nodes, canvas, reserveFit(options, reserve, "beside"), minZoom);
  const below = firstFrameFor(nodes, canvas, reserveFit(options, reserve, "below"), minZoom);
  if (!beside || !below) return "beside";
  return below.viewport.zoom > beside.viewport.zoom * 1.05 ? "below" : "beside";
}

/**
 * The fit options for a graph beside or below the floating panel. A new label
 * scale moves the cards (wider gaps between ranks), so it yields a new options
 * object, which re-fits the graph; otherwise the identity is kept (no re-fit).
 */
export function useFitViewOptions(
  base: FitViewOptions,
  reserve: CanvasReserve | undefined,
  side: ReserveSide,
  labelScale: number,
): FitViewOptions {
  return useMemo(
    () => ({ ...reserveFit(base, reserve, side) }),
    // labelScale is not read, but a new scale must re-fit.
    [base, labelScale, reserve, side],
  );
}

function MeasureGraphHandles({ nodes }: { nodes: readonly Node[] }) {
  const { viewportInitialized } = useReactFlow();
  const updateNodeInternals = useUpdateNodeInternals();
  useEffect(() => {
    if (!viewportInitialized) return;
    // A controlled-node commit can clear handle bounds after ResizeObserver's
    // initial measurement. Equal-sized replacement nodes then never resize.
    // The public hook measures their committed DOM on the next animation frame.
    updateNodeInternals(nodes.map((node) => node.id));
  }, [nodes, updateNodeInternals, viewportInitialized]);
  return null;
}

function FitGraphOnWidthChange({
  options,
  userMoved,
}: {
  options: FitViewOptions;
  /** Set once the user zooms or pans the graph; a re-fit clears it. */
  userMoved: RefObject<boolean>;
}) {
  const width = useStore((state) => state.width);
  const { fitView } = useReactFlow();
  const previousWidth = useRef(width);
  const previousOptions = useRef(options);

  useEffect(() => {
    const previous = previousWidth.current;
    const optionsChanged = previousOptions.current !== options;
    previousWidth.current = width;
    previousOptions.current = options;
    // Initial fitting belongs to React Flow. A changed canvas width (the inspector
    // or runs panel opening, a window resize) never re-fits: the graph keeps its
    // zoom and position, and the panel simply covers or reveals its edge.
    // Re-fit only when the fit options change (the side of the runs panel, the arc
    // label scale), and not once the user has zoomed or panned: that would undo
    // their zoom, and the re-fit's own zoom could flip the options back.
    if (previous <= 0 || width <= 0 || !optionsChanged || userMoved.current) return;
    userMoved.current = false;
    const frame = requestAnimationFrame(() => void fitView(options));
    return () => cancelAnimationFrame(frame);
  }, [width, fitView, options]);

  return null;
}

/** A step node the timeline points at (a `.map` item highlights its parent card). */
function highlightedNode(highlight: GraphHighlight | undefined, nodeId: string) {
  const target = highlight?.nodeId;
  return target !== undefined && (target === nodeId || target.startsWith(`${nodeId}[`));
}

function invocationIdentity(nodeId: string, label: string): string {
  const suffix = nodeId.startsWith(`${label}_`) ? nodeId.slice(label.length + 1) : "";
  if (suffix && /^\d+$/.test(suffix)) return `#${suffix}`;
  // A node labelled other than its ID (a call shows its child's name) keeps the ID's number.
  const number = /_(\d+)$/.exec(nodeId)?.[1];
  return number ? `#${number}` : nodeId;
}

type TopologyView = Pick<
  WorkflowTopologyMsg,
  | "nodeIds"
  | "graph"
  | "nodeTypes"
  | "displayNames"
  | "agentInstructionLines"
  | "standardStepDocstringLines"
  | "classifierMetadataJson"
  | "evaluationMetadataJson"
  | "stepInterfaceJson"
  | "inputDeclarationJson"
  | "mapSpecs"
>;

/** A child run a call/start node created or attached to (from the run's lineage). */
export interface GraphChildRun {
  runId: string;
  /** Its flow or machine name and key, e.g. "support_ticket #611". */
  name: string;
  status?: string;
  /** Absent while the child's run summary is not known yet. */
  onOpen?: () => void;
}

interface GraphCanvasProps {
  /** Draws a state machine with the same cards, canvas and controls as a flow. */
  machine?: MachineGraphView;
  workflow?: FlowInfoMsg;
  runTopology?: WorkflowTopologyMsg;
  runNodes?: NodeSnapshotMsg[];
  waits?: readonly WaitCard[];
  expansions?: Record<string, number>;
  /** Steps that could run now but have not started (waitingSteps). */
  waitingNodes?: readonly string[];
  /** How the displayed run started, such as "manual" or "scheduled". */
  runTriggeredBy?: TriggerKind;
  evaluations?: Record<string, EvaluationRecord>;
  /**
   * The current definition's integrations, for the badges on step cards. A run's
   * own topology does not record them, so a run shows what its steps declare now.
   */
  integrationsWorkflow?: FlowInfoMsg;
  bottomRightPanel?: ReactNode;
  /** A panel floating along the canvas's left edge; the fit keeps clear of it. */
  reserve?: CanvasReserve;
  selectedNodeId?: string;
  onClearNode?: () => void;
  /**
   * Opens a step in the host's inspector. Absent for a read-only graph (a public
   * page): cards open nothing, nothing is selectable, and the wheel scrolls the page.
   */
  onOpenNode?: (nodeId: string) => void;
  /** Start/call nodes' child runs by node ID; each card links to its child's page. */
  childRuns?: Record<string, GraphChildRun>;
  /** Opens the run holding a reused step's saved output, on that step. */
  onOpenReusedSource?: (runId: string, nodeId: string) => void;
  inspectionDisabled?: boolean;
  /**
   * What the run timeline points at (a hovered or selected entry): a machine
   * state and its transition arc, or a step node. Drawn without re-fitting.
   */
  highlight?: GraphHighlight;
  /**
   * The largest zoom a fit picks (default: the controls' maximum). A small graph
   * then keeps its cards at that size, centred, instead of filling the canvas; the
   * controls still zoom further.
   */
  maxFitZoom?: number;
  /**
   * The decisions' declarations by node ID, for a run's graph (a definition's come
   * from its own wait specs). Without one a run's gate shows what its wait card holds.
   */
  decisionSpecs?: Record<string, DecisionSpec>;
  /** Opens the decision form of a waiting decision node. */
  onDecide?: (nodeId: string) => void;
}

const NO_NODES: readonly string[] = [];

function GraphCanvasView({
  machine,
  workflow,
  runTopology,
  runNodes = [],
  waits = [],
  expansions = {},
  waitingNodes = NO_NODES,
  runTriggeredBy,
  evaluations,
  integrationsWorkflow,
  bottomRightPanel,
  reserve,
  selectedNodeId,
  onClearNode,
  onOpenNode,
  childRuns,
  onOpenReusedSource,
  inspectionDisabled = false,
  highlight,
  maxFitZoom,
  decisionSpecs: runDecisionSpecs,
  onDecide,
}: GraphCanvasProps) {
  const { containerRef, orientation, toggleOrientation, canvasSize } = useGraphOrientation();
  const layoutFitViewOptions =
    orientation === "vertical" ? VERTICAL_FIT_VIEW_OPTIONS : FIT_VIEW_OPTIONS;
  // A stable identity: new options re-fit.
  const baseFitViewOptions = useMemo(
    () =>
      maxFitZoom === undefined
        ? layoutFitViewOptions
        : { ...layoutFitViewOptions, maxZoom: maxFitZoom },
    [layoutFitViewOptions, maxFitZoom],
  );
  const [descriptionsExpanded, setDescriptionsExpanded] = useState(false);
  const isCurrentWorkflow = workflow !== undefined && runTopology === undefined;
  const topology = useMemo<TopologyView | undefined>(() => {
    if (runTopology) return runTopology;
    if (!workflow) return undefined;
    return {
      nodeIds: workflow.nodeIds,
      mapSpecs: workflow.mapSpecs,
      graph: workflow.graph,
      nodeTypes: workflow.nodeTypes,
      displayNames: workflow.displayNames,
      agentInstructionLines: {},
      standardStepDocstringLines: workflow.standardStepDocstringLines,
      classifierMetadataJson: workflow.classifierMetadataJson,
      evaluationMetadataJson: workflow.evaluationMetadataJson,
      stepInterfaceJson: workflow.stepInterfaceJson,
      inputDeclarationJson: workflow.inputDeclarationJson,
    };
  }, [runTopology, workflow]);
  const calls = (workflow ?? integrationsWorkflow)?.callStarts;
  const { groupedTopology, foldedCalls } = useMemo(() => {
    if (!topology)
      return { groupedTopology: undefined, foldedCalls: {} as Record<string, string> };
    const parents = new Set(Object.keys(topology.mapSpecs));
    const { topology: folded, folded: foldedCalls } = foldCalls(topology, calls ?? {});
    return {
      groupedTopology: {
        ...folded,
        nodeIds: folded.nodeIds.filter(
          (id) => ![...parents].some((parent) => id.startsWith(`${parent}[`)),
        ),
      },
      foldedCalls,
    };
  }, [calls, topology]);
  const rawInputDeclaration = topology?.inputDeclarationJson ?? "";
  const inputDeclaration = useMemo(() => {
    try {
      return { declaration: decodeWorkflowInputDeclaration(rawInputDeclaration) };
    } catch {
      return { error: "Input declaration unavailable" };
    }
  }, [rawInputDeclaration]);
  const hasInputNode = rawInputDeclaration !== "";
  // The input dot leads the graph, with edges into the workflow's first steps.
  const topologyNodeIds = useMemo(
    () =>
      groupedTopology && hasInputNode
        ? [INPUT_NODE_ID, ...groupedTopology.nodeIds]
        : groupedTopology?.nodeIds,
    [hasInputNode, groupedTopology],
  );
  const topologyGraph = useMemo(
    () =>
      groupedTopology && hasInputNode
        ? {
            ...groupedTopology.graph,
            [INPUT_NODE_ID]: {
              children: groupedTopology.nodeIds.filter(
                (nodeId) =>
                  !Object.values(groupedTopology.graph).some(({ children }) =>
                    children.includes(nodeId),
                  ),
              ),
            },
          }
        : groupedTopology?.graph,
    [hasInputNode, groupedTopology],
  );
  const [ownMachineSelected, setMachineSelected] = useState<string>();
  // A run page owns the selection (its timeline filter); a definition keeps its own.
  const machineSelected = machine?.onOpenState ? machine.selected : ownMachineSelected;
  const graphNodeIds = useMemo(
    () =>
      machine
        ? [...(hasInputNode ? [INPUT_NODE_ID] : []), ...Object.keys(machine.spec.states)]
        : topologyNodeIds,
    [hasInputNode, machine, topologyNodeIds],
  );
  const [nodeMeasurements, setNodeMeasurements] = useState<
    ReadonlyMap<string, { width: number; height: number }>
  >(() => new Map());
  const onNodesChange = useCallback(
    (changes: NodeChange[]) => {
      setNodeMeasurements((current) => {
        let next: Map<string, { width: number; height: number }> | undefined;
        for (const change of changes) {
          if (change.type !== "dimensions" || !change.dimensions) continue;
          const previous = current.get(change.id);
          if (
            previous?.width === change.dimensions.width &&
            previous?.height === change.dimensions.height
          ) {
            continue;
          }
          next ??= new Map(current);
          next.set(change.id, change.dimensions);
        }
        if (!next) return current;
        const nodeIds = new Set(graphNodeIds);
        for (const nodeId of next.keys()) {
          if (!nodeIds.has(nodeId)) next.delete(nodeId);
        }
        return next;
      });
    },
    [graphNodeIds],
  );
  const layout = useMemo(
    () =>
      topologyNodeIds && topologyGraph
        ? createGraphLayout({ nodeIds: topologyNodeIds, graph: topologyGraph }, orientation)
        : { edges: [], layers: [], chains: {} },
    [topologyGraph, topologyNodeIds, orientation],
  );
  const { positions, paths } = useMemo(
    () => arrangeGraph(layout, nodeMeasurements, orientation),
    [layout, nodeMeasurements, orientation],
  );
  const edges = useMemo(
    () =>
      highlightConnectedEdges(
        layout.edges.map((edge) => ({ ...edge, data: { path: paths[edge.id] } })),
        selectedNodeId,
      ),
    [layout.edges, paths, selectedNodeId],
  );
  const openCallbacks = useMemo(
    () =>
      Object.fromEntries(
        onOpenNode
          ? (topologyNodeIds ?? []).map((nodeId) => [nodeId, () => onOpenNode(nodeId)])
          : [],
      ),
    [onOpenNode, topologyNodeIds],
  );
  const agentNodeIds = useMemo(
    () =>
      new Set(
        runTopology
          ? Object.keys(runTopology.agentFieldSchemasJson)
          : (workflow?.agentNodeIds ?? []),
      ),
    [runTopology, workflow],
  );
  const classifierMetadata = topology?.classifierMetadataJson;
  const classifierCards = useMemo(
    () =>
      Object.fromEntries(
        Object.entries(classifierMetadata ?? {}).map(([nodeId, raw]) => {
          try {
            const declaration = decodeClassifierDeclaration(raw);
            const counts = { choice: 0, noul: 0, score: 0 };
            if (declaration.questions !== null) {
              for (const question of Object.values(declaration.questions)) {
                counts[question.type] += 1;
              }
            }
            const kinds = [
              counts.choice ? `${counts.choice} Choice` : "",
              counts.noul ? `${counts.noul} Noul` : "",
              counts.score ? `${counts.score} Score` : "",
            ]
              .filter(Boolean)
              .join(" · ");
            const fields: AgentFieldSchemas = {
              inputs: declaration.step_inputs.map((input) => ({
                name: input.name,
                type: input.type_name,
              })),
              outputs: [{ name: "return", type: declaration.step_output.type_name }],
            };
            return [
              nodeId,
              {
                summary:
                  declaration.questions === null ? "Runtime questions" : `Defaults: ${kinds}`,
                fields,
              },
            ];
          } catch {
            return [nodeId, { summary: "Question definition unavailable", fields: undefined }];
          }
        }),
      ),
    [classifierMetadata],
  );
  const evaluationMetadata = topology?.evaluationMetadataJson;
  const evaluationCards = useMemo<Record<string, { count?: number; error: boolean }>>(
    () =>
      Object.fromEntries(
        Object.entries(evaluationMetadata ?? {}).map(([nodeId, raw]) => {
          try {
            const declaration = decodeEvaluationDeclaration(raw);
            return [nodeId, { count: Object.keys(declaration.metrics).length, error: false }];
          } catch {
            return [nodeId, { count: undefined, error: true }];
          }
        }),
      ),
    [evaluationMetadata],
  );
  const stepInterfaces = topology?.stepInterfaceJson;
  const standardFields = useMemo(
    () =>
      Object.fromEntries(
        Object.entries(stepInterfaces ?? {})
          .filter(
            ([nodeId]) => !agentNodeIds.has(nodeId) && !Object.hasOwn(classifierCards, nodeId),
          )
          .map(([nodeId, raw]) => {
            try {
              const definition = decodeStepInterface(raw);
              const fields: AgentFieldSchemas = {
                inputs: definition.step_inputs.map((input) => ({
                  name: input.name,
                  type: input.type_name,
                })),
                outputs: [{ name: "return", type: definition.step_output.type_name }],
              };
              return [nodeId, fields];
            } catch {
              return [nodeId, undefined];
            }
          }),
      ),
    [agentNodeIds, classifierCards, stepInterfaces],
  );
  const cron = runTopology ? "" : (workflow?.cron ?? "");
  const scheduleNote = runTopology || !workflow ? undefined : scheduledInputNote(workflow);
  const inputCard = useMemo<InputDotData | undefined>(() => {
    if (!hasInputNode) return undefined;
    const { declaration, error } = inputDeclaration;
    return {
      typeName: declaration?.typeName,
      trigger: runTopology ? runTriggeredBy : undefined,
      cron: runTopology ? undefined : cron || undefined,
      scheduleNote,
      error,
      onOpen: onOpenNode ? () => onOpenNode(INPUT_NODE_ID) : undefined,
      inspectionDisabled,
    };
  }, [
    cron,
    hasInputNode,
    inputDeclaration,
    inspectionDisabled,
    onOpenNode,
    runTopology,
    runTriggeredBy,
    scheduleNote,
  ]);
  const integrationCards = useMemo(
    () =>
      Object.fromEntries(
        Object.keys(integrationsWorkflow?.integrationDeclarationsJson ?? {}).map((nodeId) => [
          nodeId,
          stepIntegrations(integrationsWorkflow, nodeId),
        ]),
      ),
    [integrationsWorkflow],
  );
  const stillWaiting = useStillWaiting(waitingNodes);
  const nodes = useMemo(() => {
    if (!topology) return [];
    const waitingLong = new Set(stillWaiting.split("\n"));
    const runtimeNodes = Object.fromEntries(runNodes.map((node) => [node.nodeId, node]));
    for (const [wait, start] of Object.entries(foldedCalls)) {
      const state = callNodeState(runtimeNodes[start], runtimeNodes[wait]);
      if (state) runtimeNodes[wait] = state;
    }
    const waitKinds = new Map(waits.map((card) => [card.nodeId, card.kind]));
    // Time, external-event and child-run waits share the clock. Decision cards
    // carry the human-action distinction even when the host only lists decisions.
    const waitKindFor = (nodeId: string): WaitKind | undefined =>
      waitKinds.get(nodeId) ??
      (topology.nodeTypes[nodeId.split("[")[0]] === "wait" ? "event" : undefined);
    const labels = Object.fromEntries(
      topology.nodeIds.map((nodeId) => [
        nodeId,
        topology.displayNames[nodeId] || runtimeNodes[nodeId]?.name || nodeId,
      ]),
    );
    // Count only drawn nodes, so a call's folded start does not number a lone start_run.
    const labelCounts = (groupedTopology?.nodeIds ?? []).reduce<Record<string, number>>(
      (counts, nodeId) => ({ ...counts, [labels[nodeId]]: (counts[labels[nodeId]] ?? 0) + 1 }),
      {},
    );
    const nodes: Node<CardData>[] = (groupedTopology?.nodeIds ?? []).map((nodeId) => {
      const runtimeNode = runtimeNodes[nodeId];
      const agentDeclaration = runTopology
        ? undefined
        : parseAgentDeclaration(workflow?.agentDeclarationsJson[nodeId]);
      const classifierCard = classifierCards[nodeId];
      const declaration = classifierCard
        ? classifierCard.fields
        : agentNodeIds.has(nodeId)
          ? runTopology
            ? parseAgentFieldSchemas(runTopology.agentFieldSchemasJson[nodeId])
            : agentDeclaration
          : standardFields[nodeId];
      const instructionLine =
        topology.agentInstructionLines[nodeId] ||
        topology.standardStepDocstringLines[nodeId] ||
        (!runTopology ? firstInstructionLine(agentDeclaration?.instructions) : undefined);
      const evaluation = runTopology ? evaluations?.[nodeId] : undefined;
      const reusedFromRunId = runtimeNode?.reusedFromRunId;
      return {
        id: nodeId,
        selected: nodeId === selectedNodeId,
        className:
          highlightedNode(highlight, nodeId) ||
          (nodeId in foldedCalls && highlightedNode(highlight, foldedCalls[nodeId]))
            ? "timeline-highlight"
            : undefined,
        type: "workflow",
        position: positions[nodeId],
        measured: nodeMeasurements.get(nodeId),
        data: {
          label:
            nodeId in topology.mapSpecs
              ? `${labels[nodeId]} ×${expansions[nodeId] ?? "?"}`
              : labels[nodeId],
          mapItems:
            nodeId in topology.mapSpecs && expansions[nodeId] !== undefined
              ? Array.from({ length: expansions[nodeId] }, (_, index) => {
                  const id = `${nodeId}[${index}]`;
                  return {
                    id,
                    status: runtimeNodes[id]?.status,
                    errorCode: runtimeNodes[id]?.errorCode,
                    waitKind: waitKindFor(id),
                  };
                })
              : undefined,
          identity:
            labelCounts[labels[nodeId]] > 1
              ? invocationIdentity(nodeId, labels[nodeId])
              : undefined,
          nodeType: topology.nodeTypes[nodeId] || runtimeNode?.nodeType || "step",
          isAgent: agentNodeIds.has(nodeId),
          isClaude: isClaudeRuntime(
            runTopology ? runTopology.agentRuntimeKinds[nodeId] : agentDeclaration?.runtimeKind,
          ),
          isClassifier: Object.hasOwn(topology.classifierMetadataJson, nodeId),
          classifierSummary: classifierCard?.summary,
          evaluationCount: evaluationCards[nodeId]?.count,
          evaluationDeclarationError: evaluationCards[nodeId]?.error,
          composites:
            evaluation?.status === "completed" ? evaluation.result.composites : undefined,
          status: runtimeNode?.status,
          errorCode: runtimeNode?.errorCode,
          waitKind: waitKindFor(nodeId),
          reusedFromRunId,
          onOpenReusedSource:
            reusedFromRunId && onOpenReusedSource
              ? () =>
                  onOpenReusedSource(reusedFromRunId, runtimeNode?.reusedFromNodeId ?? nodeId)
              : undefined,
          error: runtimeNode?.error,
          skipReason: runtimeNode?.skipReason,
          statusLabel: stepStatusLabel(
            { nodes: runNodes, expansions },
            nodeId,
            runtimeNode?.status,
            waitingNodes,
          ),
          waitingForPlace:
            waitingLong.has(nodeId) || waitingLong.has(foldedCalls[nodeId] ?? nodeId),
          attempt: runtimeNode?.attempt,
          maxAttempts: runtimeNode?.maxAttempts,
          startedAt: runtimeNode?.startedAt || undefined,
          endedAt: runtimeNode?.endedAt || undefined,
          runningElapsedSeconds: runtimeNode?.runningElapsedSeconds ?? 0,
          declaration,
          instructionLine,
          integrations: integrationCards[nodeId],
          descriptionsExpanded,
          onOpen: openCallbacks[nodeId],
          childRun: runTopology ? childRuns?.[nodeId] : undefined,
          inspectionDisabled,
        },
      };
    });
    // A human decision is a gate, not a step: its own node, fed by its declaration and,
    // in a run, by its wait card and the step that received its outcome.
    const specs = runTopology ? (runDecisionSpecs ?? {}) : decisionSpecs(workflow?.waitSpecs);
    const cards = new Map(waits.map((card) => [card.nodeId, card]));
    const gates = nodes.map((node): Node<CardData> | Node<DecisionGateData> => {
      const spec = specs[node.id];
      const mapped = node.id in topology.mapSpecs;
      const card =
        cards.get(node.id) ??
        (mapped
          ? (waits.find(
              (item) => item.nodeId.startsWith(`${node.id}[`) && item.state === "waiting",
            ) ?? waits.find((item) => item.nodeId.startsWith(`${node.id}[`)))
          : undefined);
      if (!spec && card?.kind !== "decision") return node;
      const schema = spec?.schema ?? card?.schema ?? {};
      const run = runTopology
        ? decisionRun(
            card,
            card?.state === "resolved"
              ? decisionOutcome(
                  schema,
                  topology.graph[card.nodeId]?.children ??
                    topology.graph[node.id]?.children ??
                    [],
                  (id) => runtimeNodes[id]?.stepIo,
                )
              : undefined,
          )
        : undefined;
      return {
        id: node.id,
        selected: node.selected,
        className: node.className,
        type: "decisionGate",
        // Above the cards around it, so its hover card is not covered.
        zIndex: 10,
        position: node.position,
        measured: node.measured,
        data: {
          label: labels[node.id] ?? node.id,
          identity: node.data.identity,
          spec,
          prompt: card?.prompt,
          schema: card?.schema,
          run,
          status: runTopology ? (runtimeNodes[node.id]?.status ?? undefined) : undefined,
          mapCount: mapped ? (expansions[node.id] ?? undefined) : undefined,
          onDecide:
            run?.status === "waiting" && card && onDecide
              ? () => onDecide(card.nodeId)
              : undefined,
          onOpen: node.data.onOpen,
          inspectionDisabled,
        },
      };
    });
    if (!inputCard) return gates;
    const inputNode: Node<InputDotData> = {
      id: INPUT_NODE_ID,
      selected: selectedNodeId === INPUT_NODE_ID,
      type: "workflowInput",
      position: positions[INPUT_NODE_ID],
      measured: nodeMeasurements.get(INPUT_NODE_ID),
      data: inputCard,
    };
    return [inputNode, ...gates];
  }, [
    runDecisionSpecs,
    onDecide,
    inputCard,
    agentNodeIds,
    childRuns,
    classifierCards,
    descriptionsExpanded,
    evaluationCards,
    evaluations,
    integrationCards,
    standardFields,
    inspectionDisabled,
    nodeMeasurements,
    positions,
    openCallbacks,
    runNodes,
    waits,
    expansions,
    stillWaiting,
    waitingNodes,
    foldedCalls,
    groupedTopology,
    highlight,
    onOpenNode,
    onOpenReusedSource,
    runTopology,
    selectedNodeId,
    topology,
    workflow,
  ]);

  const reserveWidth = reserve?.width;
  const reserveHeight = reserve?.height;
  const minZoom = machine
    ? MACHINE_MIN_ZOOM
    : reserveWidth !== undefined
      ? RESERVED_MIN_ZOOM
      : MIN_ZOOM;
  const reserveFor = useMemo<CanvasReserve | undefined>(
    () =>
      reserveWidth === undefined ? undefined : { width: reserveWidth, height: reserveHeight },
    [reserveHeight, reserveWidth],
  );
  // Route labels at the readable floor, independently of canvas size. Machines
  // use the workflow's single fit path; a small viewport pans, not a second
  // label/layout/fit feedback loop that shrinks the cards to keep them whole.
  const labelScale = machine ? machineLabelScale(minZoom) : 1;
  const machineLayout = useMemo(
    () => machine && layoutMachine(machine, orientation, labelScale, nodeMeasurements),
    [machine, orientation, labelScale, nodeMeasurements],
  );

  // Machine mode reuses the same cards, input dot and edge highlighting; only the
  // layout (cycle-safe ranks) and the curved arcs differ from a flow.
  const machineGraph = useMemo(() => {
    if (!machine || !machineLayout) return undefined;
    const { spec } = machine;
    const { positions, links, ranks } = machineLayout;
    // Arcs route around the cards as measured (nodes anchor at left edge, mid height).
    const boxes = Object.fromEntries(
      Object.keys(spec.states).map((name) => {
        const { width, height } = nodeMeasurements.get(name) ?? DEFAULT_NODE_SIZE;
        const { x, y } = positions[name];
        return [
          name,
          { left: x, right: x + width, top: y - height / 2, bottom: y + height / 2 },
        ];
      }),
    );
    const routes = routeMachineArcs(links, boxes, ranks, orientation, labelScale);
    // A machine with no reaction and no exit hook keeps the one-line card it always had.
    const rows = Object.values(spec.states).some(
      (state) => state.reactions?.length || state.exit_work,
    );
    const states = Object.entries(spec.states).map(
      ([name, declaration]): Node<CardData> | Node<DecisionGateData> => {
        const current = name === machine.state;
        if (declaration.decision) {
          // A decision state is the workflow's gate pill: its prompt, its answer once
          // given, and a Decide button while this run waits on it.
          const run: DecisionRun | undefined = machine.decisions?.[name];
          const open = () => {
            setMachineSelected(name);
            machine.onOpenState?.(name);
            machine.onOpenDecision?.(name);
          };
          return {
            id: name,
            type: "decisionGate",
            selected: name === machineSelected,
            className: highlight?.state === name ? "timeline-highlight" : undefined,
            zIndex: 10,
            position: positions[name],
            measured: nodeMeasurements.get(name),
            data: {
              label: name,
              spec: decisionSpec(declaration.decision.wait),
              run,
              status: current ? machine.status : undefined,
              onDecide:
                current && run?.status === "waiting" && machine.onOpenDecision
                  ? () => machine.onOpenDecision!(name)
                  : undefined,
              onOpen: machine.onOpenState || machine.onOpenDecision ? open : undefined,
              inspectionDisabled,
              machineState: true,
            },
          };
        }
        return {
          id: name,
          type: "workflow",
          selected: name === machineSelected,
          className: highlight?.state === name ? "timeline-highlight" : undefined,
          position: positions[name],
          measured: nodeMeasurements.get(name),
          data: {
            label: name,
            machineState: true,
            nodeType: declaration.final
              ? "final state"
              : name === spec.initial
                ? "initial state"
                : "state",
            isAgent: false,
            isClaude: false,
            isClassifier: false,
            current,
            status: current ? (machine.wait ? "waiting" : machine.status) : undefined,
            waitKind: current ? machine.wait?.kind : undefined,
            waitLabel: current ? machine.wait?.label : undefined,
            instructionLine: [
              !rows && declaration.work ? `work ${declaration.work}` : "",
              declaration.defer.length > 0 ? `defers ${declaration.defer.join(", ")}` : "",
            ]
              .filter(Boolean)
              .join(" · "),
            hookRows: rows
              ? stateHooks(declaration).map(({ trigger, work }) => ({
                  trigger,
                  work,
                  onOpenWork: machine.onOpenWork?.(work),
                }))
              : undefined,
            nextTick: current && machine.nextTick != null ? machine.nextTick : undefined,
            descriptionsExpanded,
            onOpen: () => {
              setMachineSelected(name);
              machine.onOpenState?.(name);
            },
            inspectionDisabled,
          },
        };
      },
    );
    const arcs: Edge<MachineArcData, "machine">[] = links.map((link) => ({
      ...link,
      data: {
        ...link.data,
        route: routes[link.id],
        labelScale,
        highlighted: arcMatches(link, highlight?.arc) || undefined,
      },
      type: "machine",
      ...machineArcHandles(link.data.kind, orientation),
    }));
    const initial = positions[spec.initial];
    const nodes: Node[] = states;
    if (inputCard && initial) {
      nodes.unshift({
        id: INPUT_NODE_ID,
        selected: selectedNodeId === INPUT_NODE_ID,
        type: "workflowInput",
        position: machineInputPosition(initial, orientation),
        measured: nodeMeasurements.get(INPUT_NODE_ID),
        data: inputCard,
      } satisfies Node<InputDotData>);
      arcs.unshift({
        id: "machine-input",
        source: INPUT_NODE_ID,
        target: spec.initial,
        type: "machine",
        ...machineArcHandles("forward", orientation),
        data: { kind: "forward", orientation, lane: 0, label: "", live: false },
      });
    }
    const selected = selectedNodeId === INPUT_NODE_ID ? INPUT_NODE_ID : machineSelected;
    const edges = highlightConnectedEdges(arcs, selected).map((edge) => {
      const data = edge.data as MachineArcData;
      if (edge.source === INPUT_NODE_ID) return edge;
      const muted = edge.className?.includes("dag-edge--muted") && !data.highlighted;
      const connected = edge.className?.includes("dag-edge--connected");
      const stroke = data.highlighted
        ? "var(--color-amber)"
        : connected
          ? "var(--color-acid)"
          : data.live
            ? "var(--color-ink)"
            : "var(--color-edge)";
      return {
        ...edge,
        className: `${edge.className ?? ""} machine-arc machine-arc--${data.kind}${data.timer ? " machine-arc--timer" : ""}${data.live ? " machine-arc--live" : ""}${data.highlighted ? " machine-arc--highlight" : ""}`,
        ariaLabel: `${edge.source} to ${edge.target}: ${data.label}${connected ? " (connected to selected node)" : ""}`,
        style: {
          ...edge.style,
          stroke,
          strokeWidth: data.highlighted ? 3.2 : connected ? 2.8 : data.live ? 1.8 : 1.4,
          // Timer arcs are dotted; muting still dashes the rest.
          strokeDasharray: muted ? "6 4" : data.timer ? "1 5" : undefined,
          strokeLinecap: data.timer ? ("round" as const) : undefined,
        },
        markerEnd: { type: MarkerType.ArrowClosed, color: stroke },
        // Stay under the arc labels, which share one layer.
        zIndex: data.highlighted ? 1 : 0,
      };
    });
    return { nodes, edges };
  }, [
    descriptionsExpanded,
    highlight,
    inputCard,
    inspectionDisabled,
    labelScale,
    machine,
    machineLayout,
    machineSelected,
    nodeMeasurements,
    orientation,
    selectedNodeId,
  ]);
  const shownNodes = machineGraph ? machineGraph.nodes : nodes;
  const shownEdges = machineGraph ? machineGraph.edges : edges;
  const side = reserveSide(baseFitViewOptions, reserveFor, shownNodes, canvasSize, minZoom);
  const fitViewOptions = useFitViewOptions(baseFitViewOptions, reserveFor, side, labelScale);

  const firstFrame = useMemo(
    () => firstFrameFor(shownNodes, canvasSize, fitViewOptions, minZoom),
    [shownNodes, canvasSize, fitViewOptions, minZoom],
  );
  // Whether the user has moved the view away from the last fit (React Flow passes
  // no event for a programmatic fit or zoom). A new graph starts fitted.
  const flowKey = JSON.stringify([orientation, graphNodeIds]);
  const userMoved = useRef(false);
  const flow = useRef<ReactFlowInstance<Node, Edge> | null>(null);
  useEffect(() => {
    userMoved.current = false;
  }, [flowKey]);

  return (
    <div ref={containerRef} className="graph-viewport" data-orientation={orientation}>
      {/* The canvas is measured before the first paint; the first frame needs its size. */}
      {canvasSize && (
        <FirstFrameZoom.Provider value={firstFrame?.viewport.zoom}>
          <ReactFlow
            // A different node set needs fresh handle measurements. A run switch can
            // replace a node with an equally sized one without a resize notification.
            key={flowKey}
            nodes={shownNodes}
            onNodesChange={onNodesChange}
            edges={shownEdges}
            nodeTypes={NODE_TYPES}
            nodeOrigin={NODE_ORIGIN}
            edgeTypes={EDGE_TYPES}
            defaultViewport={firstFrame?.viewport}
            fitView
            fitViewOptions={firstFrame?.fitViewOptions ?? fitViewOptions}
            minZoom={minZoom}
            maxZoom={MAX_ZOOM}
            onMove={(event) => {
              if (event) userMoved.current = true;
            }}
            onInit={(instance) => {
              flow.current = instance;
            }}
            // Double-click centres the node and zooms in to a readable size (never out).
            zoomOnDoubleClick={false}
            onNodeDoubleClick={(_, node) => {
              const instance = flow.current;
              if (!instance) return;
              const zoom = instance.getZoom();
              userMoved.current = true;
              void instance.fitView({
                nodes: [{ id: node.id }],
                minZoom: zoom,
                maxZoom: Math.max(zoom, NODE_FOCUS_ZOOM),
                padding: 0,
                duration: 300,
              });
            }}
            nodesDraggable={false}
            nodesConnectable={false}
            elementsSelectable={!inspectionDisabled && onOpenNode !== undefined}
            // A read-only graph sits in a scrolling page: the wheel scrolls it, drag pans.
            zoomOnScroll={onOpenNode !== undefined}
            preventScrolling={onOpenNode !== undefined}
            onPaneClick={() => {
              setMachineSelected(undefined);
              onClearNode?.();
            }}
            proOptions={{ hideAttribution: true }}
          >
            <InputEdgeMarkers />
            <MeasureGraphHandles nodes={shownNodes} />
            <FitGraphOnWidthChange options={fitViewOptions} userMoved={userMoved} />
            {bottomRightPanel && (
              <Panel
                position="bottom-right"
                className="dag-panel dag-actions-panel nodrag nopan m-3.5 rounded empty:hidden has-[>:only-child:empty]:hidden border border-line bg-overlay-panel p-[7px] shadow-[0_6px_20px_var(--color-shadow-2)]"
              >
                {bottomRightPanel}
              </Panel>
            )}
            <Background
              color={isCurrentWorkflow ? "var(--color-line)" : "var(--color-run-dots)"}
              variant={BackgroundVariant.Dots}
              gap={isCurrentWorkflow ? 18 : 24}
              size={isCurrentWorkflow ? 2.5 : 1}
            />
            <Controls
              fitViewOptions={fitViewOptions}
              onZoomIn={() => (userMoved.current = true)}
              onZoomOut={() => (userMoved.current = true)}
              onFitView={() => (userMoved.current = false)}
              aria-label="Navpanel"
              className="navpanel"
              showInteractive={false}
            >
              <ControlButton
                className="graph-description-toggle"
                aria-label="Expand node descriptions"
                aria-pressed={descriptionsExpanded}
                title={
                  descriptionsExpanded ? "Show two-line descriptions" : "Show full descriptions"
                }
                onClick={() => setDescriptionsExpanded((expanded) => !expanded)}
              >
                <Info aria-hidden="true" size={16} />
              </ControlButton>
              <div
                role="group"
                aria-label="Workflow orientation"
                className="navpanel-orientation"
              >
                <button
                  type="button"
                  className="graph-orientation-toggle"
                  aria-label={`Switch to ${orientation === "vertical" ? "horizontal" : "vertical"} workflow`}
                  title={`${orientation === "vertical" ? "Vertical" : "Horizontal"} layout. Click to switch.`}
                  onClick={toggleOrientation}
                >
                  {capText(
                    <>
                      {orientation === "vertical" ? (
                        <ArrowDown aria-hidden="true" size={17} />
                      ) : (
                        <ArrowRight aria-hidden="true" size={17} />
                      )}
                    </>,
                  )}
                </button>
              </div>
            </Controls>
          </ReactFlow>
        </FirstFrameZoom.Provider>
      )}
    </div>
  );
}

function sameRunNodeState(
  left: readonly NodeSnapshotMsg[] | undefined,
  right: readonly NodeSnapshotMsg[] | undefined,
) {
  if (left === right) return true;
  if ((left?.length ?? 0) !== (right?.length ?? 0)) return false;
  return (left ?? []).every((node, index) => {
    const other = right?.[index];
    return (
      other !== undefined &&
      node.nodeId === other.nodeId &&
      node.name === other.name &&
      node.nodeType === other.nodeType &&
      node.status === other.status &&
      node.reusedFromRunId === other.reusedFromRunId &&
      node.skipReason === other.skipReason &&
      node.error === other.error &&
      node.startedAt === other.startedAt &&
      node.endedAt === other.endedAt
    );
  });
}

function sameChildRuns(
  left: Record<string, GraphChildRun> | undefined,
  right: Record<string, GraphChildRun> | undefined,
) {
  if (left === right) return true;
  const leftIds = Object.keys(left ?? {});
  if (leftIds.length !== Object.keys(right ?? {}).length) return false;
  return leftIds.every((nodeId) => {
    const a = left![nodeId];
    const b = right?.[nodeId];
    return (
      b !== undefined &&
      a.runId === b.runId &&
      a.name === b.name &&
      a.status === b.status &&
      Boolean(a.onOpen) === Boolean(b.onOpen)
    );
  });
}

export const GraphCanvas = memo(
  GraphCanvasView,
  (left, right) =>
    left.machine === right.machine &&
    left.workflow === right.workflow &&
    left.runTopology === right.runTopology &&
    left.expansions === right.expansions &&
    left.waitingNodes?.join("\n") === right.waitingNodes?.join("\n") &&
    left.runTriggeredBy === right.runTriggeredBy &&
    left.evaluations === right.evaluations &&
    left.integrationsWorkflow === right.integrationsWorkflow &&
    left.bottomRightPanel === right.bottomRightPanel &&
    left.reserve?.width === right.reserve?.width &&
    left.reserve?.height === right.reserve?.height &&
    left.selectedNodeId === right.selectedNodeId &&
    left.onClearNode === right.onClearNode &&
    left.onOpenNode === right.onOpenNode &&
    left.onOpenReusedSource === right.onOpenReusedSource &&
    left.inspectionDisabled === right.inspectionDisabled &&
    left.highlight === right.highlight &&
    sameChildRuns(left.childRuns, right.childRuns) &&
    sameRunNodeState(left.runNodes, right.runNodes),
);
