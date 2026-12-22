import {
  runStatusLive,
  WorkspaceBrowser,
  type OperatorUiHostPageProps,
} from "@avalanche-run/operator-ui";
import { useEffect, useMemo, useState } from "react";

import { goTo, workspacesAddress } from "./address";
import { failureText } from "./cloud";
import { listWorkspaces, workspaceSource, type Workspace } from "./workspaces";
import "./workspaces.css";

interface WorkspacesPageProps extends OperatorUiHostPageProps {
  slug?: string;
}

/** The operator's workspaces, with the browser a run's directory has. */
export function WorkspacesPage({ slug, runs }: WorkspacesPageProps) {
  const [list, setList] = useState<Workspace[]>();
  const [error, setError] = useState<string>();
  // A step that changed a workspace publishes its next version before its run ends.
  const ended = Object.values(runs).filter((run) => !runStatusLive(run.status)).length;
  useEffect(() => {
    const controller = new AbortController();
    const read = () =>
      listWorkspaces(controller.signal).then(
        (next) => {
          setList(next);
          setError(undefined);
        },
        (failure: unknown) => {
          if (!controller.signal.aborted) setError(failureText(failure));
        },
      );
    void read();
    window.addEventListener("focus", read);
    return () => {
      window.removeEventListener("focus", read);
      controller.abort();
    };
  }, [ended]);
  const shown = list?.find((item) => item.slug === slug);
  const name = shown?.slug;
  const version = shown?.head_version;
  const source = useMemo(
    () =>
      name === undefined || version === undefined ? undefined : workspaceSource(name, version),
    [name, version],
  );
  return (
    <div className="workspaces-page">
      <h1 className="shell-page-title">Workspaces</h1>
      {error && <p role="alert">{error}</p>}
      {list?.length === 0 && (
        <p>
          No workspaces yet. A step creates one the first time it loads it by name, with{" "}
          <code>ava.Workspace.load(&quot;name&quot;, create=True)</code>.
        </p>
      )}
      {list !== undefined && list.length > 0 && (
        <div className="workspaces">
          <nav aria-label="Workspaces">
            {list.map((item) => (
              <button
                key={item.slug}
                type="button"
                aria-current={item.slug === slug ? "page" : undefined}
                onClick={() => goTo(workspacesAddress(item.slug), { replace: false })}
              >
                <code>{item.slug}</code>
                <small>v{item.head_version}</small>
              </button>
            ))}
          </nav>
          <section aria-label="Workspace">
            {source ? (
              <WorkspaceBrowser key={slug} source={source} kind="Workspace" />
            ) : (
              <p>
                {slug === undefined
                  ? "Pick a workspace to see its versions and files."
                  : `This operator has no workspace named ${slug}.`}
              </p>
            )}
          </section>
        </div>
      )}
    </div>
  );
}
