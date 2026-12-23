import {
  capText,
  TimeAgo,
  type CloudDeploy,
  type CloudDeployment,
  type GrpcWebOperatorApi,
} from "@avalanche-run/operator-ui";
import { Cloud, CloudAlert, Rocket } from "lucide-react";
import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";

import { failureText, useCloud } from "./cloud";
import { AccountDialog, Dialog, LinkDialog } from "./CloudDialog";
import { DeployDialog } from "./DeployDialog";
import { pageAt, useAddress } from "./address";

const STEPS: [CloudDeploy["step"], string][] = [
  ["checking", "Check"],
  ["building", "Build"],
  ["uploading", "Upload"],
  ["finishing", "Finish"],
];

// What calls fail with while the operator stops and starts again; the page says so above.
const UNREACHABLE: unknown[] = ["CANCELLED", "INTERNAL", "UNAVAILABLE", "UNKNOWN"];
const PATIENCE_MS = 5 * 60_000;

/** The project's deploy, started here or already running, followed to its end. */
function useDeploy(api: GrpcWebOperatorApi, project: string, onEnd: () => void) {
  const [deploy, setDeploy] = useState<CloudDeploy>();
  const [error, setError] = useState<string>();
  const following = useRef<AbortController>(undefined);
  const follow = useCallback(
    (find: (signal: AbortSignal) => Promise<CloudDeploy | undefined>) => {
      following.current?.abort();
      const controller = new AbortController();
      const { signal } = controller;
      following.current = controller;
      setDeploy(undefined);
      setError(undefined);
      const toItsEnd = async () => {
        let current = await find(signal);
        if (!current) return;
        let answered = Date.now();
        while (!signal.aborted) {
          setDeploy(current);
          if (current.status !== "running") break;
          try {
            current = await api.getCloudDeploy(current.deployId, signal);
            answered = Date.now();
          } catch (failure) {
            const { code } = failure as { code?: unknown };
            if (!UNREACHABLE.includes(code) || Date.now() - answered > PATIENCE_MS)
              throw failure;
            if (signal.aborted) return;
            await new Promise((resolve) => setTimeout(resolve, 2000));
          }
        }
        if (!signal.aborted) onEnd();
      };
      toItsEnd().catch((failure: unknown) => {
        if (signal.aborted) return;
        setDeploy(undefined);
        setError(failureText(failure));
        onEnd();
      });
    },
    [api, onEnd],
  );
  const start = useCallback(
    () => follow(() => api.startCloudDeploy(project)),
    [api, follow, project],
  );
  useEffect(() => {
    // Whether one is running is extra: without an answer the button still offers Deploy.
    follow((signal) => api.getRunningCloudDeploy(project, signal).catch(() => undefined));
    return () => following.current?.abort();
  }, [api, follow, project]);
  return { deploy, error, start };
}

/** The linked cloud project's newest deployment, whoever made it. */
function useLastDeployment(api: GrpcWebOperatorApi, project: string, cloudProjectId?: string) {
  const [state, setState] = useState<{ last?: CloudDeployment; error?: string }>();
  const [asked, setAsked] = useState(0);
  const refresh = useCallback(() => setAsked((count) => count + 1), []);
  useEffect(() => {
    if (cloudProjectId === undefined) return;
    const controller = new AbortController();
    api.getLastCloudDeployment(project, controller.signal).then(
      (last) => {
        if (!controller.signal.aborted) setState({ last });
      },
      (failure: unknown) => {
        if (!controller.signal.aborted) setState({ error: failureText(failure) });
      },
    );
    return () => controller.abort();
  }, [api, asked, cloudProjectId, project]);
  return { ...(cloudProjectId === undefined ? undefined : state), loaded: !!state, refresh };
}

function environmentPage(projectPage: string): string {
  const page = new URL(projectPage);
  page.searchParams.set("tab", "settings");
  page.searchParams.set("section", "env");
  return page.href;
}

function Progress({ deploy }: { deploy?: CloudDeploy }) {
  const at = STEPS.findIndex(([step]) => step === deploy?.step);
  return (
    <ol className="project-deploy" aria-label="Deploy progress">
      {STEPS.map(([step, label], index) => (
        <li
          key={step}
          aria-current={deploy?.status === "running" && index === at ? "step" : undefined}
          data-done={deploy?.status === "succeeded" || index < at || undefined}
          data-failed={(deploy?.status === "failed" && index === at) || undefined}
        >
          {label}
        </li>
      ))}
    </ol>
  );
}

function LastDeployment({ last }: { last: CloudDeployment }) {
  return (
    <p>
      Last deployed <TimeAgo at={last.createdAt * 1000} /> to{" "}
      <strong>{last.projectName}</strong>.
      {last.url && (
        <>
          {" "}
          <a href={last.url} target="_blank" rel="noreferrer">
            Open in cloud
          </a>
          {" · "}
          <a href={environmentPage(last.url)} target="_blank" rel="noreferrer">
            Set env values
          </a>
        </>
      )}
    </p>
  );
}

/** Says that the project is linked to a cloud project, or offers to link it. */
export function LinkButton({ project }: { project: string }) {
  const { account, links } = useCloud();
  const [open, setOpen] = useState(false);
  const link = links[project];
  if (!link) return null;
  if (link.error)
    return (
      <span className="project-link" role="img" aria-label={link.error} title={link.error}>
        <CloudAlert aria-hidden="true" />
      </span>
    );
  if (!link.cloudProjectId && account?.state !== "signed_in") return null;
  return (
    <>
      <button
        type="button"
        className="project-link"
        data-linked={link.cloudProjectId ? true : undefined}
        title={link.cloudProjectId ? "Linked to Avalanche Cloud" : "Link to a cloud project"}
        onClick={() => setOpen(true)}
      >
        {capText(
          <>
            <Cloud aria-hidden="true" />
            {link.cloudProjectId ? "Linked" : "Link"}
          </>,
        )}
      </button>
      {open && <LinkDialog project={project} onClose={() => setOpen(false)} />}
    </>
  );
}

/** Deploys the project to Avalanche Cloud; its dialog holds the progress and the result. */
export function DeployButton({ api, project }: { api: GrpcWebOperatorApi; project: string }) {
  const { account, links, refreshLinks } = useCloud();
  const [open, setOpen] = useState(false);
  // Before a deploy the dialog asks; during and after one it says how it went.
  const [asking, setAsking] = useState(true);
  const signedIn = account?.state === "signed_in";
  const link = links[project];
  const {
    last,
    error: unread,
    loaded,
    refresh,
  } = useLastDeployment(api, project, signedIn ? link?.cloudProjectId : undefined);
  const { deploy, error, start } = useDeploy(api, project, refresh);
  const running = deploy?.status === "running";
  const failure = error ?? deploy?.error;
  const close = () => setOpen(false);
  const newest = last ? (
    <LastDeployment last={last} />
  ) : unread && unread !== failure ? (
    <p role="alert" className="shell-dialog-error">
      {unread}
    </p>
  ) : loaded && !running ? (
    <p>Not deployed yet.</p>
  ) : null;

  // Each choice leads to the next: connect, link, confirm, then the progress.
  const dialog =
    running || !asking ? (
      <Dialog title={`Deploy ${project}`} onClose={close}>
        {!error && <Progress deploy={deploy} />}
        {failure && (
          <p role="alert" className="shell-dialog-error">
            {failure}
          </p>
        )}
        {deploy?.status === "succeeded" && <p role="status">The deploy finished.</p>}
        {(running || (!deploy && !error)) && (
          <p>It continues if you close this or leave the page.</p>
        )}
        {newest}
        <footer>
          {(failure || deploy?.status === "succeeded") && (
            <button type="button" onClick={() => setAsking(true)}>
              Deploy again
            </button>
          )}
          <button type="button" className="shell-primary" onClick={close}>
            Close
          </button>
        </footer>
      </Dialog>
    ) : !signedIn ? (
      <AccountDialog onClose={close} />
    ) : !link?.cloudProjectId ? (
      <LinkDialog project={project} onClose={close} onLinked={() => undefined} />
    ) : (
      <DeployDialog
        api={api}
        project={project}
        newest={newest}
        onClose={close}
        onDeploy={() => {
          setAsking(false);
          start();
        }}
      />
    );

  return (
    <>
      <button
        type="button"
        className="project-deploy-button"
        disabled={link?.error !== undefined}
        title={link?.error ?? "Deploy to Avalanche Cloud"}
        onClick={() => {
          refreshLinks();
          setAsking(!running && !failure);
          setOpen(true);
        }}
      >
        {capText(
          <>
            <Rocket aria-hidden="true" />
            {running ? "Deploying…" : failure ? "Deploy failed" : "Deploy"}
          </>,
        )}
      </button>
      {open && dialog}
    </>
  );
}

/** The operator the frame reads, for buttons it draws outside a page. */
export const OperatorApiContext = createContext<GrpcWebOperatorApi | undefined>(undefined);

/** Link and Deploy in the top bar while a flow's page is open: they act on its project. */
export function FlowDeployActions() {
  const api = useContext(OperatorApiContext);
  const page = pageAt(useAddress());
  if (!api || page.kind !== "flow") return null;
  return (
    <div className="project-actions shell-top-actions">
      <LinkButton project={page.project} />
      <DeployButton api={api} project={page.project} />
    </div>
  );
}
