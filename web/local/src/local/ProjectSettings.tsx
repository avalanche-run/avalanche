import {
  integrationAccountState,
  useIntegrationsView,
  type CatalogSnapshotMsg,
  type FlowEnvironment,
  type FlowInfoMsg,
  type GrpcWebOperatorApi,
} from "@avalanche-run/operator-ui";
import { KeyRound, ListChecks, Plug, type LucideIcon } from "lucide-react";
import { Fragment, useEffect, useState } from "react";

import { goTo, screenAddress, type SettingsSection } from "./address";
import { failureText } from "./cloud";
import { OpenLink, Panel, StatusChip } from "./RunsTable";

/** The console's settings sections that apply to a local project. */
const SECTIONS: { section: SettingsSection; label: string; icon: LucideIcon }[] = [
  { section: "integrations", label: "Integrations", icon: Plug },
  { section: "env", label: "Environment", icon: KeyRound },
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

/** One flow's names, as the console's "Required by flows" row shows them. */
function FlowRequirements({
  label,
  slug,
  entry,
}: {
  label: string;
  slug: string;
  entry?: FlowEnvironment;
}) {
  const names = entry?.names ?? [];
  const missing = names.filter((item) => !item.isSet).length;
  return (
    <tr data-env-flow={slug}>
      <td className="project-env-flow">
        {label}
        <small>{slug}</small>
      </td>
      <td>
        {names.length === 0 ? (
          <span className="project-quiet">None declared</span>
        ) : (
          <span className="project-env-names">
            {names.map(({ name, isSet }) => (
              <span
                key={name}
                className="project-env-name"
                data-env={name}
                data-missing={isSet ? undefined : true}
              >
                <code>{name}</code>
                <small>{isSet ? "set" : "missing"}</small>
              </span>
            ))}
          </span>
        )}
      </td>
      <td className="project-end">
        {names.length > 0 &&
          (missing ? (
            <span
              className="project-missing"
              title="Add it to .env at the project root, then restart ava dev"
            >
              {missing} missing
            </span>
          ) : (
            <span className="project-quiet">All set</span>
          ))}
      </td>
    </tr>
  );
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
    <div className="project-settings-body">
      <div className="project-settings-hint">
        <p>
          To set a missing name, add it to a <code>.env</code> file at the project root, next to{" "}
          <code>avalanche.toml</code>, and keep that file out of git. Then restart{" "}
          <code>ava dev</code>. A name your shell sets keeps the shell&apos;s value.
        </p>
        <p className="project-quiet">
          Values are never shown here. A step on this operator sees the operator's whole
          environment; on Avalanche Cloud it receives only the names its flow declares.
        </p>
      </div>
      <Panel
        label="Required by flows"
        icon={ListChecks}
        note="Names each flow declares under [env] in avalanche.toml, and whether this operator's environment sets them."
      >
        {error && <p role="alert">{error}</p>}
        {declared && (
          <table aria-label="Environment">
            <tbody>
              {flows.map((flow) => (
                <FlowRequirements
                  key={flow.workflowId}
                  label={flow.displayName}
                  slug={flow.flowName ?? flow.displayName}
                  entry={declared.find((item) => item.flow === flow.flowName)}
                />
              ))}
              {declared
                .filter((item) => !served.has(item.flow))
                .map((item) => (
                  <Fragment key={item.flow}>
                    <FlowRequirements
                      label="No flow has this name"
                      slug={item.flow}
                      entry={item}
                    />
                  </Fragment>
                ))}
            </tbody>
          </table>
        )}
      </Panel>
    </div>
  );
}

const KINDS: Record<string, string> = {
  connector: "Connector",
  mcp: "MCP server",
  catalog: "Catalog",
};

/**
 * What this project's flows use, read only: each integration, the steps that use
 * it and its state. Connecting happens on the Integrations page.
 */
function ProjectIntegrations({ flows }: { flows: readonly FlowInfoMsg[] }) {
  const view = useIntegrationsView();
  const ids = new Set(flows.map((flow) => flow.workflowId));
  const used = view.statuses
    .map((status) => ({
      status,
      uses: status.used_by.filter((use) => ids.has(use.workflow_id)),
    }))
    .filter(({ uses }) => uses.length > 0);
  return (
    <div className="project-settings-body">
      <Panel
        label="Used by this project"
        icon={Plug}
        note="The integrations this project's flows declare. Custom connectors are connected on the Integrations page."
      >
        {view.error && <p role="alert">{view.error}</p>}
        {!view.loaded && !view.error ? (
          <p className="project-quiet project-settings-empty">Loading…</p>
        ) : used.length === 0 ? (
          <p className="project-quiet project-settings-empty">
            No flow of this project declares an integration. A step declares one with{" "}
            <code>integrations=[...]</code>.
          </p>
        ) : (
          <table aria-label="Integrations">
            <tbody>
              {used.map(({ status, uses }) => {
                const catalog = status.declaration.kind === "catalog";
                const state = integrationAccountState(status);
                const steps = [
                  ...new Set(uses.map((use) => use.workflow + " / " + use.node_id)),
                ];
                const open = () =>
                  goTo(screenAddress({ kind: "integrations", focusName: status.name }), {
                    replace: false,
                  });
                return (
                  <tr key={status.name} data-integration={status.name}>
                    <td className="project-flow">
                      <span className="project-integration-name">
                        {status.display_name ?? status.name}
                        <span className="project-kind">
                          {KINDS[status.declaration.kind] ?? status.declaration.kind}
                        </span>
                      </span>
                      <span className="project-quiet">Used by {steps.join(", ")}</span>
                    </td>
                    <td>
                      {catalog ? (
                        <span className="project-chip" data-tone="neutral">
                          Coming soon
                        </span>
                      ) : state === "connected" ? (
                        <span className="project-chip" data-tone="success">
                          Connected
                        </span>
                      ) : state === "none" ? (
                        <span className="project-chip" data-tone="neutral">
                          No account needed
                        </span>
                      ) : (
                        <StatusChip tone="waiting" onOpen={open}>
                          {state === "reconnect_needed" ? "Reconnect needed" : "Not connected"}
                        </StatusChip>
                      )}
                    </td>
                    <td className="project-end">
                      {!catalog && (
                        <OpenLink
                          label={"Open " + status.name + " in Integrations"}
                          onOpen={open}
                        />
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </Panel>
    </div>
  );
}

export function ProjectSettings({
  api,
  project,
  catalog,
  flows,
  section,
  onSection,
}: ProjectSettingsProps) {
  return (
    <section className="project-settings">
      <nav aria-label="Settings sections">
        {SECTIONS.map(({ section: value, label, icon: Icon }) => (
          <button
            key={value}
            type="button"
            aria-current={value === section ? "page" : undefined}
            onClick={() => onSection(value)}
          >
            <Icon aria-hidden="true" />
            {label}
          </button>
        ))}
      </nav>
      {section === "env" ? (
        <Environment api={api} project={project} catalog={catalog} flows={flows} />
      ) : (
        <ProjectIntegrations flows={flows} />
      )}
    </section>
  );
}
