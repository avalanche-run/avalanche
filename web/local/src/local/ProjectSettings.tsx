import {
  IntegrationsPanel,
  type CatalogSnapshotMsg,
  type FlowEnvironment,
  type FlowInfoMsg,
  type GrpcWebOperatorApi,
} from "@avalanche-run/operator-ui";
import { Fragment, useEffect, useState } from "react";

import type { SettingsSection } from "./address";
import { failureText, useCloud } from "./cloud";
import { Panel } from "./RunsTable";

const SECTIONS: { section: SettingsSection; label: string }[] = [
  { section: "integrations", label: "Integrations" },
  { section: "env", label: "Environment" },
];

interface ProjectSettingsProps {
  api: GrpcWebOperatorApi;
  project: string;
  catalog: CatalogSnapshotMsg;
  flows: readonly FlowInfoMsg[];
  integrationAccountsEventUlid?: string;
  section: SettingsSection;
  onSection: (section: SettingsSection) => void;
}

/** The project file as it is now: read again on a reload of flows and on coming back. */
function useProjectEnvironment(api: GrpcWebOperatorApi, project: string, revision: string) {
  const [state, setState] = useState<{ declared?: FlowEnvironment[]; error?: string }>({});
  useEffect(() => {
    const controller = new AbortController();
    const load = () => {
      api.listProjectEnvironment(project, controller.signal).then(
        (declared) => {
          if (!controller.signal.aborted) setState({ declared });
        },
        (failure: unknown) => {
          if (!controller.signal.aborted) setState({ error: failureText(failure) });
        },
      );
    };
    load();
    window.addEventListener("focus", load);
    return () => {
      controller.abort();
      window.removeEventListener("focus", load);
    };
  }, [api, project, revision]);
  return state;
}

function EnvironmentRows({ label, entry }: { label: string; entry?: FlowEnvironment }) {
  if (!entry?.names.length)
    return (
      <tr>
        <td>{label}</td>
        <td colSpan={2} className="project-quiet">
          Declares no names
        </td>
      </tr>
    );
  return entry.names.map(({ name, isSet }, index) => (
    <tr key={name} data-env={name}>
      <td>{index === 0 && label}</td>
      <td>
        <code>{name}</code>
      </td>
      <td className={isSet ? undefined : "project-missing"}>{isSet ? "Set" : "Not set"}</td>
    </tr>
  ));
}

function Environment({
  api,
  project,
  catalog,
  flows,
}: Pick<ProjectSettingsProps, "api" | "project" | "catalog" | "flows">) {
  const { declared, error } = useProjectEnvironment(api, project, catalog.revision);
  const served = new Set(flows.map((flow) => flow.flowName));
  return (
    <Panel label="Environment">
      <p>
        The names each flow declares under <code>[env]</code> in <code>avalanche.toml</code>,
        and whether each is set in the environment this operator was started with. Values are
        never shown. To set one, stop the operator, set it, and start again. A step here sees
        the operator&apos;s whole environment; on Avalanche Cloud it receives only the names its
        flow declares.
      </p>
      {error && <p role="alert">{error}</p>}
      {declared && (
        <table aria-label="Environment">
          <thead>
            <tr>
              <th scope="col">Flow</th>
              <th scope="col">Name</th>
              <th scope="col">On this operator</th>
            </tr>
          </thead>
          <tbody>
            {flows.map((flow) => (
              <EnvironmentRows
                key={flow.workflowId}
                label={flow.displayName}
                entry={declared.find((item) => item.flow === flow.flowName)}
              />
            ))}
            {declared
              .filter((item) => !served.has(item.flow))
              .map((item) => (
                <Fragment key={item.flow}>
                  <EnvironmentRows
                    label={`${item.flow} (no flow has this name)`}
                    entry={item}
                  />
                </Fragment>
              ))}
          </tbody>
        </table>
      )}
    </Panel>
  );
}

export function ProjectSettings({
  api,
  project,
  catalog,
  flows,
  integrationAccountsEventUlid,
  section,
  onSection,
}: ProjectSettingsProps) {
  const { account } = useCloud();
  const signedIn = account?.state === "signed_in";
  return (
    <>
      <div className="project-filters" role="group" aria-label="Settings sections">
        {SECTIONS.map(({ section: value, label }) => (
          <button
            key={value}
            type="button"
            aria-pressed={value === section}
            onClick={() => onSection(value)}
          >
            {label}
          </button>
        ))}
      </div>
      {section === "env" ? (
        <Environment api={api} project={project} catalog={catalog} flows={flows} />
      ) : (
        <IntegrationsPanel
          api={api}
          project={project}
          revision={`${catalog.revision}/${integrationAccountsEventUlid ?? ""}`}
          catalogAccount={signedIn ? (account.organization ?? "") : undefined}
          description={`The outside services this project's flows declare${signedIn ? ", then the catalog you can connect" : ""}. Stored credentials are never shown.`}
        />
      )}
    </>
  );
}
