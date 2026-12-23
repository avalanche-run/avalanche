import {
  describeCron,
  type CloudDeployPreview,
  type GrpcWebOperatorApi,
} from "@avalanche-run/operator-ui";
import { useEffect, useState, type ReactNode } from "react";

import { failureText, useCloud } from "./cloud";
import { Dialog } from "./CloudDialog";

function Names({ names }: { names: readonly string[] }) {
  return names.map((name, index) => (
    <span key={name}>
      {index > 0 && ", "}
      <code>{name}</code>
    </span>
  ));
}

function EnvNames({ missing }: { missing?: string[] }): ReactNode {
  if (!missing) return "You may not see which names are set in the cloud";
  if (missing.length === 0) return "Every name the flows declare is set in the cloud";
  return (
    <>
      Not set in the cloud yet: <Names names={missing} />. Runs of a flow that lists one fail
      until you set it there.
    </>
  );
}

function Preview({ preview }: { preview: CloudDeployPreview }) {
  const { account } = useCloud();
  const { flows, startingSchedules } = preview;
  return (
    <>
      <dl>
        <dt>Cloud project</dt>
        <dd>
          <strong>{preview.projectName}</strong>
          {account?.organization && ` in ${account.organization}`}{" "}
        </dd>
        <dt>Flows</dt>
        <dd>
          <Names names={flows} />
        </dd>
        <dt>Environment</dt>
        <dd>
          <EnvNames missing={preview.missingEnv} />
        </dd>
        <dt>Schedules that turn on</dt>
        <dd>
          {startingSchedules.length === 0
            ? "None"
            : startingSchedules.map(({ flow, cron }) => (
                <div key={flow}>
                  <code>{flow}</code> {describeCron(cron) ?? cron} (UTC)
                </div>
              ))}
        </dd>
      </dl>
      <p>
        The code in the project&apos;s folder is sent. No env value is.
        {startingSchedules.length > 0 &&
          " A schedule that is on here too then runs in both places."}
      </p>
    </>
  );
}

/** Says what the deploy would do, and starts it when the person agrees. */
export function DeployDialog({
  api,
  project,
  newest,
  onClose,
  onDeploy,
}: {
  api: GrpcWebOperatorApi;
  project: string;
  /** The linked project's newest deployment, in words. */
  newest: ReactNode;
  onClose: () => void;
  onDeploy: () => void;
}) {
  const [preview, setPreview] = useState<CloudDeployPreview>();
  const [error, setError] = useState<string>();
  useEffect(() => {
    const controller = new AbortController();
    api.previewCloudDeploy(project, controller.signal).then(
      (next) => {
        if (!controller.signal.aborted) setPreview(next);
      },
      (failure: unknown) => {
        if (!controller.signal.aborted) setError(failureText(failure));
      },
    );
    return () => controller.abort();
  }, [api, project]);
  return (
    <Dialog title={`Deploy ${project}`} onClose={onClose}>
      {error && (
        <p role="alert" className="shell-dialog-error">
          {error}
        </p>
      )}
      {!preview && !error && <p role="status">Reading the project&apos;s flows…</p>}
      {preview && <Preview preview={preview} />}
      {/* A project the preview cannot read has no deployment worth naming: the error says why. */}
      {!error && newest}
      <footer>
        <button type="button" onClick={onClose}>
          Cancel
        </button>
        <button type="button" className="shell-primary" disabled={!preview} onClick={onDeploy}>
          Deploy
        </button>
      </footer>
    </Dialog>
  );
}
