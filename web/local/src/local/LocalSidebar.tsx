import {
  integrationAccountState,
  ReloadIssues,
  ScheduleBadge,
  useIntegrationsView,
  type FlowInfoMsg,
  type OperatorUiFrameProps,
} from "@avalanche-run/operator-ui";
import {
  Activity,
  ArrowUpRight,
  Building2,
  ChevronDown,
  ChevronRight,
  ChevronsUpDown,
  Cloud,
  CloudAlert,
  FolderTree,
  HardDrive,
  PanelLeft,
  Pin,
  RefreshCcwDot,
  Table2,
  Workflow,
  type LucideIcon,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";

import {
  activityAddress,
  goTo,
  pageAt,
  projectAddress,
  projectOf,
  screenAddress,
  useAddress,
  workspacesAddress,
} from "./address";
import { avalancheDiamond } from "./brand";
import { useCloud } from "./cloud";

interface LocalSidebarProps extends OperatorUiFrameProps {
  pinned: boolean;
  expanded: boolean;
  onHover: (hovered: boolean) => void;
  onTogglePin: () => void;
  /** A page was opened from the sidebar. */
  onNavigate: () => void;
  onOpenAccount: () => void;
  onOpenLink: (project: string) => void;
}

const COLLAPSED_KEY = "avalanche.collapsed-projects";

/** Projects start open; the ones a person closes stay closed. */
function useCollapsedProjects() {
  const [collapsed, setCollapsed] = useState<readonly string[]>(() => {
    try {
      const stored: unknown = JSON.parse(window.localStorage.getItem(COLLAPSED_KEY) ?? "[]");
      return Array.isArray(stored) ? stored.filter((item) => typeof item === "string") : [];
    } catch {
      // Storage may be disabled, or hold something else.
      return [];
    }
  });
  const setOpen = (project: string, open: boolean) => {
    const next = collapsed.filter((item) => item !== project);
    if (!open) next.push(project);
    setCollapsed(next);
    try {
      window.localStorage.setItem(COLLAPSED_KEY, JSON.stringify(next));
    } catch {
      // The choice still holds for this session.
    }
  };
  return { collapsed, setOpen };
}

function byName(a: string, b: string): number {
  return a.localeCompare(b, undefined, { sensitivity: "base", numeric: true });
}

function projectTree(flows: readonly FlowInfoMsg[]): [string, FlowInfoMsg[]][] {
  const projects = new Map<string, FlowInfoMsg[]>();
  for (const flow of flows) {
    const project = projectOf(flow);
    const listed = projects.get(project);
    if (listed) listed.push(flow);
    else projects.set(project, [flow]);
  }
  for (const listed of projects.values())
    listed.sort((a, b) => byName(a.displayName, b.displayName));
  return [...projects].sort(([a], [b]) => byName(a, b));
}

function NavRow({
  icon: Icon,
  label,
  detail,
  selected,
  onOpen,
}: {
  icon: LucideIcon;
  label: string;
  detail?: string;
  selected: boolean;
  onOpen: () => void;
}) {
  return (
    <button
      type="button"
      className="shell-nav-row"
      aria-label={detail ? `${label}, ${detail}` : label}
      aria-current={selected ? "page" : undefined}
      title={detail ? `${label}\n${detail}` : label}
      onClick={onOpen}
    >
      <Icon aria-hidden="true" />
      <span className="shell-wide">{label}</span>
      {detail && <small className="shell-wide">{detail}</small>}
    </button>
  );
}

function FlowRow({
  flow,
  selected,
  onOpen,
}: {
  flow: FlowInfoMsg;
  selected: boolean;
  onOpen: () => void;
}) {
  const Icon = flow.machineSpec ? RefreshCcwDot : Workflow;
  return (
    <li className="shell-flow">
      <button
        type="button"
        aria-current={selected ? "page" : undefined}
        title={`${flow.displayName}\n${flow.filePath}`}
        onClick={onOpen}
      >
        <Icon aria-label={flow.machineSpec ? "State machine" : undefined} />
        <span>
          <span>{flow.displayName}</span>
          <small>{flow.relativeFile}</small>
        </span>
        {flow.cron && <ScheduleBadge workflow={flow} />}
      </button>
    </li>
  );
}

/** Where the cloud console shows the organization. */
function AccountRow({ onOpen }: { onOpen: () => void }) {
  const { account, error, signIn } = useCloud();
  if (!account && !error) return null;
  const organization = account?.state === "signed_in" ? account.organization : undefined;
  const label = signIn
    ? "Waiting for the sign-in…"
    : account?.state === "signed_in"
      ? (organization ?? "Avalanche Cloud")
      : account
        ? "Connect to Avalanche Cloud"
        : "Avalanche Cloud unavailable";
  return (
    <button
      type="button"
      className="shell-nav-row shell-account"
      data-account={account?.state ?? "unavailable"}
      aria-haspopup="dialog"
      aria-label={organization ? `Avalanche Cloud: ${organization}` : label}
      title={label}
      onClick={onOpen}
    >
      {account ? <Cloud aria-hidden="true" /> : <CloudAlert aria-hidden="true" />}
      <span className="shell-wide">{label}</span>
      {account?.state === "signed_in" && (
        <ChevronsUpDown aria-hidden="true" className="shell-wide" />
      )}
    </button>
  );
}

/** Says that a project is linked, or offers to link it. */
function LinkMark({ project, onOpen }: { project: string; onOpen: () => void }) {
  const { account, links } = useCloud();
  const link = links[project];
  if (!link) return null;
  if (link.error)
    return (
      <span
        className="shell-link"
        role="img"
        aria-label={`${project}: ${link.error}`}
        title={link.error}
      >
        <CloudAlert aria-hidden="true" />
      </span>
    );
  if (link.cloudProjectId)
    return (
      <button
        type="button"
        className="shell-link"
        data-linked
        aria-label={`${project} is linked to Avalanche Cloud`}
        title="Linked to Avalanche Cloud"
        onClick={onOpen}
      >
        <Cloud aria-hidden="true" />
      </button>
    );
  if (account?.state !== "signed_in") return null;
  return (
    <button
      type="button"
      className="shell-link"
      aria-label={`Link ${project}`}
      onClick={onOpen}
    >
      Link
    </button>
  );
}

/** Laid out like the cloud console's sidebar: the pages, then each project's flows. */
export function LocalSidebar({
  catalog,
  flow: shownFlow,
  screen,
  hostingLink,
  dataflows,
  onSelect,
  pinned,
  expanded,
  onHover,
  onTogglePin,
  onNavigate,
  onOpenAccount,
  onOpenLink,
}: LocalSidebarProps) {
  const integrations = useIntegrationsView();
  const missing = integrations.statuses.filter(
    (status) =>
      status.used_by.length > 0 &&
      status.requires_account &&
      integrationAccountState(status) === "missing",
  ).length;
  const { account, refreshLinks } = useCloud();
  // Project files hold the links, and saving one gives a new catalog.
  useEffect(() => {
    if (account) refreshLinks();
  }, [refreshLinks, catalog, account]);
  const projects = useMemo(() => projectTree(catalog.workflows), [catalog]);
  const { collapsed, setOpen } = useCollapsedProjects();
  const page = pageAt(useAddress());
  const atHome = page.kind === "home";
  const shownProject = page.kind === "project" ? page.project : undefined;
  const open = (address: string) => {
    goTo(address, { replace: false });
    onNavigate();
  };

  return (
    <aside
      id="local-sidebar"
      className="shell-sidebar"
      aria-label="Sidebar"
      data-expanded={expanded || undefined}
      data-floating={(expanded && !pinned) || undefined}
      onMouseEnter={() => onHover(true)}
      onMouseLeave={() => onHover(false)}
    >
      <button
        type="button"
        className="shell-brand"
        aria-label="Projects home"
        onClick={() => open("/")}
      >
        <img src={avalancheDiamond} alt="" />
        <span className="shell-label shell-wide">Avalanche</span>
      </button>
      <nav aria-label="Pages">
        <AccountRow onOpen={onOpenAccount} />
        <NavRow icon={FolderTree} label="Projects" selected={atHome} onOpen={() => open("/")} />
        <NavRow
          icon={Activity}
          label="Activity"
          selected={page.kind === "activity"}
          onOpen={() => open(activityAddress())}
        />
        <NavRow
          icon={HardDrive}
          label="Workspaces"
          selected={page.kind === "workspaces"}
          onOpen={() => open(workspacesAddress())}
        />
        <NavRow
          icon={Building2}
          label="Integrations"
          detail={missing > 0 ? `${missing} not connected` : undefined}
          selected={screen?.kind === "integrations"}
          onOpen={() => open(screenAddress({ kind: "integrations" }))}
        />
        {dataflows && (
          <NavRow
            icon={Table2}
            label="Data flows"
            selected={screen?.kind === "dataflows"}
            onOpen={() => open(screenAddress({ kind: "dataflows" }))}
          />
        )}
      </nav>
      <div className="shell-tree" inert={!expanded}>
        <ReloadIssues catalog={catalog} visible={expanded} />
        <h2 className="shell-label">Projects</h2>
        {projects.length === 0 && <p>No projects yet</p>}
        <ul>
          {projects.map(([project, flows]) => {
            const isOpen = !collapsed.includes(project);
            return (
              <li key={project} data-project={project}>
                <div className="shell-project">
                  <button
                    type="button"
                    aria-label={`${isOpen ? "Collapse" : "Expand"} ${project}`}
                    aria-expanded={isOpen}
                    onClick={() => setOpen(project, !isOpen)}
                  >
                    {isOpen ? <ChevronDown /> : <ChevronRight />}
                  </button>
                  <button
                    type="button"
                    className="shell-project-name"
                    aria-current={project === shownProject ? "page" : undefined}
                    aria-label={`Open project ${project}`}
                    title={project}
                    onClick={() => {
                      setOpen(project, true);
                      open(projectAddress(project));
                    }}
                  >
                    {project}
                  </button>
                  <LinkMark project={project} onOpen={() => onOpenLink(project)} />
                </div>
                {isOpen && (
                  <ul aria-label={`Flows in ${project}`}>
                    {flows.map((flow) => (
                      <FlowRow
                        key={flow.workflowId}
                        flow={flow}
                        selected={flow.workflowId === shownFlow?.workflowId}
                        onOpen={() => {
                          onSelect({ kind: "workflow", workflowId: flow.workflowId });
                          onNavigate();
                        }}
                      />
                    ))}
                  </ul>
                )}
              </li>
            );
          })}
        </ul>
      </div>
      <footer>
        {hostingLink && (
          <a
            href={hostingLink.href}
            target="_blank"
            rel="noreferrer"
            aria-label={hostingLink.label}
            title={hostingLink.label}
            data-testid="hosting-link"
          >
            <Cloud aria-hidden="true" />
            <span className="shell-wide">{hostingLink.label}</span>
            <ArrowUpRight aria-hidden="true" className="shell-wide" />
          </a>
        )}
        <button
          type="button"
          aria-label={pinned ? "Collapse sidebar" : "Pin sidebar open"}
          title={pinned ? "Collapse sidebar" : "Pin open"}
          aria-controls="local-sidebar"
          aria-expanded={pinned}
          onClick={onTogglePin}
        >
          {expanded && !pinned ? <Pin aria-hidden="true" /> : <PanelLeft aria-hidden="true" />}
        </button>
      </footer>
    </aside>
  );
}
