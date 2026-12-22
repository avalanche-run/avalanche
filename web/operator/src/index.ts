import "./style.css";

export { capText } from "./capText";

export { DATAFLOW_REFRESH_LABEL, GrpcWebOperatorApi } from "./api";
export type {
  DataflowInfo,
  DataflowRefreshAnswer,
  FlowEnvironment,
  QuarantinedCommit,
} from "./api";
export type {
  CloudAccount,
  CloudDeploy,
  CloudDeployment,
  CloudDeployPreview,
  CloudLink,
  CloudProject,
  CloudSignIn,
} from "./cloudAccount";
// The Data flows list with its Refresh buttons; hosts mount it over their own adapter.
export { DataflowsScreen } from "./Dataflows";
export type {
  AgentEventDescriptorPage,
  AgentEventPageRequest,
  ClassifierEventDescriptorPage,
  ClassifierEventPageRequest,
  LogDescriptorPage,
  LogPageRequest,
  OperatorApi,
  RunLink,
  RunLinks,
  StructuralBaseline,
} from "./api";
export type { RunResultTarget } from "./stepIo";
// Data frames a result refers to, and the bounded preview `OperatorApi.previewFrame` returns.
export type { FramePreview, FramePreviewCell, FrameRef } from "./framePreview";
// The shared result codec, for hosts whose result route returns it (Delta's `/result`).
export { decodeRunResultValue } from "./stepIo";
export type { EvaluationRecord, EvaluationResult } from "./evaluations";
// Integrations: the screen that lists and connects them, and the documents it reads.
export { IntegrationsPanel } from "./Integrations";
export {
  IntegrationVendorGrid,
  IntegrationConnectionsList,
  IntegrationGrantPicker,
} from "./IntegrationCatalog";
export type {
  IntegrationVendor,
  IntegrationConnection,
  IntegrationGrantProject,
} from "./IntegrationCatalog";
export type { IntegrationsPanelProps } from "./Integrations";
export { OrganizationConnectionsPanel, ProjectConnectionsPanel } from "./OrgConnections";
export type {
  ConnectionKind,
  ConnectionInstanceState,
  ConnectionTarget,
  OrgConnection,
  OrgConnectionAssignment,
  OrgConnectionInstance,
  OrgConnectionsApi,
  OrgConnectionsDocument,
  ProjectConnectionRow,
} from "./OrgConnections";
export type { IntegrationsApi } from "./integrationsView";
export {
  integrationAccountState,
  integrationForTool,
  integrationsMissingAccount,
  parseIntegrationLogin,
  parseIntegrationStatus,
  parseIntegrationStatusList,
  parseStepIntegrations,
} from "./integrationAccounts";
export type {
  ConnectorDeclaration,
  IntegrationAccountState,
  IntegrationCredential,
  IntegrationDeclaration,
  IntegrationList,
  IntegrationLogin,
  IntegrationLoginClient,
  IntegrationStatus,
  IntegrationToolDeclaration,
  McpDeclaration,
} from "./integrationAccounts";
export { callStarts } from "./callNodes";
export { RerunRefusedError } from "./rerun";
export type { RerunMode, RerunProblem, RerunRequest } from "./rerun";
export { OperatorUi } from "./ui/OperatorUi";
// Pieces of the built-in sidebar, for a host that draws its own `frame`.
export { ScheduleBadge } from "./Explorer";
export { ReloadIssues } from "./ReloadIssues";
export { useExplorerPinned } from "./useExplorerPinned";
export { useIntegrationsView } from "./integrationsView";
export { WorkspaceDivider } from "./WorkspaceDivider";
// Pieces of the run list and the schedule control, for a page a host draws itself.
export { RunStatus } from "./RunStatusBadge";
export { compareNewestRun } from "./RunListPanel";
export { formatElapsedSeconds } from "./elapsedDuration";
export { describeCron } from "./cron";
export type {
  OperatorUiHost,
  OperatorUiNavigation,
  OperatorUiFrameProps,
  OperatorUiPage,
  OperatorUiPages,
  OperatorUiHostPageProps,
  OperatorUiPresentation,
  OperatorUiProps,
  OperatorUiScreen,
  OperatorUiSelection,
} from "./ui/types";
// A flow's DAG alone, read-only, for pages that show a definition (a shared template).
export { FlowGraph } from "./FlowGraph";
export type { FlowGraphDefinition, FlowGraphProps } from "./FlowGraph";
export { WorkflowWorkspace } from "./WorkflowWorkspace";
export type { RunsPaused } from "./RunControls";
export type {
  WorkflowWorkspaceProps,
  WorkspaceDeployment,
  WorkspaceDeployments,
} from "./WorkflowWorkspace";
export * from "./model";
// Hosts that record a run input as submitted (Delta) hand it over in this shape.
export { submittedRunInput } from "./workflowInput";
// A trace a host holds as recorded bodies, listed as the local operator lists one.
export { liveAgentTrace, recordedAgentTrace } from "./agentTrace/recorded";
export type { RecordedAgentTrace } from "./agentTrace/recorded";
// An agent declaration's main model, for hosts that fill a run topology's `agentModels`.
export { agentDeclarationInstructionLine, agentDeclarationModel } from "./agentRuntime";
export type * from "./machine";
// The statuses a host may retry a machine run from a state in (the fresh-start rule).
export { MACHINE_RETRY_FROM_STATUSES } from "./machine";
// Machine run pieces, for hosts composing the run page (the console port).
export {
  MachineRunActions,
  MachineSendPanel,
  machineStateEntries,
  useMachineHistory,
  useMachineInstance,
  useMachineReactionRun,
  useMachineStateEntry,
  useMachineStateEntryDetails,
  useRunWaits,
} from "./MachineWorkspace";
// The run timeline (bottom pane tab beside Logs), for flow and machine runs.
export { RunTimeline } from "./RunTimeline";
export type { RunTimelineProps, TimelineFocus } from "./RunTimeline";
export {
  filterTimeline,
  flowPending,
  flowTimeline,
  machinePending,
  machineTimeline,
} from "./timelineEntries";
export type {
  GraphHighlight,
  MachineStateEntryDetail,
  PendingItem,
  TimelineArc,
  TimelineEntry,
  TimelineFilter,
  TimelineKind,
} from "./timelineEntries";
export type { MachineHistory, MachineReadRefresh } from "./MachineWorkspace";
export * from "./runStatus";
export { runKeyLabel } from "./runKey";
// Relative run times on one shared low-frequency clock, and the no-truncation
// priority fit for run rows, for hosts' own run surfaces (the console top bar).
export {
  formatAbsoluteTime,
  formatTimeAgo,
  TIME_AGO_TICK_MS,
  TimeAgo,
  useNow,
} from "./timeAgo";
export type { TimeAgoProps } from "./timeAgo";
export {
  fitPriorityFields,
  priorityFieldVisible,
  textMeasure,
  twoLineWidth,
  useObservedWidth,
  usePriorityFit,
} from "./priorityFit";
export type { PriorityField, PriorityFit, PriorityTextField, TextMeasure } from "./priorityFit";
export { RunListPanel, fitRunRow, runSecondaryText, shortRunId } from "./RunListPanel";
export type { MachineGraphView } from "./machineGraph";
// Workspace version view (version list -> file tree -> preview/download) over any source:
// a run's directory or a workspace.
export { WorkspaceBrowser, runDirectorySource, formatBytes } from "./WorkspaceBrowser";
export type { WorkspaceFileEntry, WorkspaceSource, WorkspaceVersion } from "./WorkspaceBrowser";
