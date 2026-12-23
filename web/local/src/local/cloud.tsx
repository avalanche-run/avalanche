import type {
  CloudAccount,
  CloudLink,
  CloudProject,
  GrpcWebOperatorApi,
} from "@avalanche-run/operator-ui";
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

/** The operator's cloud account, for the sidebar and the dialogs. */
export interface Cloud {
  /** Undefined until the operator has answered, or when it could not. */
  account?: CloudAccount;
  /** Why the account cannot be read, or the last sign-in or sign-out failed. */
  error?: string;
  /** A browser sign-in in progress; `page` is its address once known. */
  signIn?: { page?: string };
  /** The local projects' links, by project. */
  links: Readonly<Record<string, CloudLink>>;
  /** Call it while a click is handled, or the browser blocks the sign-in page. */
  connect: () => void;
  stopWaiting: () => void;
  signOut: () => Promise<void>;
  projects: () => Promise<CloudProject[]>;
  link: (project: string, cloudProjectId?: string) => Promise<CloudProject>;
  refreshLinks: () => void;
}

/**
 * Deploy, Link and the cloud account are in preview: the page shows them only when the
 * operator started with AVALANCHE_CLOUD_UI=1, which turns this meta tag on.
 */
export const CLOUD_UI =
  document.querySelector<HTMLMetaElement>("meta[data-avalanche-cloud-ui]")?.content === "on";

const CloudContext = createContext<Cloud | undefined>(undefined);

export function useCloud(): Cloud {
  const cloud = useContext(CloudContext);
  if (!cloud) throw new Error("useCloud needs a CloudProvider");
  return cloud;
}

export function failureText(failure: unknown): string {
  return failure instanceof Error && failure.message ? failure.message : "The call failed";
}

export function useCloudAccount(api: GrpcWebOperatorApi): Cloud {
  const [account, setAccount] = useState<CloudAccount>();
  const [unavailable, setUnavailable] = useState<string>();
  // Kept until the next action: a person comes back from the sign-in page to read it.
  const [failed, setFailed] = useState<string>();
  const [signIn, setSignIn] = useState<{ page?: string }>();
  const [links, setLinks] = useState<Readonly<Record<string, CloudLink>>>({});
  const waiting = useRef<AbortController>(undefined);

  const refresh = useCallback(() => {
    api.getCloudAccount().then(
      (next) => {
        setAccount(next);
        setUnavailable(undefined);
        if (next.state === "signed_in") setFailed(undefined);
      },
      (failure: unknown) => {
        setAccount(undefined);
        const code = (failure as { code?: unknown }).code;
        setUnavailable(
          code === "UNIMPLEMENTED" // An operator from before cloud accounts has nothing to show.
            ? undefined
            : code === "PERMISSION_DENIED"
              ? "The operator offers its cloud account only on its own machine, at localhost."
              : failureText(failure),
        );
      },
    );
  }, [api]);
  const refreshLinks = useCallback(() => {
    api.listCloudLinks().then(
      (list) => setLinks(Object.fromEntries(list.map((item) => [item.project, item]))),
      // Then no project says anything about a link.
      () => setLinks({}),
    );
  }, [api]);

  // The delta command signs in and out too, so a person coming back here may find a change.
  useEffect(() => {
    if (!CLOUD_UI) return;
    refresh();
    window.addEventListener("focus", refresh);
    return () => {
      window.removeEventListener("focus", refresh);
      waiting.current?.abort();
    };
  }, [refresh]);

  const stopWaiting = useCallback(() => {
    waiting.current?.abort();
    waiting.current = undefined;
    setSignIn(undefined);
  }, []);
  const connect = useCallback(() => {
    waiting.current?.abort();
    const controller = new AbortController();
    waiting.current = controller;
    const tab = window.open("about:blank", "_blank");
    setFailed(undefined);
    setSignIn({});
    const run = async () => {
      let current = await api.startCloudSignIn();
      if (controller.signal.aborted) {
        tab?.close();
        return;
      }
      setSignIn({ page: current.authorizationUrl });
      if (tab) {
        tab.opener = null;
        tab.location.replace(current.authorizationUrl);
      }
      while (current.status === "waiting" && !controller.signal.aborted)
        current = await api.getCloudSignIn(current.signInId, controller.signal);
      if (current.status === "failed") throw new Error(current.error ?? "The sign-in failed");
      const next = await api.getCloudAccount();
      if (!controller.signal.aborted) setAccount(next);
    };
    run()
      .catch((failure: unknown) => {
        if (controller.signal.aborted) return;
        tab?.close();
        setFailed(failureText(failure));
      })
      .finally(() => {
        if (waiting.current !== controller) return;
        waiting.current = undefined;
        setSignIn(undefined);
      });
  }, [api]);
  const signOut = useCallback(async () => {
    try {
      setAccount(await api.signOutCloud());
      setFailed(undefined);
    } catch (failure) {
      setFailed(failureText(failure));
    }
  }, [api]);
  const projects = useCallback(() => api.listCloudProjects(), [api]);
  const link = useCallback(
    async (project: string, cloudProjectId?: string) => {
      const linked = await api.linkCloudProject(project, cloudProjectId);
      refreshLinks();
      return linked;
    },
    [api, refreshLinks],
  );

  const error = failed ?? unavailable;
  return useMemo(
    () => ({
      account,
      error,
      signIn,
      links,
      connect,
      stopWaiting,
      signOut,
      projects,
      link,
      refreshLinks,
    }),
    [
      account,
      connect,
      error,
      link,
      links,
      projects,
      refreshLinks,
      signIn,
      signOut,
      stopWaiting,
    ],
  );
}

export function CloudProvider({ cloud, children }: { cloud: Cloud; children: ReactNode }) {
  return <CloudContext.Provider value={cloud}>{children}</CloudContext.Provider>;
}
