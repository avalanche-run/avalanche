import { useEffect, useId, useMemo, useState, type ReactNode } from "react";
import { X } from "lucide-react";

import type { OperatorApi } from "./api";
import { capText } from "./capText";
import { formatElapsedSeconds } from "./elapsedDuration";
import type {
  HookRun,
  MachineInstance,
  MachineSpec,
  MachineStateEntryNode,
  MachineTransition,
} from "./machine";
import { formatDelay, reactionTrigger, stateHooks, type StateWait } from "./machineGraph";
import {
  machineStateEntries,
  useMachineStateEntryDetails,
  useReadOnReturn,
} from "./MachineWorkspace";
import type { FlowInfoMsg } from "./model";
import { PythonSource } from "./PythonSource";
import { RunStatus, WaitStatus } from "./RunStatusBadge";

/** What the state's run view reads: the run, its transitions, and how to open a hook run. */
export interface MachineStateRun {
  runId: string;
  instance: MachineInstance;
  /** What the current state waits for, when the run waits (not running work). */
  wait?: StateWait;
  /** The run's transitions read so far (the timeline's window). */
  history: readonly MachineTransition[];
  /** The transitions could not be read and none are shown: the entries are unknown. */
  historyFailure?: { error: string; cause: unknown };
  live: boolean;
  /** The host's update stream is live; its return reads unanswered entries again. */
  streamLive: boolean;
  refreshKey: string;
  /** Read the entries' event facts (not once the run's history expired). */
  facts: boolean;
  /** Read the entries' reaction runs (machines that declare reactions). */
  reactions: boolean;
  /** Shows a hook run's steps: the entry hook (no `hook`), reaction run M, or the exit hook. */
  onOpenHookRun: (entry: number, hook?: HookRun) => void;
}

const HISTORY_UNANSWERED = "We couldn't load this state's history. Try again in a moment.";

type Tab = "history" | "definition";
const TAB_LABELS: Record<Tab, string> = {
  history: "History",
  definition: "Definition",
};

/**
 * A state's side panel, opened from its card: its definition (hooks, transitions,
 * timers, deferred events, each step hook's code), and on a run page every entry of the state.
 */
export function MachineStatePanel({
  api,
  machine,
  spec,
  state,
  run,
  onOpenWork,
  onOpenState,
  onClose,
}: {
  api: OperatorApi;
  /** The machine's catalog entry, whose selector reads the state's code. */
  machine: FlowInfoMsg;
  /** The definition shown: the run's own on a run page. */
  spec: MachineSpec;
  state: string;
  run?: MachineStateRun;
  /** Opens the catalog workflow a hook runs; undefined for a hook that is one step. */
  onOpenWork: (work: string) => (() => void) | undefined;
  /** Selects another state: its card on the graph and its side panel. */
  onOpenState: (state: string) => void;
  onClose: () => void;
}) {
  const tabs: Tab[] = run ? ["history", "definition"] : ["definition"];
  const [chosen, setChosen] = useState<Tab>();
  const tab = chosen && tabs.includes(chosen) ? chosen : tabs[0];
  const tabsId = useId();
  const declaration = spec.states[state];
  const kind = declaration?.final
    ? "Final state"
    : state === spec.initial
      ? "Initial state"
      : "State";
  return (
    <aside
      aria-label={`State ${state}`}
      className="inspector inspector-machine-state relative flex h-full min-h-0 w-full min-w-0 flex-col overflow-hidden border-l border-line bg-panel"
    >
      <header className="flex shrink-0 items-start justify-between gap-3 border-b border-line px-5 pt-[19px] pb-3.5">
        <div className="min-w-0 flex-1">
          <span className="eyebrow block font-mono text-[9px] tracking-[.16em] text-acid uppercase">
            {kind}
            <span aria-hidden="true"> · </span>
            {run ? (
              <>
                Run <span className="normal-case">{run.runId}</span>
              </>
            ) : (
              "Current definition"
            )}
          </span>
          <div className="mt-1 flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-1">
            <h2 className="m-0 min-w-0 font-mono text-lg [overflow-wrap:anywhere]">{state}</h2>
            {run && run.instance.state === state && (
              <span
                className={`avalanche-cap-center font-mono text-[8px] uppercase ${run.wait ? "text-amber" : "text-acid"}`}
              >
                {capText(
                  <>
                    {run.instance.finished ? "ended here" : run.wait ? "waiting" : "current"}
                  </>,
                )}
              </span>
            )}
          </div>
          {run?.wait && run.instance.state === state && <StateWaitNote wait={run.wait} />}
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
      {tabs.length > 1 && (
        <div
          className="inspector-tabs flex shrink-0 border-b border-line px-2.5"
          role="tablist"
          aria-label="State views"
        >
          {tabs.map((item) => (
            <button
              key={item}
              type="button"
              role="tab"
              id={`${tabsId}-${item}`}
              aria-controls={`${tabsId}-panel`}
              aria-selected={tab === item}
              tabIndex={tab === item ? 0 : -1}
              className={`flex-1 cursor-pointer border-0 border-b-2 bg-transparent px-[9px] pt-[11px] pb-[9px] font-mono text-[9px] uppercase focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-acid ${tab === item ? "border-acid text-acid" : "border-transparent text-muted"}`}
              onClick={() => setChosen(item)}
            >
              {TAB_LABELS[item]}
            </button>
          ))}
        </div>
      )}
      <div
        className="inspector-body min-h-0 min-w-0 flex-1 overflow-auto p-5 [scrollbar-gutter:stable]"
        {...(tabs.length > 1
          ? { role: "tabpanel", id: `${tabsId}-panel`, "aria-labelledby": `${tabsId}-${tab}` }
          : {})}
      >
        {!declaration ? (
          <p className="m-0 text-[11px] text-muted">This state is not in the definition.</p>
        ) : tab === "history" && run ? (
          <StateHistory api={api} spec={spec} state={state} run={run} onOpenWork={onOpenWork} />
        ) : (
          <StateDefinition
            api={api}
            machine={machine}
            spec={spec}
            state={state}
            onOpenWork={onOpenWork}
            onOpenState={onOpenState}
          />
        )}
      </div>
    </aside>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section aria-label={title} className="min-w-0">
      <h3 className="inspector-section-title">{title}</h3>
      {children}
    </section>
  );
}

/** What a hook runs: a catalog workflow (linked), or one `@ava.step` function. */
function hookKind(spec: MachineSpec, work: string, linked: boolean): "workflow" | "step" {
  return linked || (spec.work_graphs[work]?.node_ids.length ?? 0) > 1 ? "workflow" : "step";
}

function KindBadge({ kind }: { kind: "workflow" | "step" }) {
  return (
    <span
      className={`inline-flex items-center rounded px-1.5 py-0.5 font-mono text-[8px] tracking-[.12em] uppercase ${kind === "workflow" ? "bg-acid/10 text-acid" : "bg-ink/[0.06] text-ink/80"}`}
    >
      {kind === "workflow" ? "Workflow" : "Python step"}
    </span>
  );
}

/** A hook's work: a link to its catalog workflow, or the step's name. */
function WorkName({
  work,
  onOpenWork,
}: {
  work: string;
  onOpenWork: (work: string) => (() => void) | undefined;
}) {
  const open = onOpenWork(work);
  return open ? (
    <button
      type="button"
      className="cursor-pointer border-0 bg-transparent p-0 font-mono text-acid underline decoration-dotted underline-offset-2 hover:decoration-solid focus-visible:outline-2 focus-visible:outline-acid"
      title={`Open workflow ${work}`}
      onClick={open}
    >
      {work} →
    </button>
  ) : (
    <span className="font-mono text-ink">{work}</span>
  );
}

/** The first line of a function's docstring, from its source. */
function docstringLine(source: string | undefined): string | undefined {
  if (!source) return undefined;
  const def = source.search(/^(async\s+)?def\s/m);
  if (def < 0) return undefined;
  const match = /:\s*\n\s*(?:"""|''')([\s\S]*?)(?:"""|''')/.exec(source.slice(def));
  return match?.[1]
    .split("\n")
    .map((line) => line.trim())
    .find(Boolean);
}

/** The source of each hook's work, read once per state (`work:<name>` on the machine). */
function useHookSources(api: OperatorApi, selector: string, works: readonly string[]) {
  const key = `${selector}\0${works.join("\0")}`;
  const [read, setRead] = useState<{ key: string; sources: Map<string, string> }>();
  useEffect(() => {
    const controller = new AbortController();
    const names = key.split("\0").slice(1);
    void Promise.all(
      names.map((work) =>
        api
          .getWorkflowNodeSource(selector, `work:${work}`, controller.signal)
          .then((source) => [work, source] as const)
          .catch(() => [work, undefined] as const),
      ),
    ).then((pairs) => {
      if (controller.signal.aborted) return;
      const sources = new Map<string, string>();
      for (const [work, source] of pairs) if (source) sources.set(work, source);
      setRead({ key, sources });
    });
    return () => controller.abort();
  }, [api, key, selector]);
  return read?.key === key ? read.sources : undefined;
}

/** One key/value item: the key small and muted above, the value prominent below. */
function Item({
  label,
  children,
  data,
  onClick,
  title,
}: {
  label: string;
  children: ReactNode;
  data?: Record<string, string>;
  /** Makes the whole card one button. */
  onClick?: () => void;
  title?: string;
}) {
  const key = (
    <span className="block font-mono text-[9px] tracking-[.12em] text-muted uppercase">
      {label}
    </span>
  );
  if (onClick) {
    return (
      <li className="min-w-0" {...data}>
        <button
          type="button"
          title={title}
          className="group block w-full min-w-0 cursor-pointer rounded border border-line bg-transparent px-3 py-2.5 text-left transition-colors hover:border-sidebar-primary hover:bg-canvas focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-sidebar-primary"
          onClick={onClick}
        >
          {key}
          <span className="mt-1 block min-w-0 text-[12px]">{children}</span>
        </button>
      </li>
    );
  }
  return (
    <li className="min-w-0 rounded border border-line px-3 py-2.5" {...data}>
      {key}
      <div className="mt-1 min-w-0 text-[12px]">{children}</div>
    </li>
  );
}

function StateDefinition({
  api,
  machine,
  spec,
  state,
  onOpenWork,
  onOpenState,
}: {
  api: OperatorApi;
  machine: FlowInfoMsg;
  spec: MachineSpec;
  state: string;
  onOpenWork: (work: string) => (() => void) | undefined;
  onOpenState: (state: string) => void;
}) {
  const declaration = spec.states[state];
  const hooks = stateHooks(declaration);
  const works = useMemo(
    () => [...new Set(stateHooks(spec.states[state]).map((hook) => hook.work))],
    [spec, state],
  );
  const sources = useHookSources(api, machine.name, works);
  const [shown, setShown] = useState<ReadonlySet<string>>(new Set());
  return (
    <div className="grid gap-8 text-[11px]">
      <Section title="Hooks">
        {hooks.length === 0 ? (
          <p className="m-0 text-muted">No hooks: entering this state runs nothing.</p>
        ) : (
          <ul className="m-0 grid list-none gap-2 p-0">
            {hooks.map((hook) => {
              const kind = hookKind(spec, hook.work, onOpenWork(hook.work) !== undefined);
              const source = sources?.get(hook.work);
              const id = `${hook.trigger}:${hook.work}`;
              const open = shown.has(id);
              const payload =
                hook.kind === "reaction" &&
                declaration.reactions?.[hook.reaction!]?.payload_schema;
              return (
                <Item key={id} label={hook.trigger} data={{ "data-state-hook": hook.kind }}>
                  <div className="flex min-w-0 flex-wrap items-center gap-2">
                    <WorkName work={hook.work} onOpenWork={onOpenWork} />
                    <KindBadge kind={kind} />
                    {payload && <span className="text-[10px] text-muted">takes a payload</span>}
                  </div>
                  {kind === "step" && docstringLine(source) && (
                    <p className="m-0 mt-1 text-[11px] leading-relaxed text-secondary">
                      {docstringLine(source)}
                    </p>
                  )}
                  {kind === "step" && source && (
                    <>
                      <button
                        type="button"
                        aria-expanded={open}
                        className="mt-1.5 cursor-pointer border-0 bg-transparent p-0 font-mono text-[10px] text-secondary underline underline-offset-2 hover:text-ink focus-visible:outline-2 focus-visible:outline-acid"
                        onClick={() =>
                          setShown((current) => {
                            const next = new Set(current);
                            if (open) next.delete(id);
                            else next.add(id);
                            return next;
                          })
                        }
                      >
                        {open ? "▾ Hide code" : "▸ Show code"}
                      </button>
                      {open && (
                        <div className="mt-2 max-h-[360px] overflow-auto rounded bg-canvas">
                          <PythonSource source={source} />
                        </div>
                      )}
                    </>
                  )}
                </Item>
              );
            })}
          </ul>
        )}
      </Section>
      <Section title="Transitions">
        {declaration.transitions.length + declaration.timers.length === 0 ? (
          <p className="m-0 text-muted">
            {declaration.final ? "Final state: the run ends here." : "No way out declared."}
          </p>
        ) : (
          <ul className="m-0 grid list-none gap-2 p-0">
            {declaration.transitions.map((transition) => (
              <Item
                key={`on:${transition.event}`}
                label={`on ${transition.event}`}
                data={{ "data-state-transition": "event" }}
                title={`Open state ${transition.target}`}
                onClick={() => onOpenState(transition.target)}
              >
                <span className="font-mono text-ink group-hover:text-sidebar-primary">
                  → {transition.target}
                </span>
              </Item>
            ))}
            {declaration.timers.map((timer, index) => (
              <Item
                key={`after:${index}`}
                label={`after ${formatDelay(timer.delay_seconds)}`}
                data={{ "data-state-transition": "timer" }}
                title={`Open state ${timer.target}`}
                onClick={() => onOpenState(timer.target)}
              >
                <span className="font-mono text-ink group-hover:text-sidebar-primary">
                  → {timer.target}
                </span>
              </Item>
            ))}
          </ul>
        )}
      </Section>
      {declaration.defer.length > 0 && (
        <Section title="Deferred events">
          <p className="m-0 mb-2 text-secondary">
            Kept for a later state that accepts them, instead of being dropped.
          </p>
          <p className="m-0 font-mono text-[12px] text-ink">{declaration.defer.join(", ")}</p>
        </Section>
      )}
    </div>
  );
}

/** The status of an entry hook's steps, from the state entry's record. */
function stepsStatus(nodes: Record<string, MachineStateEntryNode>): string | undefined {
  const states = Object.values(nodes).map((node) => node.state);
  if (states.length === 0) return undefined;
  if (states.includes("failed")) return "failed";
  if (states.some((item) => ["running", "waiting", "queued", "admitted"].includes(item)))
    return "running";
  if (states.includes("cancelled")) return "cancelled";
  if (states.some((item) => item === "pending")) return "pending";
  return "succeeded";
}

function clock(at: number | null | undefined) {
  if (!at) return undefined;
  const date = new Date(at * 1000);
  return (
    <time dateTime={date.toISOString()} title={date.toLocaleString()}>
      {date.toLocaleTimeString()}
    </time>
  );
}

/** How a transition was taken: its event, or its timer or cancel. */
function cause(transition: MachineTransition) {
  const how =
    transition.event ??
    (transition.source === "timer"
      ? "timer"
      : transition.source === "cancel"
        ? "cancel"
        : "move");
  return transition.source === "external" ? `${how} (sent)` : how;
}

function OpenSteps({ onOpen, label }: { onOpen: () => void; label: string }) {
  return (
    <button
      type="button"
      className="cursor-pointer border-0 bg-transparent p-0 font-mono text-[10px] whitespace-nowrap text-acid underline underline-offset-2 hover:text-ink focus-visible:outline-2 focus-visible:outline-acid"
      onClick={onOpen}
      aria-label={label}
    >
      steps →
    </button>
  );
}

const HOOK_ROW =
  "flex items-baseline gap-2 py-1 font-mono text-[10px] [&>*:first-child]:shrink-0 [&>*:last-child]:shrink-0";

function StateHistory({
  api,
  spec,
  state,
  run,
  onOpenWork,
}: {
  api: OperatorApi;
  spec: MachineSpec;
  state: string;
  run: MachineStateRun;
  onOpenWork: (work: string) => (() => void) | undefined;
}) {
  const { instance, history } = run;
  const entries = useMemo(
    () =>
      machineStateEntries(instance, { items: [...history], next_cursor: null }).filter(
        (item) => item.state === state,
      ),
    [history, instance, state],
  );
  const numbers = useMemo(() => entries.map((item) => item.entry), [entries]);
  const liveEntry = run.live && !instance.finished ? instance.entry : undefined;
  const { details, retry } = useMachineStateEntryDetails(
    api,
    run.runId,
    numbers,
    liveEntry,
    run.refreshKey,
    run.facts,
    run.reactions,
  );
  const isUnanswered = (entry: number) => {
    const detail = details.get(entry);
    return detail?.error !== undefined && api.isUnanswered?.(detail.cause) === true;
  };
  const unanswered = numbers.some(isUnanswered);
  useReadOnReturn(run.streamLive, unanswered, retry);
  const declaration = spec.states[state];
  if (entries.length === 0 && run.historyFailure)
    return (
      <p role="alert" className="m-0 text-[11px] text-danger">
        {api.isUnanswered?.(run.historyFailure.cause)
          ? HISTORY_UNANSWERED
          : run.historyFailure.error}
      </p>
    );
  if (entries.length === 0)
    return (
      <p className="m-0 text-[11px] text-muted">
        This run has not entered {state}
        {history.length ? " in the transitions read so far" : ""}.
      </p>
    );
  return (
    <div className="grid gap-5">
      <p className="m-0 text-[11px] text-secondary">
        Entered {entries.length} {entries.length === 1 ? "time" : "times"} in this run, newest
        first.
      </p>
      {unanswered && (
        <p role="alert" className="m-0 text-[11px] text-danger">
          {HISTORY_UNANSWERED}
        </p>
      )}
      {entries.map((item) => {
        const detail = details.get(item.entry);
        const record = detail?.record;
        const into = history.find((transition) => transition.entry === item.entry - 1);
        const out = record?.transition ?? item.left;
        const current = item.entry === instance.entry;
        const entered = record?.entered_at;
        const left = record?.left_at;
        const waiting = current && !instance.finished ? run.wait : undefined;
        const stepStatus = record ? stepsStatus(record.nodes) : undefined;
        // A step of the entry hook parked on a wait: the hook waits, it does not run.
        const hookStatus = waiting?.inWork && stepStatus === "running" ? "waiting" : stepStatus;
        const pending = current && !instance.finished ? (instance.pending_events ?? []) : [];
        return (
          <article
            key={item.entry}
            aria-label={`Entry ${item.entry}`}
            data-state-entry={item.entry}
            className={`rounded border px-3.5 py-3 text-[11px] ${waiting ? "border-amber" : current && !instance.finished ? "border-acid" : "border-line"}`}
          >
            <header className="mb-2 flex items-baseline justify-between gap-2">
              <strong className="font-mono text-[10px] tracking-[.12em] text-ink uppercase">
                Entry {item.entry}
              </strong>
              <span className="font-mono text-[10px] text-secondary">
                {entered && left ? (
                  formatElapsedSeconds(Math.max(0, left - entered))
                ) : waiting ? (
                  <span className="text-amber uppercase">waiting</span>
                ) : current && !instance.finished ? (
                  "current"
                ) : null}
              </span>
            </header>
            <dl className="m-0 grid grid-cols-2 gap-3 font-mono text-[11px]">
              <div className="min-w-0">
                <dt className="text-[9px] tracking-[.12em] text-muted uppercase">Entered</dt>
                <dd className="m-0 mt-0.5 min-w-0 text-ink">
                  {clock(entered)}{" "}
                  <span className="text-secondary">
                    {item.entry === 1
                      ? "· run started"
                      : into
                        ? `· ${cause(into)} from ${into.from}`
                        : ""}
                  </span>
                </dd>
              </div>
              <div className="min-w-0">
                <dt className="text-[9px] tracking-[.12em] text-muted uppercase">Left</dt>
                <dd className="m-0 mt-0.5 min-w-0 text-ink">
                  {out ? (
                    <>
                      {clock(left)}{" "}
                      <span className="text-secondary">
                        · {cause(out)} → {out.to ?? "run ended"}
                      </span>
                    </>
                  ) : waiting ? (
                    <span className="text-amber">{waiting.label}</span>
                  ) : current && !instance.finished ? (
                    <span className="text-secondary">still in this state</span>
                  ) : current ? (
                    <span className="text-secondary">
                      {clock(left)} · run ended here ({instance.status})
                    </span>
                  ) : (
                    "—"
                  )}
                </dd>
              </div>
            </dl>
            <h4 className="m-0 mt-4 mb-1.5 border-t border-line pt-3 font-mono text-[9px] tracking-[.12em] text-muted uppercase">
              Hook runs
            </h4>
            <ul className="m-0 list-none p-0">
              {declaration.work && (
                <li className={HOOK_ROW} data-hook-run="entry">
                  <RunStatus
                    status={hookStatus ?? "pending"}
                    waitKind={hookStatus === "waiting" ? waiting?.kind : undefined}
                    glyphOnly
                  />
                  <span className="min-w-0 flex-1">
                    <span className="text-secondary">on entry </span>
                    <WorkName work={declaration.work} onOpenWork={onOpenWork} />
                    {hookStatus && <span className="text-secondary"> · {hookStatus}</span>}
                  </span>
                  <OpenSteps
                    label={`Open entry ${item.entry}'s entry hook steps`}
                    onOpen={() => run.onOpenHookRun(item.entry)}
                  />
                </li>
              )}
              {[...(detail?.reactions ?? [])].reverse().map((reactionRun) => {
                const reaction =
                  reactionRun.reaction !== null
                    ? declaration.reactions?.[reactionRun.reaction]
                    : undefined;
                return (
                  <li
                    key={`reaction:${reactionRun.number}`}
                    className={HOOK_ROW}
                    data-hook-run="reaction"
                  >
                    <RunStatus status={reactionRun.outcome ?? "running"} glyphOnly />
                    <span className="min-w-0 flex-1">
                      <span className="text-secondary">
                        {reaction ? reactionTrigger(reaction) : "reaction"} #
                        {reactionRun.number}{" "}
                      </span>
                      {reaction && <WorkName work={reaction.work} onOpenWork={onOpenWork} />}
                      <span className="text-secondary">
                        {" "}
                        · {reactionRun.outcome ?? "running"}
                        {reactionRun.returned_event &&
                          ` · returned ${reactionRun.returned_event}`}
                        {reactionRun.skipped_ticks > 0 &&
                          ` · ${reactionRun.skipped_ticks} skipped ticks`}
                      </span>{" "}
                      <span className="text-muted">{clock(reactionRun.started_at)}</span>
                    </span>
                    <OpenSteps
                      label={`Open entry ${item.entry}'s reaction run ${reactionRun.number} steps`}
                      onOpen={() => run.onOpenHookRun(item.entry, reactionRun.number)}
                    />
                  </li>
                );
              })}
              {detail?.reactionsCursor && (
                <li className="py-0.5 font-mono text-[10px] text-muted">
                  Older reaction runs are in the run timeline.
                </li>
              )}
              {declaration.exit_work && (
                <li className={HOOK_ROW} data-hook-run="exit">
                  <RunStatus status={record?.exit?.outcome ?? "pending"} glyphOnly />
                  <span className="min-w-0 flex-1">
                    <span className="text-secondary">on exit </span>
                    <WorkName work={declaration.exit_work} onOpenWork={onOpenWork} />
                    <span className="text-secondary">
                      {" "}
                      ·{" "}
                      {record?.exit
                        ? (record.exit.outcome ?? "running")
                        : out
                          ? "did not run"
                          : "runs when the state is left"}
                    </span>
                  </span>
                  {record?.exit && (
                    <OpenSteps
                      label={`Open entry ${item.entry}'s exit hook steps`}
                      onOpen={() => run.onOpenHookRun(item.entry, "exit")}
                    />
                  )}
                </li>
              )}
              {!declaration.work &&
                !declaration.exit_work &&
                !declaration.reactions?.length && (
                  <li className="py-0.5 font-mono text-[10px] text-muted">No hooks.</li>
                )}
            </ul>
            {(detail?.events?.length ?? 0) + pending.length > 0 && (
              <>
                <h4 className="m-0 mt-4 mb-1.5 border-t border-line pt-3 font-mono text-[9px] tracking-[.12em] text-muted uppercase">
                  Events received
                </h4>
                <ul className="m-0 list-none p-0">
                  {detail?.events?.map((event) => (
                    <li key={event.tseq} className={HOOK_ROW} data-state-event={event.status}>
                      <span aria-hidden="true" className="text-muted">
                        ↘
                      </span>
                      <span className="min-w-0 flex-1">
                        <span className="text-ink">{event.event ?? "event"}</span>
                        <span className="text-secondary">
                          {" "}
                          · {event.status}
                          {event.event && declaration.defer.includes(event.event)
                            ? " · deferred"
                            : ""}
                          {event.source === "external" ? " · sent" : ""}
                        </span>
                      </span>
                      <span className="text-muted">{clock(event.at)}</span>
                    </li>
                  ))}
                  {pending.map((event) => (
                    <li key={event.receipt_id} className={HOOK_ROW} data-state-event="deferred">
                      <span aria-hidden="true" className="text-amber">
                        ⏸
                      </span>
                      <span className="min-w-0 flex-1">
                        <span className="text-ink">{event.event}</span>
                        <span className="text-secondary"> · deferred, waiting for a state</span>
                      </span>
                      <span />
                    </li>
                  ))}
                </ul>
              </>
            )}
            {detail?.error && !isUnanswered(item.entry) && (
              <p role="alert" className="m-0 mt-2 text-[10px] text-danger">
                {detail.error}
              </p>
            )}
          </article>
        );
      })}
    </div>
  );
}

/** The current state's wait, in the runs list's WAITING language: amber, never running. */
function StateWaitNote({ wait }: { wait: StateWait }) {
  return (
    <p
      data-state-wait={wait.kind}
      className="m-0 mt-2 flex items-start gap-2 rounded border border-amber/60 bg-amber/10 px-2.5 py-2 font-mono text-[11px] text-ink"
    >
      <WaitStatus kind={wait.kind} />
      <span className="min-w-0">
        <span className="block text-amber">{wait.label}</span>
        {wait.detail && (
          <span className="mt-0.5 block text-secondary [overflow-wrap:anywhere]">
            {wait.detail}
          </span>
        )}
      </span>
    </p>
  );
}
