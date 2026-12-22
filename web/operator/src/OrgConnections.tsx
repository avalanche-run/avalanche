import { capText } from "./capText";
// Named connections in a project of an organization: the host-neutral screen a
// multi-project host mounts. The single-project local operator shows its
// connections in the integrations panel instead.
import { useRef, useState } from "react";

import { FIELD, PRIMARY_BUTTON } from "./Integrations";

export type ConnectionKind = "shared" | "per_user";
export type ConnectionInstanceState =
  "waiting" | "connected" | "reconnect_needed" | "disconnected" | "disconnecting";

export interface OrgConnection {
  id: string;
  slug: string;
  integration: string;
  kind: ConnectionKind;
  owner: string;
}
/** A member's browser login to one connection. */
export interface ConnectionLoginApi {
  startLogin: (connection: string) => Promise<{ login_id: string; authorization_url: string }>;
  getLogin: (
    login: string,
    signal: AbortSignal,
  ) => Promise<{ status: "waiting" | "connected" | "failed"; error: string | null }>;
}

const STATE_LABELS: Record<ConnectionInstanceState | "missing", string> = {
  waiting: "Waiting for login",
  connected: "Connected",
  reconnect_needed: "Reconnect needed",
  disconnected: "Disconnected",
  disconnecting: "Disconnecting",
  missing: "Not connected",
};

function message(error: unknown) {
  return error instanceof Error ? error.message : "The request failed";
}

function pause(ms: number, signal: AbortSignal) {
  return new Promise<void>((resolve, reject) => {
    const timer = setTimeout(resolve, ms);
    signal.addEventListener("abort", () => {
      clearTimeout(timer);
      reject(signal.reason);
    });
  });
}

/** A browser login for one connection: the tab opens on the click, then the host is polled. */
function useConnectionLogin(api: ConnectionLoginApi) {
  const [pending, setPending] = useState<{ id: string }>();
  const [error, setError] = useState<{ id: string; text: string }>();
  const stop = useRef<AbortController>(undefined);
  const authorize = async (id: string) => {
    const tab = window.open("about:blank", "_blank");
    const controller = new AbortController();
    stop.current?.abort();
    stop.current = controller;
    setPending({ id });
    setError(undefined);
    try {
      const login = await api.startLogin(id);
      if (tab) {
        tab.opener = null;
        tab.location.replace(login.authorization_url);
      }
      for (;;) {
        await pause(1500, controller.signal);
        const status = await api.getLogin(login.login_id, controller.signal);
        if (status.status === "failed") throw new Error(status.error ?? "The login failed.");
        if (status.status === "connected") break;
      }
    } catch (failure) {
      tab?.close();
      if (!controller.signal.aborted) setError({ id, text: message(failure) });
    } finally {
      if (stop.current === controller) setPending(undefined);
    }
  };
  return { pending, error, authorize };
}

function StateBadge({ state }: { state: ConnectionInstanceState | "missing" }) {
  const good = state === "connected";
  return (
    <span
      data-state={state}
      className={`inline-flex items-center gap-1.5 font-mono text-[9px] uppercase ${good ? "text-mint" : "text-amber"}`}
    >
      {capText(
        <>
          <span
            aria-hidden="true"
            className={`size-[6px] rounded-full ${good ? "bg-mint" : "bg-amber"}`}
          />
          {STATE_LABELS[state]}
        </>,
      )}
    </span>
  );
}

function kindLabel(kind: ConnectionKind) {
  return kind === "per_user" ? "Per user" : "Shared";
}

/** One catalog declaration of one flow, as the host resolved it for the viewer. */
export interface ProjectConnectionRow {
  flow: string;
  integration: string;
  /** The slug the code names with `connection=`, if any. */
  declared: string | null;
  resolved: {
    connection_id: string;
    slug: string;
    kind: ConnectionKind;
    level: "flow" | "project" | "organization";
    /** The shared account's state, or the viewer's own per-user account's. */
    state: ConnectionInstanceState | null;
  } | null;
  /** The exact refusal a deploy or a run start by this viewer would give. */
  refusal: { code: string; message: string } | null;
}

/**
 * A project's slim view: for each built-in integration its flows declare, the
 * connection that resolves and how, or the refusal. Per-user rows carry the
 * viewer's own account and its Connect action; admins may assign an
 * organization connection to the project where nothing resolves.
 */
export function ProjectConnectionsPanel({
  rows,
  api,
  connections = [],
  onAssign,
  integrationLabel = (name) => name,
}: {
  rows: readonly ProjectConnectionRow[];
  api: ConnectionLoginApi;
  connections?: readonly OrgConnection[];
  onAssign?: (connection: string) => Promise<void>;
  integrationLabel?: (name: string) => string;
}) {
  const login = useConnectionLogin(api);
  const [error, setError] = useState<string>();
  if (rows.length === 0) return null;
  return (
    <section aria-label="Built-in connections" className="grid gap-2 text-xs text-ink">
      <ul className="m-0 grid list-none gap-2 p-0">
        {rows.map((row) => {
          const resolved = row.resolved;
          const key = `${row.flow}:${row.integration}:${row.declared ?? ""}`;
          const choices = connections.filter((item) => item.integration === row.integration);
          return (
            <li
              key={key}
              data-integration={row.integration}
              data-flow={row.flow}
              data-resolution={row.refusal ? "refused" : "resolved"}
              className="project-connection grid gap-1.5 rounded border border-line bg-panel p-3"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <strong className="text-[13px]">
                  {integrationLabel(row.integration)}
                  {row.declared && (
                    <span className="font-mono font-normal">
                      {" "}
                      · connection=&apos;{row.declared}&apos;
                    </span>
                  )}
                  <span className="font-normal text-muted"> in flow {row.flow}</span>
                </strong>
                {resolved && <StateBadge state={resolved.state ?? "missing"} />}
              </div>
              {resolved && (
                <p className="m-0 text-secondary">
                  Uses <span className="font-mono text-ink">{resolved.slug}</span> ·{" "}
                  {kindLabel(resolved.kind)} · assigned to the {resolved.level}
                </p>
              )}
              {row.refusal && (
                <p role="note" data-refusal={row.refusal.code} className="m-0 text-amber">
                  {row.refusal.message}
                </p>
              )}
              {resolved?.kind === "per_user" && resolved.state !== "connected" && (
                <div>
                  <button
                    type="button"
                    className={PRIMARY_BUTTON}
                    disabled={login.pending?.id === resolved.connection_id}
                    aria-label={`Connect your account ${resolved.slug}`}
                    onClick={() => void login.authorize(resolved.connection_id)}
                  >
                    {login.pending?.id === resolved.connection_id
                      ? "Waiting for the login…"
                      : "Connect your account"}
                  </button>
                </div>
              )}
              {login.error && login.error.id === resolved?.connection_id && (
                <p role="alert" className="m-0 text-error-ink">
                  {login.error.text}
                </p>
              )}
              {onAssign &&
                row.refusal?.code === "connection_not_resolved" &&
                choices.length > 0 && (
                  <select
                    aria-label={`Assign a ${row.integration} connection to this project`}
                    className={`${FIELD} justify-self-start`}
                    value=""
                    onChange={(event) => {
                      const chosen = event.target.value;
                      if (!chosen) return;
                      setError(undefined);
                      onAssign(chosen).catch((failure: unknown) => setError(message(failure)));
                    }}
                  >
                    <option value="">Assign a connection to this project…</option>
                    {choices.map((item) => (
                      <option key={item.id} value={item.id}>
                        {item.slug} · {kindLabel(item.kind)}
                      </option>
                    ))}
                  </select>
                )}
            </li>
          );
        })}
      </ul>
      {error && (
        <p role="alert" className="m-0 text-error-ink">
          {error}
        </p>
      )}
    </section>
  );
}
