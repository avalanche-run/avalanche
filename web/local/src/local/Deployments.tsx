import {
  TimeAgo,
  type CloudDeploy,
  type CloudDeployment,
  type GrpcWebOperatorApi,
} from "@avalanche-run/operator-ui";
import { useCallback, useEffect, useRef, useState } from "react";

import { failureText, useCloud } from "./cloud";
import { AccountDialog, LinkDialog } from "./CloudDialog";
import { DeployDialog } from "./DeployDialog";
import { Panel } from "./RunsTable";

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
    // Whether one is running is extra: without an answer the tab still offers Deploy.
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

function Progress({ deploy }: { deploy: CloudDeploy }) {
  const at = STEPS.findIndex(([step]) => step === deploy.step);
  return (
    <ol className="project-deploy" aria-label="Deploy progress">
      {STEPS.map(([step, label], index) => (
        <li
          key={step}
          aria-current={deploy.status === "running" && index === at ? "step" : undefined}
          data-done={deploy.status === "succeeded" || index < at || undefined}
          data-failed={(deploy.status === "failed" && index === at) || undefined}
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
          </a>{" "}
          <a href={environmentPage(last.url)} target="_blank" rel="noreferrer">
            Set env values
          </a>
        </>
      )}
    </p>
  );
}

/** The project's Deployments tab: what runs here, and the copy in the cloud. */
export function Deployments({ api, project }: { api: GrpcWebOperatorApi; project: string }) {
  const { account, links, refreshLinks } = useCloud();
  const [asking, setAsking] = useState(false);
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
  const close = () => setAsking(false);
  const failure = link?.error ?? error ?? deploy?.error ?? unread;
  return (
    <>
      <Panel label="On this machine">
        <p>
          Runs on this operator use the code in the project&apos;s folder: save a file, and the
          next run uses it.
        </p>
      </Panel>
      <Panel label="On Avalanche Cloud">
        {deploy && <Progress deploy={deploy} />}
        {failure && <p role="alert">{failure}</p>}
        {last ? (
          <LastDeployment last={last} />
        ) : (
          !unread && (
            <p>
              {signedIn && link?.cloudProjectId && loaded
                ? "Not deployed yet. "
                : "A deployment is a copy of the project that runs without this machine. "}
            </p>
          )
        )}
        <div className="project-actions">
          <button
            type="button"
            disabled={running || link?.error !== undefined}
            onClick={() => {
              refreshLinks();
              setAsking(true);
            }}
          >
            {running ? "Deploying…" : "Deploy"}
          </button>
        </div>
      </Panel>
      {/* Each choice leads to the next: connect, link, then deploy. */}
      {asking &&
        (!signedIn ? (
          <AccountDialog onClose={close} />
        ) : !link?.cloudProjectId ? (
          <LinkDialog project={project} onClose={close} onLinked={() => undefined} />
        ) : (
          <DeployDialog
            api={api}
            project={project}
            onClose={close}
            onDeploy={() => {
              close();
              start();
            }}
          />
        ))}
    </>
  );
}
