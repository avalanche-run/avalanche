import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";

import type { OperatorApi } from "./api";
import {
  parseStepIntegrations,
  type IntegrationCredential,
  type IntegrationDeclaration,
  type IntegrationList,
  type IntegrationLoginClient,
  type IntegrationStatus,
} from "./integrationAccounts";
import type { FlowInfoMsg } from "./model";

/**
 * The host calls the integration views use. A host page that shows only the
 * integrations screen implements these and nothing else of `OperatorApi`.
 */
export type IntegrationsApi = Pick<
  OperatorApi,
  | "listIntegrations"
  | "readIntegrations"
  | "connectIntegration"
  | "startIntegrationLogin"
  | "getIntegrationLogin"
  | "disconnectIntegration"
  | "getIntegrationIconUrl"
>;

/** What the integration views read: the host's list, its icons and its account calls. */
export interface IntegrationsView {
  /** False when the host lists no integrations; every view then stays hidden. */
  supported: boolean;
  /** False until the first list arrives. */
  loaded: boolean;
  statuses: readonly IntegrationStatus[];
  /** Why the last list failed; the previous list stays shown. */
  error?: string;
  /** The list also holds what the provider offers and no workflow declares. */
  offered?: boolean;
  /** Why the provider's offers are missing from the list. */
  offeredError?: string;
  /** The local projects to choose from for a built-in; absent when there is no choice. */
  projects?: readonly string[];
  /** The project whose built-in connections are listed, connected and disconnected. */
  project?: string;
  chooseProject?: (project: string) => void;
  status(name: string): IntegrationStatus | undefined;
  /** The declared icon as an image URL, once the host has served it. */
  iconUrl(name: string): string | undefined;
  /** Absent when the host cannot store accounts. */
  connect?: (name: string, credential: IntegrationCredential) => Promise<void>;
  /**
   * Log in through the browser. `onPage` receives the consent page to open; the
   * promise settles when the login ends. Absent when the host has no browser login.
   */
  login?: (
    name: string,
    client: IntegrationLoginClient,
    onPage: (url: string) => void,
    signal: AbortSignal,
  ) => Promise<void>;
  disconnect?: (name: string, slug?: string) => Promise<void>;
  /** Shows the integrations screen, on one integration when named. */
  openIntegrations?: (name?: string) => void;
}

const UNSUPPORTED: IntegrationsView = {
  supported: false,
  loaded: false,
  statuses: [],
  status: () => undefined,
  iconUrl: () => undefined,
};

const IntegrationsContext = createContext<IntegrationsView>(UNSUPPORTED);

export function useIntegrationsView(): IntegrationsView {
  return useContext(IntegrationsContext);
}

// A host may replace its `api` object while it still serves the same
// integrations (the Delta console builds a new one whenever a run changes). The
// last list and icons stay shown until the new object's own arrive, so badges
// and rows do not blink; `api` records which object the list came from.
interface Listed {
  api: IntegrationsApi;
  statuses?: IntegrationStatus[];
  error?: string;
  offered?: boolean;
  offeredError?: string;
  /** The local projects to choose from for a built-in. */
  projects?: string[];
  /** The one project this list is of. */
  project?: string;
}

function iconKey(status: IntegrationStatus): string {
  return `${status.name}\u0000${status.declaration.kind === "catalog" ? status.icon_url : status.declaration.icon}`;
}

function replaceStatus(listed: Listed | undefined, status: IntegrationStatus) {
  if (!listed?.statuses) return listed;
  return {
    ...listed,
    statuses: listed.statuses.map((item) => (item.name === status.name ? status : item)),
  };
}

async function readList(
  api: IntegrationsApi,
  offered: boolean,
  signal: AbortSignal,
  project?: string,
): Promise<Partial<IntegrationList> & { offered?: boolean; project?: string }> {
  if (api.readIntegrations)
    return { ...(await api.readIntegrations({ offered, project }, signal)), offered, project };
  return { statuses: await api.listIntegrations?.(signal) };
}

const isBuiltIn = (status: IntegrationStatus) => status.declaration.kind === "catalog";

interface IntegrationsProviderProps {
  api: IntegrationsApi;
  /** The catalog the list was read for; a new catalog lists again. */
  catalog: unknown;
  /** The last account change seen on the update stream; a new one lists again. */
  accountsEventUlid?: string;
  /** The account whose catalog can be offered; another one lists again. */
  catalogAccount?: string;
  /** The offers are asked for only while they are on screen: the provider may be slow. */
  offersShown?: boolean;
  /** The local project of the flow on screen: whose built-in connections are shown. */
  flowProject?: string;
  /** Lists what the flows of this local project declare, and offers no other project. */
  onlyProject?: string;
  openIntegrations?: (name?: string) => void;
  children: ReactNode;
}

/**
 * Lists the host's integrations and keeps the list current: it reads again when
 * the catalog changes and when the host reports a connected or removed account.
 */
export function IntegrationsProvider({
  api,
  catalog,
  accountsEventUlid,
  catalogAccount,
  offersShown = false,
  flowProject,
  onlyProject,
  openIntegrations,
  children,
}: IntegrationsProviderProps) {
  const offered =
    offersShown && catalogAccount !== undefined && api.readIntegrations !== undefined;
  const [listed, setListed] = useState<Listed>();
  // With several projects, a built-in's connections are those of one of them: the flow's
  // own, or on the integrations screen the one chosen there until it closes.
  const [ofProject, setOfProject] = useState<Listed>();
  const [chosen, setChosen] = useState<string>();
  const [lastFlowProject, setLastFlowProject] = useState(flowProject);
  if (flowProject !== undefined && flowProject !== lastFlowProject)
    setLastFlowProject(flowProject);
  if (!offersShown && chosen !== undefined) setChosen(undefined);
  // More projects can be chosen once the offers are listed: the choice waits for them, so
  // it does not move to another project while someone uses it.
  const choices = onlyProject === undefined ? listed?.projects : undefined;
  const choosing = offered && !listed?.offered && Boolean(choices?.length);
  const projects = !choosing && choices?.length ? choices : undefined;
  const project =
    projects &&
    ([chosen, lastFlowProject].find((name) => name !== undefined && projects.includes(name)) ??
      projects[0]);
  // Whose connection a built-in's connect and disconnect change.
  const connectionProject = onlyProject ?? project;
  const [icons, setIcons] = useState<Record<string, string>>({});
  const requestedIcons = useRef<{ api: IntegrationsApi; keys: Set<string> }>(undefined);

  useEffect(() => {
    if (!api.listIntegrations) return;
    const controller = new AbortController();
    readList(api, offered, controller.signal, onlyProject).then(
      (list) => {
        if (!controller.signal.aborted) setListed({ api, ...list });
      },
      (error: unknown) => {
        if (controller.signal.aborted) return;
        setListed((current) => ({
          ...current,
          api,
          error: error instanceof Error ? error.message : "Integrations unavailable",
        }));
      },
    );
    return () => controller.abort();
  }, [api, catalog, accountsEventUlid, catalogAccount, offered, onlyProject]);

  useEffect(() => {
    if (project === undefined) return;
    const controller = new AbortController();
    readList(api, offered, controller.signal, project).then(
      (list) => {
        if (!controller.signal.aborted) setOfProject({ api, ...list });
      },
      (error: unknown) => {
        if (controller.signal.aborted) return;
        setOfProject((current) => ({
          ...(current?.project === project ? current : { project }),
          api,
          error: error instanceof Error ? error.message : "Integrations unavailable",
        }));
      },
    );
    return () => controller.abort();
  }, [api, catalog, accountsEventUlid, catalogAccount, offered, project]);

  // Never another project's connections: until the project's own list arrives there is none.
  const shown = choosing
    ? undefined
    : project === undefined
      ? listed
      : ofProject?.project === project
        ? ofProject
        : undefined;
  const statuses = useMemo(() => {
    if (project === undefined || !shown?.statuses) return shown?.statuses;
    return [
      ...shown.statuses.filter(isBuiltIn),
      ...(listed?.statuses ?? []).filter((status) => !isBuiltIn(status)),
    ].sort((a, b) => (a.name < b.name ? -1 : 1));
  }, [listed?.statuses, project, shown?.statuses]);
  useEffect(() => {
    const load = api.getIntegrationIconUrl?.bind(api);
    if (!load || !statuses) return;
    if (requestedIcons.current?.api !== api) requestedIcons.current = { api, keys: new Set() };
    const requested = requestedIcons.current.keys;
    for (const status of statuses) {
      if (status.declaration.kind === "catalog" || status.declaration.icon === null) continue;
      const key = iconKey(status);
      if (requested.has(key)) continue;
      requested.add(key);
      load(status.name).then(
        (url) => setIcons((current) => ({ ...current, [key]: url })),
        // No servable icon file: the integration keeps the generic icon.
        () => undefined,
      );
    }
  }, [api, statuses]);

  const connect = useCallback(
    async (name: string, credential: IntegrationCredential) => {
      if (!api.connectIntegration) throw new Error("This host cannot connect accounts");
      const status = await api.connectIntegration(name, credential);
      setListed((current) => replaceStatus(current, status));
    },
    [api],
  );
  const login = useCallback(
    async (
      name: string,
      client: IntegrationLoginClient,
      onPage: (url: string) => void,
      signal: AbortSignal,
    ) => {
      if (!api.startIntegrationLogin || !api.getIntegrationLogin) {
        throw new Error("This host has no browser login");
      }
      const builtIn =
        connectionProject !== undefined &&
        statuses?.some((status) => status.name === name && isBuiltIn(status));
      let current = await api.startIntegrationLogin(
        name,
        builtIn ? { ...client, project: connectionProject } : client,
      );
      if (signal.aborted) return;
      onPage(current.authorization_url);
      while (current.status === "waiting" && !signal.aborted) {
        current = await api.getIntegrationLogin(current.login_id, signal);
      }
      if (current.status === "failed") throw new Error(current.error ?? "The login failed");
      if (current.status === "connected" && api.listIntegrations) {
        const ofChosen = builtIn && project !== undefined;
        const list = await readList(api, offered, signal, ofChosen ? project : onlyProject);
        if (!signal.aborted) (ofChosen ? setOfProject : setListed)({ api, ...list });
      }
    },
    [api, connectionProject, offered, onlyProject, project, statuses],
  );
  const disconnect = useCallback(
    async (name: string, slug?: string) => {
      if (!api.disconnectIntegration) throw new Error("This host cannot remove accounts");
      const builtIn =
        connectionProject !== undefined &&
        statuses?.some((status) => status.name === name && isBuiltIn(status));
      const status = await api.disconnectIntegration(
        name,
        slug,
        builtIn ? connectionProject : undefined,
      );
      if (!builtIn || project === undefined)
        setListed((current) => replaceStatus(current, status));
      else
        setOfProject((current) =>
          current?.project === project ? replaceStatus(current, status) : current,
        );
    },
    [api, connectionProject, project, statuses],
  );

  const error =
    (listed?.api === api ? listed.error : undefined) ??
    (shown?.api === api ? shown.error : undefined);
  const view = useMemo<IntegrationsView>(() => {
    if (!api.listIntegrations) return UNSUPPORTED;
    const byName = new Map((statuses ?? []).map((status) => [status.name, status]));
    return {
      supported: true,
      loaded: statuses !== undefined,
      statuses: statuses ?? [],
      error,
      offered: shown?.offered,
      offeredError: shown?.offeredError,
      projects,
      project,
      chooseProject: setChosen,
      status: (name) => byName.get(name),
      iconUrl: (name) => {
        const status = byName.get(name);
        return status?.declaration.kind === "catalog"
          ? (status.icon_url ?? undefined)
          : status
            ? icons[iconKey(status)]
            : undefined;
      },
      connect: api.connectIntegration ? connect : undefined,
      login: api.startIntegrationLogin && api.getIntegrationLogin ? login : undefined,
      disconnect: api.disconnectIntegration ? disconnect : undefined,
      openIntegrations,
    };
  }, [
    api,
    connect,
    disconnect,
    error,
    icons,
    login,
    openIntegrations,
    project,
    projects,
    shown?.offered,
    shown?.offeredError,
    statuses,
  ]);

  return <IntegrationsContext.Provider value={view}>{children}</IntegrationsContext.Provider>;
}

export type StepIntegrationsResult =
  { declarations: IntegrationDeclaration[] } | { error: string };

/** A map item (`step[3]`) declares what its step declares. */
function declaringNodeId(nodeId: string): string {
  return nodeId.replace(/\[\d+\]$/, "");
}

/** The integrations one step of the workflow declares; undefined when it declares none. */
export function stepIntegrations(
  workflow: FlowInfoMsg | undefined,
  nodeId: string | undefined,
): StepIntegrationsResult | undefined {
  if (!workflow || nodeId === undefined) return undefined;
  const raw = workflow.integrationDeclarationsJson[declaringNodeId(nodeId)];
  if (raw === undefined) return undefined;
  try {
    return { declarations: parseStepIntegrations(raw) };
  } catch {
    return { error: "Integration declaration unavailable" };
  }
}

const StepIntegrationsContext = createContext<readonly IntegrationDeclaration[]>([]);

/** The integrations of the step being inspected, for the views inside its inspector. */
export const StepIntegrationsProvider = StepIntegrationsContext.Provider;

export function useStepIntegrations(): readonly IntegrationDeclaration[] {
  return useContext(StepIntegrationsContext);
}
