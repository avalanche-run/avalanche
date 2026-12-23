import type { ComponentType, ReactNode } from "react";

import type { OperatorApi } from "../api";
import type { CatalogSnapshotMsg, FlowInfoMsg, RunSummaryMsg } from "../model";

export type OperatorUiSelection =
  { kind: "workflow"; workflowId: string } | { kind: "run"; workflowId: string; runId: string };

export interface OperatorUiPresentation {
  rootLabel: string;
  brandImageUrl: string;
  unavailableDescription: string;
  /** Said above the page while the operator does not answer. Default: the error itself. */
  disconnectedDescription?: string;
  workflowReloadDescription: string;
  /** Where these workflows can be hosted: a link at the foot of the sidebar. None by default. */
  hostingLink?: { label: string; href: string };
  /** The account whose catalog the integrations screen offers. None: only what is declared. */
  integrationsAccount?: string;
  /** Custom connectors and the catalog on tabs, the catalog as coming soon. */
  integrationsCatalogComingSoon?: boolean;
  definitionLabel?: string;
}

export interface OperatorUiHost {
  api: OperatorApi;
  presentation: OperatorUiPresentation;
}

/** A screen that takes the workspace's place. */
export type OperatorUiScreen =
  /** `focusName` is the integration to bring into view with its connect form open. */
  { kind: "integrations"; focusName?: string } | { kind: "dataflows" };

/** What a page the host draws itself gets: what the operator serves now, and its controls. */
export interface OperatorUiHostPageProps {
  catalog: CatalogSnapshotMsg;
  runs: Readonly<Record<string, RunSummaryMsg>>;
  /** Changes when an integration's account is connected or removed. */
  integrationAccountsEventUlid?: string;
  onSelect: (selection: OperatorUiSelection) => void;
  /** Keeps the schedule's stored input. The next catalog carries the change. */
  setScheduleEnabled: (workflowId: string, enabled: boolean) => Promise<void>;
}

/**
 * What an address shows: a screen, a selection, a page the host draws itself, or a
 * notice that it names no page.
 */
export interface OperatorUiPage {
  screen?: OperatorUiScreen;
  selection?: OperatorUiSelection;
  render?: (props: OperatorUiHostPageProps) => ReactNode;
  notice?: { title: string; description: string };
}

/**
 * For a host that gives every page an address. The address is the host's only state:
 * `OperatorUi` asks what it shows, with what the operator serves now, and tells the host
 * where the person goes.
 */
export interface OperatorUiPages {
  /** Pure; asked again when the object, the catalog or the runs change. */
  pageFor: (served: {
    catalog: CatalogSnapshotMsg;
    runs: Readonly<Record<string, RunSummaryMsg>>;
  }) => OperatorUiPage;
  /**
   * A flow's page, or one of its runs, was opened. `replace`: the page moved by itself,
   * from one followed run to the next, so there is no step to come back to.
   */
  onOpen: (flow: FlowInfoMsg, runId: string | undefined, options: { replace: boolean }) => void;
  /** The page on screen now, for a host whose address named it another way. */
  onShown: (flow: FlowInfoMsg, runId: string | undefined) => void;
  /** Undefined closes the screen. */
  onScreenChange: (screen: OperatorUiScreen | undefined) => void;
}

export interface OperatorUiNavigation {
  selection: OperatorUiSelection | undefined;
  onSelectionChange: (selection: OperatorUiSelection | undefined) => void;
}

/** What a host's frame draws around the page: its own sidebar and top bar. */
export interface OperatorUiFrameProps {
  catalog: CatalogSnapshotMsg;
  connection: "connecting" | "live" | "reconnecting";
  /** The flow whose page, or whose run, is on screen. */
  flow?: FlowInfoMsg;
  run?: { runId: string; label?: string; expired: boolean };
  screen?: OperatorUiScreen;
  hostingLink?: OperatorUiPresentation["hostingLink"];
  /** The operator lists data flows. */
  dataflows: boolean;
  onSelect: (selection: OperatorUiSelection) => void;
  /** The page itself; it fills a flex column. */
  children: ReactNode;
}

export interface OperatorUiProps {
  host: OperatorUiHost;
  navigation?: OperatorUiNavigation;
  /** Takes the place of `navigation`. */
  pages?: OperatorUiPages;
  /** Takes the place of the built-in sidebar and top bar. Keep its identity stable. */
  frame?: ComponentType<OperatorUiFrameProps>;
}
