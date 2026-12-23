/**
 * The cloud console's run list (apps/console: OrganizationRunsSection, RunFilters,
 * RunStatusBadge, RunTime), ported to the local shell's plain CSS. Keep the two alike.
 */
import {
  compareNewestRun,
  type FlowInfoMsg,
  type OperatorUiHostPageProps,
  type RunSummaryMsg,
} from "@avalanche-run/operator-ui";
import { Activity, ArrowDown, ArrowUp, ListFilter, RefreshCw } from "lucide-react";
import { useEffect, useRef, useState, useSyncExternalStore } from "react";

import { CopyButton, Panel } from "./RunsTable";

type OnSelect = OperatorUiHostPageProps["onSelect"];

// --- id-format.ts -----------------------------------------------------------
const PREFIXED = /^(run|dpl|proj|flow|sch|sched|schedule|org|rt)[_-](.+)$/;

/** Inline ID display: <prefix>_<first4>…<last4>. The full ID stays in the title and in copy. */
export function abbrevId(id: string) {
  const match = PREFIXED.exec(id);
  if (!match || match[2].length <= 9) return id;
  return `${match[1]}_${match[2].slice(0, 4)}…${match[2].slice(-4)}`;
}

// --- run-status.ts ----------------------------------------------------------
export type Tone = "active" | "waiting" | "success" | "danger" | "neutral";
const TONES: Record<string, Tone> = {
  queued: "waiting",
  running: "active",
  waiting: "waiting",
  succeeded: "success",
  failed: "danger",
  cancelled: "neutral",
};
export const runStatusTone = (status?: string): Tone =>
  (status && Object.hasOwn(TONES, status) ? TONES[status] : undefined) ?? "neutral";

/** Outlined mono status tag with a square marker, as in the console. */
export function RunStatusBadge({ status }: { status?: string }) {
  return (
    <span
      className="run-status"
      data-status={status ?? "unknown"}
      data-tone={runStatusTone(status)}
    >
      <span aria-hidden="true" />
      {status ?? "unknown"}
    </span>
  );
}

// --- run-format.ts ----------------------------------------------------------
/** Below this a stored time is a monotonic reading from before 0.20: no clock time. */
const CLOCK_TIME_FLOOR = 1_000_000_000;
const clock = (seconds?: number) =>
  seconds && seconds >= CLOCK_TIME_FLOOR ? seconds * 1000 : undefined;

/** A run's times in milliseconds; a time not recorded is undefined. */
export function runTimes(run: RunSummaryMsg) {
  const created = clock(run.triggeredAt);
  const started = clock(run.startedAt);
  const ended = clock(run.endedAt);
  const duration =
    run.startedAt && run.endedAt && run.endedAt >= run.startedAt
      ? (run.endedAt - run.startedAt) * 1000
      : undefined;
  return { created, started, ended, duration };
}

const WHEN_SECONDS = new Intl.DateTimeFormat("en", {
  month: "short",
  day: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
});

export function formatDuration(ms?: number) {
  if (ms === undefined || ms < 0) return undefined;
  const s = Math.round(ms / 1000);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}

// --- run-time.tsx -----------------------------------------------------------
const RECENT_MS = 4 * 3_600_000;

function formatElapsed(ms: number) {
  const total = Math.max(0, Math.floor(ms / 1000));
  const units: [number, string][] = [
    [Math.floor(total / 86_400), "d"],
    [Math.floor((total % 86_400) / 3600), "h"],
    [Math.floor((total % 3600) / 60), "m"],
    [total % 60, "s"],
  ];
  const first = units.findIndex(([value]) => value > 0);
  return first < 0
    ? "0s"
    : units
        .slice(first)
        .map(([value, unit]) => `${value}${unit}`)
        .join(" ");
}

/** "12m 5s ago" when under 4 h older than asOf, else the date with seconds; the hover shows the other. */
export function RunTime({ ms, asOf }: { ms: number; asOf: number }) {
  const age = Math.max(0, asOf - ms);
  const elapsed = `${formatElapsed(age)} ago`;
  const recent = age < RECENT_MS;
  const date = WHEN_SECONDS.format(ms);
  return (
    <time dateTime={new Date(ms).toISOString()} title={recent ? date : elapsed}>
      {recent ? elapsed : date}
    </time>
  );
}

// --- run-page-size.ts -------------------------------------------------------
const RUN_PAGE_SIZES = [25, 50, 100, 250, 500] as const;
const PAGE_KEY = "avalanche.local.runPageSize";
const pageListeners = new Set<() => void>();
const storedSize = () => {
  const value = Number(globalThis.localStorage?.getItem(PAGE_KEY));
  return (RUN_PAGE_SIZES as readonly number[]).includes(value) ? value : 100;
};
let pageSize = storedSize();
function setRunPageSize(next: number) {
  pageSize = next;
  globalThis.localStorage?.setItem(PAGE_KEY, String(next));
  pageListeners.forEach((listener) => listener());
}
function useRunPageSize() {
  return useSyncExternalStore(
    (listener) => {
      pageListeners.add(listener);
      return () => pageListeners.delete(listener);
    },
    () => pageSize,
  );
}

// --- run-filters.ts ---------------------------------------------------------
export type RunColumnFilter = { column: string; value: string };
type RunFilterColumn = {
  id: string;
  label: string;
  values: { value: string; label: string; count: number }[];
};

const HOUR = 3_600_000;
const AGE_BUCKETS: [string, string, number][] = [
  ["1h", "Last hour", HOUR],
  ["24h", "Last 24 hours", 24 * HOUR],
  ["7d", "Last 7 days", 168 * HOUR],
];
const DURATION_BUCKETS: [string, string, number][] = [
  ["lt1m", "Under 1 min", 60_000],
  ["lt10m", "1 to 10 min", 600_000],
  ["lt1h", "10 min to 1 h", HOUR],
];

function ageValues(ms: number | undefined, asOf: number) {
  if (ms === undefined) return ["none"];
  const hits = AGE_BUCKETS.filter(([, , max]) => asOf - ms < max).map(([id]) => id);
  return hits.length ? hits : ["older"];
}

function durationValue(ms: number | undefined) {
  if (ms === undefined) return "none";
  return DURATION_BUCKETS.find(([, , max]) => ms < max)?.[0] ?? "gte1h";
}

type RowContext = {
  asOf: number;
  flowOf: (run: RunSummaryMsg) => string;
  projectOf: (run: RunSummaryMsg) => string;
};

function runFilterValues(run: RunSummaryMsg, column: string, context: RowContext): string[] {
  const times = runTimes(run);
  switch (column) {
    case "project":
      return [context.projectOf(run)];
    case "flow":
      return [context.flowOf(run)];
    case "status":
      return [run.status];
    case "created":
      return ageValues(times.created, context.asOf);
    case "started":
      return ageValues(times.started, context.asOf);
    case "ended":
      return ageValues(times.ended, context.asOf);
    case "duration":
      return [durationValue(times.duration)];
    default:
      return [];
  }
}

function matchesColumnFilters(
  run: RunSummaryMsg,
  filters: RunColumnFilter[],
  context: RowContext,
) {
  const byColumn = new Map<string, RunColumnFilter[]>();
  for (const filter of filters)
    byColumn.set(filter.column, [...(byColumn.get(filter.column) ?? []), filter]);
  for (const group of byColumn.values())
    if (
      !group.some((filter) =>
        runFilterValues(run, filter.column, context).includes(filter.value),
      )
    )
      return false;
  return true;
}

const capitalized = (value: string) => value.charAt(0).toUpperCase() + value.slice(1);

function runFilterColumns(
  runs: readonly RunSummaryMsg[],
  context: RowContext,
  showProject: boolean,
): RunFilterColumn[] {
  const timeLabels: Record<string, string> = {
    ...Object.fromEntries(AGE_BUCKETS.map(([id, label]) => [id, label])),
    older: "Older than 7 days",
  };
  const durationLabels: Record<string, string> = {
    ...Object.fromEntries(DURATION_BUCKETS.map(([id, label]) => [id, label])),
    gte1h: "Over 1 h",
    none: "Not finished",
  };
  const column = (
    id: string,
    label: string,
    labelOf: (value: string) => string,
    order?: string[],
  ): RunFilterColumn => {
    const counts = new Map<string, number>();
    for (const run of runs)
      for (const value of runFilterValues(run, id, context))
        counts.set(value, (counts.get(value) ?? 0) + 1);
    const values = [...counts].map(([value, count]) => ({
      value,
      label: labelOf(value),
      count,
    }));
    values.sort((a, b) =>
      order ? order.indexOf(a.value) - order.indexOf(b.value) : a.label.localeCompare(b.label),
    );
    return { id, label, values };
  };
  const timeOrder = [...AGE_BUCKETS.map(([id]) => id), "older", "none"];
  const time = (id: string, label: string, none: string) =>
    column(
      id,
      label,
      (value) => (value === "none" ? none : (timeLabels[value] ?? value)),
      timeOrder,
    );
  return [
    ...(showProject ? [column("project", "Project", (value) => value)] : []),
    column("flow", "Flow", (value) => value),
    column("status", "Status", capitalized),
    time("created", "Created", "Not recorded"),
    time("started", "Started", "Not recorded"),
    time("ended", "Ended", "Not finished"),
    column("duration", "Duration", (value) => durationLabels[value] ?? value, [
      ...DURATION_BUCKETS.map(([id]) => id),
      "gte1h",
      "none",
    ]),
  ];
}

/** Failed always, then the flow with the most runs, as the console suggests them. */
function runFilterSuggestions(columns: RunFilterColumn[], filters: RunColumnFilter[]) {
  const active = (column: string, value: string) =>
    filters.some((f) => f.column === column && f.value === value);
  const flows = columns.find((c) => c.id === "flow")?.values ?? [];
  const busiest =
    flows.length > 1 ? flows.reduce((top, v) => (v.count > top.count ? v : top)) : undefined;
  return [
    { column: "status", value: "failed" },
    ...(busiest ? [{ column: "flow", value: busiest.value }] : []),
  ].filter((f) => !active(f.column, f.value));
}

// --- run-filters.tsx --------------------------------------------------------
const filterKey = (f: RunColumnFilter) => f.column + "=" + f.value;

function RunFilters({
  columns,
  filters,
  suggestions,
  onChange,
}: {
  columns: RunFilterColumn[];
  filters: RunColumnFilter[];
  suggestions: RunColumnFilter[];
  onChange: (filters: RunColumnFilter[]) => void;
}) {
  const [open, setOpen] = useState(false);
  const [column, setColumn] = useState<string>();
  const [spent, setSpent] = useState<ReadonlySet<string>>(new Set());
  const menu = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const onDown = (event: MouseEvent) => {
      if (!menu.current?.contains(event.target as Node)) setOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);
  const active = (c: string, v: string) => filters.some((f) => f.column === c && f.value === v);
  const add = (f: RunColumnFilter) => {
    if (!active(f.column, f.value)) onChange([...filters, f]);
  };
  const labelOf = (f: RunColumnFilter) => {
    const c = columns.find((item) => item.id === f.column);
    return {
      column: c?.label ?? f.column,
      value:
        c?.values.find((v) => v.value === f.value)?.label ??
        (f.column === "status" ? capitalized(f.value) : f.value),
    };
  };
  const shown = columns.find((c) => c.id === column);
  return (
    <div className="run-filters" data-testid="run-filters">
      <div className="run-filter-menu" ref={menu}>
        <button
          type="button"
          className="run-add-filter"
          aria-expanded={open}
          onClick={() => {
            setOpen(!open);
            setColumn(undefined);
          }}
        >
          <ListFilter aria-hidden="true" />
          Add filter
        </button>
        {open && (
          <div className="run-filter-list" role="menu">
            {shown ? (
              <>
                <button
                  type="button"
                  role="menuitem"
                  className="run-filter-back"
                  onClick={() => setColumn(undefined)}
                >
                  ‹ {shown.label}
                </button>
                {shown.values.map((v) => (
                  <button
                    key={v.value}
                    type="button"
                    role="menuitem"
                    disabled={active(shown.id, v.value)}
                    onClick={() => {
                      add({ column: shown.id, value: v.value });
                      setOpen(false);
                    }}
                  >
                    <span>{v.label}</span>
                    <small>{v.count}</small>
                  </button>
                ))}
              </>
            ) : (
              columns
                .filter((c) => c.values.length)
                .map((c) => (
                  <button
                    key={c.id}
                    type="button"
                    role="menuitem"
                    onClick={() => setColumn(c.id)}
                  >
                    <span>{c.label}</span>
                    <small>›</small>
                  </button>
                ))
            )}
          </div>
        )}
      </div>
      {filters.map((f) => {
        const { column: c, value: v } = labelOf(f);
        return (
          <button
            key={filterKey(f)}
            type="button"
            className="run-filter-pill"
            aria-label={"Remove filter " + c + " " + v}
            title="Remove filter"
            onClick={() => onChange(filters.filter((item) => item !== f))}
          >
            <span>{c}</span>
            {v}
          </button>
        );
      })}
      {suggestions
        .filter((f) => !spent.has(filterKey(f)))
        .map((f) => {
          const { column: c, value: v } = labelOf(f);
          return (
            <button
              key={"suggest:" + filterKey(f)}
              type="button"
              className="run-filter-suggestion"
              aria-label={"Add filter " + c + " " + v}
              title="Add filter"
              onClick={() => {
                setSpent((current) => new Set(current).add(filterKey(f)));
                add(f);
              }}
            >
              <span>{c}</span>
              {v}
            </button>
          );
        })}
    </div>
  );
}

// --- OrganizationRunsSection ------------------------------------------------
type SortKey =
  "run" | "project" | "flow" | "status" | "created" | "started" | "ended" | "duration";
type Sort = { key: SortKey; desc: boolean };
const DEFAULT_SORT: Sort = { key: "run", desc: true };

function SortHead({
  id,
  label,
  sort,
  onSort,
}: {
  id: SortKey;
  label: string;
  sort: Sort;
  onSort: (key: SortKey) => void;
}) {
  const active = sort.key === id;
  const Icon = sort.desc ? ArrowDown : ArrowUp;
  return (
    <th scope="col" aria-sort={active ? (sort.desc ? "descending" : "ascending") : undefined}>
      <button
        type="button"
        className="run-sort"
        data-active={active || undefined}
        onClick={() => onSort(id)}
      >
        {label}
        {active && <Icon aria-hidden="true" />}
      </button>
    </th>
  );
}

/** "Updated just now", from the time the runs last changed; the list is live. */
function UpdatedAgo({ at }: { at: number }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 5_000);
    return () => clearInterval(timer);
  }, []);
  const seconds = Math.max(0, Math.floor((Math.max(now, at) - at) / 1000));
  const age =
    seconds < 10
      ? "just now"
      : seconds < 60
        ? seconds + " s ago"
        : seconds < 3600
          ? Math.floor(seconds / 60) + " min ago"
          : Math.floor(seconds / 3600) + " h ago";
  return (
    <span className="run-updated">
      <time dateTime={new Date(at).toISOString()} title={WHEN_SECONDS.format(at)}>
        Updated {age}
      </time>
      <button
        type="button"
        className="run-refresh"
        aria-label="Refresh now"
        onClick={() => window.location.reload()}
      >
        <RefreshCw aria-hidden="true" />
      </button>
    </span>
  );
}

export interface RunListProps {
  flows: readonly FlowInfoMsg[];
  /** Newest first. */
  runs: readonly RunSummaryMsg[];
  onSelect: OnSelect;
  /** A status from the address, shown as a removable pill. */
  status?: string;
  onStatus: (status: string | undefined) => void;
  showProject?: boolean;
}

/** The runs, filtered and sorted as in the console's run list. */
export function RunList({
  flows,
  runs,
  onSelect,
  status,
  onStatus,
  showProject = false,
}: RunListProps) {
  const byId = new Map(flows.map((flow) => [flow.workflowId, flow]));
  const [updatedAt, setUpdatedAt] = useState(() => Date.now());
  useEffect(() => setUpdatedAt(Date.now()), [runs]);
  const asOf = updatedAt;
  const context: RowContext = {
    asOf,
    flowOf: (run) => byId.get(run.workflowId)?.flowName ?? run.flowName,
    projectOf: (run) => byId.get(run.workflowId)?.project ?? "",
  };
  const [filters, setFilters] = useState<RunColumnFilter[]>([]);
  const [chosen, setSort] = useState<Sort>();
  const sort = chosen ?? DEFAULT_SORT;
  const onSort = (key: SortKey) =>
    setSort((current) => {
      const shown = current ?? DEFAULT_SORT;
      if (shown.key !== key) return { key, desc: false };
      if (!current) return { key, desc: !shown.desc };
      return !current.desc && DEFAULT_SORT.key !== key ? { key, desc: true } : undefined;
    });
  const size = useRunPageSize();
  const [shownCount, setShownCount] = useState(size);
  useEffect(() => setShownCount(size), [size]);
  const columns = runFilterColumns(runs, context, showProject);
  const matched = runs.filter(
    (run) =>
      (status === undefined || run.status === status) &&
      matchesColumnFilters(run, filters, context),
  );
  const value = (run: RunSummaryMsg): string | number | undefined => {
    switch (sort.key) {
      case "run":
        return undefined;
      case "project":
        return context.projectOf(run);
      case "flow":
        return context.flowOf(run);
      case "status":
        return run.status;
      default:
        return runTimes(run)[sort.key];
    }
  };
  const newest = [...matched].sort(compareNewestRun);
  const sorted =
    sort.key === "run"
      ? sort.desc
        ? newest
        : newest.reverse()
      : [...matched].sort((a, b) => {
          const x = value(a);
          const y = value(b);
          if (x === undefined || y === undefined) return x === y ? 0 : x === undefined ? 1 : -1;
          const order =
            typeof x === "number" && typeof y === "number"
              ? x - y
              : String(x).localeCompare(String(y), undefined, {
                  sensitivity: "base",
                  numeric: true,
                });
          return sort.desc ? -order : order;
        });
  const title = showProject ? "Runs across projects" : "Runs";
  const shown = sorted.slice(0, shownCount);
  const suggestions = runFilterSuggestions(columns, filters).filter(
    (f) => !(f.column === "status" && status !== undefined),
  );
  return (
    <div className="run-list">
      <div className="run-list-tools">
        <RunFilters
          columns={columns}
          filters={filters}
          suggestions={suggestions}
          onChange={setFilters}
        />
        {status !== undefined && (
          <button
            type="button"
            className="run-filter-pill"
            aria-label={"Remove filter Status " + status}
            title="Remove filter"
            onClick={() => onStatus(undefined)}
          >
            <span>Status</span>
            {capitalized(status)}
          </button>
        )}
      </div>
      <Panel label={title} icon={Activity} action={<UpdatedAgo at={updatedAt} />}>
        {sorted.length === 0 ? (
          <p>
            {runs.length > 0
              ? "No matching runs. Clear the filter to see all loaded rows."
              : "No runs yet. Runs appear here after a flow is started from its page, the CLI, a schedule or a webhook."}
          </p>
        ) : (
          <table aria-label="Runs">
            <thead>
              <tr>
                <SortHead id="run" label="Run" sort={sort} onSort={onSort} />
                {showProject && (
                  <SortHead id="project" label="Project" sort={sort} onSort={onSort} />
                )}
                <SortHead id="flow" label="Flow" sort={sort} onSort={onSort} />
                <SortHead id="status" label="Status" sort={sort} onSort={onSort} />
                <SortHead id="created" label="Created" sort={sort} onSort={onSort} />
                <SortHead id="started" label="Started" sort={sort} onSort={onSort} />
                <SortHead id="ended" label="Ended" sort={sort} onSort={onSort} />
                <SortHead id="duration" label="Duration" sort={sort} onSort={onSort} />
              </tr>
            </thead>
            <tbody>
              {shown.map((run) => {
                const times = runTimes(run);
                const open = () =>
                  onSelect({ kind: "run", workflowId: run.workflowId, runId: run.runId });
                return (
                  <tr
                    key={run.runId}
                    data-run={run.runId}
                    className="project-row"
                    onClick={open}
                  >
                    <td>
                      <span className="project-run-cell">
                        {run.label && <span className="run-name">{run.label}</span>}
                        <button
                          type="button"
                          className="run-id"
                          title={run.runId}
                          aria-label={"Open run " + run.runId}
                          onClick={(event) => {
                            event.stopPropagation();
                            open();
                          }}
                        >
                          {abbrevId(run.runId)}
                        </button>
                        <CopyButton value={run.runId} />
                      </span>
                    </td>
                    {showProject && <td className="run-project">{context.projectOf(run)}</td>}
                    <td>
                      <code>{context.flowOf(run)}</code>
                    </td>
                    <td>
                      <RunStatusBadge status={run.status} />
                    </td>
                    {(["created", "started", "ended"] as const).map((key) => {
                      const at = times[key];
                      return (
                        <td key={key} className="run-time">
                          {at !== undefined ? <RunTime ms={at} asOf={asOf} /> : "—"}
                        </td>
                      );
                    })}
                    <td className="run-time">{formatDuration(times.duration) ?? "—"}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
        <footer className="run-coverage">
          <span>
            {sorted.length < runs.length && sorted.length + " of "}
            {runs.length} {runs.length === 1 ? "run" : "runs"}
            {sorted.length > shown.length && "; more available"}
          </span>
          <span>
            <label>
              Per page
              <select
                value={size}
                onChange={(event) => setRunPageSize(Number(event.target.value))}
              >
                {RUN_PAGE_SIZES.map((option) => (
                  <option key={option} value={option}>
                    {option}
                  </option>
                ))}
              </select>
            </label>
            {sorted.length > shown.length && (
              <button
                type="button"
                className="run-more"
                onClick={() => setShownCount(shownCount + size)}
              >
                Load more runs
              </button>
            )}
          </span>
        </footer>
      </Panel>
    </div>
  );
}
