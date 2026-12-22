import type { OperatorApi } from "../api";
import type { CatalogSnapshotMsg, FlowInfoMsg, RunSummaryMsg } from "../model";

export type OperatorUiSelection =
  { kind: "workflow"; workflowId: string } | { kind: "run"; workflowId: string; runId: string };

export interface OperatorUiPresentation {
  rootLabel: string;
  brandImageUrl: string;
  unavailableDescription: string;
  workflowReloadDescription: string;
  /** Where these workflows can be hosted: a link at the foot of the sidebar. None by default. */
  hostingLink?: { label: string; href: string };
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

/** What an address shows: a screen, else a selection, else a notice that it names no page. */
export interface OperatorUiPage {
  screen?: OperatorUiScreen;
  selection?: OperatorUiSelection;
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

export interface OperatorUiProps {
  host: OperatorUiHost;
  navigation?: OperatorUiNavigation;
  /** Takes the place of `navigation`. */
  pages?: OperatorUiPages;
}
