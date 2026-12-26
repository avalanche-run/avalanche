"""Operator — isolated run coordination and parent-owned state."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import math
import multiprocessing
import multiprocessing.reduction
import os
import queue
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from bisect import bisect_left, bisect_right
from collections import OrderedDict, deque
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from itertools import islice
from multiprocessing.connection import Connection
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Callable, Literal, TypeVar
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, JsonValue, PositiveInt
from pydantic_core import PydanticSerializationError, to_jsonable_python

from avalanche._dataflow import (
    DataflowNotFoundError,
    DataflowSpec,
    RefreshInput,
    pending_versions,
    refuse_unforced_full,
    reset_streaming_table,
)
from avalanche._frames import (
    LAKE_FOLDER_NAME,
    FramePreview,
    FrameRef,
    LocalFrameStore,
    preview_frame,
)
from avalanche._tables import LocalTableCatalog, TableNotFoundError
from avalanche._tables._models import CommitWriter, QuarantinedCommit
from avalanche._tables._position import InputDone
from avalanche.classifier.models import (
    ChoiceAnswer,
    ClassifierDeclaration,
    ClassifierInvocation,
    NoulAnswer,
)
from avalanche.cloud_account import (
    CloudDeploy,
    CloudDeployment,
    CloudDeployPreview,
    CloudProject,
)
from avalanche.evaluations import EvaluationDeclaration
from avalanche.integrations import oauth
from avalanche.integrations.accounts import (
    AccountLoginExpiredError,
    AccountUnavailableError,
    ApiKeyCredential,
    Credential,
    OAuthCredential,
)
from avalanche.integrations.declaration import CatalogDeclaration
from avalanche.integrations.providers import (
    CatalogBindings,
    IntegrationProvider,
    NamedIntegrationProvider,
    ProjectIntegrationProvider,
    ProviderNotInstalledError,
    ProviderSelectionError,
    ProviderUnavailableError,
    integration_provider,
    named_integration_provider,
)
from avalanche.local_waits import WaitRefusalError
from avalanche.local_workspaces import LocalWorkspaceStore
from avalanche.mapping import MapSpec, NodesExpanded
from avalanche.policies import MAX_GENERATION, NonRetryableError, is_failure_code
from avalanche.references import read_stored_trees
from avalanche.reruns import RerunRefusal, RerunRefusedError, SavedOutputIndex, SavedStepOutput
from avalanche.run_input import INPUT_INVALID, check_run_input
from avalanche.run_keys import KEYED_RERUN_REFUSAL
from avalanche.run_names import MAX_RUN_NAME_LENGTH
from avalanche.run_output import OUTPUT_INVALID
from avalanche.run_status import (
    EMPTY_WAITING_ON,
    HUMAN_STATUSES,
    WAIT_KIND_SLOT,
    error_message,
    error_step,
)
from avalanche.runtime import Rerun
from avalanche.step_interface import StepInterface

from ._signals import shutdown_cleanup
from .catalog_connections import declares_built_in, resolve_catalog_connections
from .cloud_account import CloudAccountSlot, CloudLinkStatus
from .dataflows import (
    DataflowRefreshes,
    DataflowState,
    RefreshAnswer,
    RefreshTrigger,
    table_owners,
)
from .discovery import (
    DEFAULT_DISCOVERY_TIMEOUT,
    DEFAULT_PREPARE_TIMEOUT,
    ConfiguredRoot,
    WorkflowDiscoveryError,
    project_folder,
    raise_for_discovery_diagnostics,
    stored_flow_project,
)
from .evaluation_models import EvaluationRecord
from .evaluation_worker import EvaluationOutcome, EvaluationRequest, EvaluationWorkers
from .frame_lake import FrameLake
from .identity import operator_identity
from .input_files import (
    INPUT_FILE_FOLDER_NAME,
    InputFileStaging,
    StagedInputFile,
    StagedInputFileError,
)
from .integration_accounts import (
    AccountsResponse,
    IntegrationConnectError,
    IntegrationProjectError,
    IntegrationStatus,
    IntegrationStatusList,
    UnknownIntegrationError,
    check_credential_fits,
    integration_statuses,
    start_account_server,
)
from .integration_icons import IntegrationIcon, IntegrationIconError, read_integration_icon
from .integration_logins import (
    DEFAULT_LOGIN_PORT,
    IntegrationLogin,
    IntegrationLoginError,
    IntegrationLogins,
    StartIntegrationLoginRequest,
)
from .machine_host import (
    CatalogReloaded,
    MachineHost,
    StateEntryFinished,
    names_decision_state,
)
from .models import (
    CLOCK_TIME_FLOOR,
    TERMINAL_RUN_STATUSES,
    AgentEvent,
    AgentEventAppended,
    AgentEventDescriptor,
    AgentEventDetailAppended,
    AgentEventPage,
    CatalogReloadRequired,
    CatalogReplaced,
    CatalogSnapshot,
    CatalogView,
    ClassifierAnswerSummary,
    ClassifierChoiceSummary,
    ClassifierEvent,
    ClassifierEventAppended,
    ClassifierEventDescriptor,
    ClassifierEventDetailAppended,
    ClassifierEventPage,
    ClassifierNoulSummary,
    ClassifierScoreSummary,
    DetailUpdate,
    FinalizedTrace,
    InputFileFields,
    IntegrationAccountsChanged,
    LogAppended,
    LogDetailAppended,
    LogEntry,
    LogLevel,
    LogPage,
    LogRecordDescriptor,
    MissingRunInputError,
    NodeSnapshot,
    NodeState,
    NodeStatus,
    NodeStatusChanged,
    OperatorUpdate,
    OperatorUpdateChange,
    OperatorUpdateEnvelope,
    ResetRequired,
    RunCreated,
    RunInput,
    RunNodesExpanded,
    RunSnapshot,
    RunState,
    RunStatus,
    RunStatusChanged,
    RunSummary,
    RunSummaryPage,
    SequencedLogEntry,
    StepRetry,
    TerminalSealAppended,
    TerminalSealDescriptor,
    TraceDescriptor,
    TraceFinalized,
    TraceHeader,
    TriggerKind,
    WorkflowDescriptor,
    WorkflowDiscoveryDiagnostic,
    WorkflowInfo,
    WorkflowReloadStatus,
    WorkflowTopology,
    input_file_fields,
    missing_required_input,
    schedule_input_from_python,
)
from .project_environment import FlowEnvironment, project_environment
from .registry import (
    AmbiguousWorkflow,
    UnknownWorkflow,
    WorkflowRegistry,
    descriptor_to_info,
    workflow_revision,
)
from .request_hosts import RequestHosts
from .result_store import (
    RESULTS_DIRECTORY,
    PendingResultBundle,
    ResultPublicationCancelledError,
    ResultStore,
    StoredWorkflowResult,
    duplicate_bundle_descriptor_for_spawn,
    report_result_index,
    require_worker_descriptor_transfer,
)
from .results import (
    EncodedWorkflowResult,
    decode_workflow_result,
    validate_workflow_result_document,
)
from .run_directories import (
    WORKSPACE_FOLDER_NAME,
    DirectoryChunk,
    StagedDirectory,
    StagedDirectoryError,
    open_workspace_root,
    stage_input_directory,
)
from .run_processes import (
    DEFAULT_CANCEL_GRACE_SECONDS,
    RunProcess,
    RunProcessLookupError,
    identify_run_process,
    process_group_has_live_members,
    stop_run_process,
)
from .run_topology import expand_run
from .run_worker import run_worker
from .schedule_moves import move_stored_schedules, stored_schedule_info
from .source import is_watch_path_included, resolve_live_source
from .state import DEFAULT_STATE_DB, OperatorStateStore, StateDbPath, StateStoreError
from .state.agent_events import RunAgentEventsTable
from .state.classifier_events import RunClassifierEventsTable
from .state.evaluations import RunEvaluationsTable
from .state.integration_accounts import IntegrationAccountsTable
from .state.logs import RunLogsTable
from .state.machines import InstanceRecord, MachinesTable
from .state.metadata import OperatorMetadataTable
from .state.projects import assign_project, flows_without_project
from .state.results import (
    RunResultTable,
    StepResultTable,
    exit_result_node,
    reaction_result_node,
)
from .state.run_calls import RunCallsTable, RunLink
from .state.run_details import load_run_detail_totals
from .state.runs import RunRequest, RunsTable, StoredRun
from .state.schedule_input_files import (
    SCHEDULE_INPUT_FOLDER_NAME,
    ScheduleInputFileClaims,
    ScheduleInputFileFolder,
)
from .state.schedules import ScheduleState
from .state.step_outputs import (
    ReusedOutputRecord,
    ReusedOutputsTable,
    SavedOutputRecord,
    StepOutputsTable,
)
from .state.traces import RunTracesTable
from .state.waits import WaitsTable
from .step_io import StepInputs, StepIo, StepValuePreview
from .step_outputs import (
    STEP_OUTPUT_FOLDER_NAME,
    LocalSavedOutputProvider,
    RerunAssignment,
    StepOutputStore,
)
from .wait_control import (
    FinalWaitSnapshot,
    RunControls,
    WaitControlRequest,
    WaitControlResponse,
)
from .webhooks import DEFAULT_WEBHOOK_PORT, WebhookServer, routes_for
from .windows_job import WindowsJob, assign_process, close_job, create_kill_on_close_job
from .workflow_metadata import (
    MAX_PREPARED_INPUT_LENGTH,
    PreparedRunInput,
    WorkflowInputDeclaration,
)

if TYPE_CHECKING:
    from avalanche.agent.trace import AgentTraceHeader

_LEVEL_MAP = {
    logging.DEBUG: LogLevel.DEBUG,
    logging.INFO: LogLevel.INFO,
    logging.WARNING: LogLevel.WARN,
    logging.ERROR: LogLevel.ERROR,
    logging.CRITICAL: LogLevel.ERROR,
}
logger = logging.getLogger(__name__)

STREAM_HISTORY_CAPACITY = 1024
_PROCESS_GROUP_POLL_INTERVAL_SECONDS = 0.02
_TABLE_CLEANUP_INTERVAL_SECONDS = 600.0
"""How often the operator deletes replaced table files that are due (``ava table cleanup``)."""
DETAIL_PAGE_SIZE = 100
MAX_DETAIL_PAGE_SIZE = 500
_DESCRIPTOR_PAGE_ORDER_FORWARD = 0
_DESCRIPTOR_PAGE_ORDER_NEWEST_FIRST = 1
STRUCTURAL_BASELINE_CAPACITY = 8
SUBSCRIBER_QUEUE_CAPACITY = 256
MAX_RUN_ID_BYTES = 256
MAX_TRANSPORT_PAGE_BYTES = 2 * 1024 * 1024
MAX_AGENT_EVENT_BYTES = 8 * 1024 * 1024
MAX_CLASSIFIER_EVENT_BYTES = 8 * 1024 * 1024
MAX_TRACE_BODY_BYTES = 32 * 1024 * 1024
MAX_NODE_DETAIL_BYTES = 64 * 1024 * 1024
MAX_RUN_LOG_BYTES = 16 * 1024 * 1024
_RELOAD_LOG_DIAGNOSTIC_LIMIT = 5
_RELOAD_LOG_MESSAGE_LIMIT = 500
_RELOAD_LOG_SUMMARY_LIMIT = 2_000
MAX_RUN_LOG_ENTRIES = 100_000
MAX_RUN_DETAIL_BYTES = 128 * 1024 * 1024
MAX_AGENT_DETAIL_DEPTH = 64
_MISSING_WORKFLOW_ID = "\0"
_UNFINISHED_RUN_STATUSES = frozenset(
    {RunStatus.REQUESTING, RunStatus.PENDING, RunStatus.RUNNING, RunStatus.WAITING}
)
# Why a run, and its unfinished steps, failed when a new operator started.
OPERATOR_RESTARTED_REASON = "Operator restarted before the run finished; it was not resumed"


def _restart_end(now: float, started: float | None) -> float:
    """When a run or step cut by a restart ended. A start recorded before 0.20 is a
    monotonic reading, not clock time, so it ends where it started."""
    if started is None:
        return now
    return started if started < CLOCK_TIME_FLOOR else max(now, started)


class InvalidRunIdError(ValueError):
    """Raised when a caller-owned run ID cannot be retained safely."""


class RunAlreadyExistsError(ValueError):
    """Raised when a caller-owned run ID has already been reserved."""


class RunResultNotReadyError(RuntimeError):
    """Raised when result retrieval is attempted before terminal success."""


class RunResultUnavailableError(RuntimeError):
    """Raised when a failed or cancelled run has no workflow result."""


class StructuralBaselineUnavailableError(RuntimeError):
    """Raised when a client must restart structural snapshot synchronization."""


class NoScheduleError(ValueError):
    """Raised when a schedule control targets a workflow that declares no cron."""


class UnknownRerunSourceError(LookupError):
    """A rerun names a source run the operator does not know."""


class RerunStartError(RuntimeError):
    """A rerun's code or input could not be prepared, so no run was recorded."""


RERUN_SOURCE_BEFORE_RENAME = "rerun_source_before_rename"
RERUN_SOURCE_BEFORE_RENAME_MESSAGE = (
    "The source run was stored before Workspace was renamed Directory, so it cannot be "
    "rerun. Start a new run."
)


class RerunSourceBeforeRenameError(ValueError):
    """The source run stored a value with a label from before the Directory rename.

    Same code and message as Delta's 409 ``rerun_source_before_rename``; old
    labels are never translated (ruling i1218-bbf460).
    """

    code = RERUN_SOURCE_BEFORE_RENAME

    def __init__(self) -> None:
        super().__init__(f"{RERUN_SOURCE_BEFORE_RENAME}: {RERUN_SOURCE_BEFORE_RENAME_MESSAGE}")


def stored_before_rename(value: object) -> bool:
    """Whether a stored value carries a pre-rename label: a directory written as kind
    ``workspace`` with a ``local-ws``/``delta-ws`` reference or an upload, or a file
    whose ``ref`` names its directory as ``workspace``. Mirrors Delta's ``ds.rerun``."""
    if isinstance(value, dict):
        if "run_workspace" in value or (
            "workspaces" in value and "value_sha256" in value
        ):  # A saved-output manifest written before the rename.
            return True
        if value.get("kind") == "workspace" and (
            str(value.get("reference", "")).startswith(("delta-ws:", "local-ws:"))
            or "upload" in value
        ):
            return True
        ref = value.get("ref")
        if value.get("kind") == "file" and isinstance(ref, dict) and "workspace" in ref:
            return True
        return any(stored_before_rename(child) for child in value.values())
    return isinstance(value, list) and any(stored_before_rename(child) for child in value)


class _PreparationFailedError(RuntimeError):
    """The coordinator reported that the workflow could not be prepared."""

    def __init__(self, error: str, details: str, code: str = "") -> None:
        super().__init__(f"{error}\n{details}")
        self.error = error
        # A closed code the coordinator names (input_invalid), else empty.
        self.code = code


class _PreparationTimeoutError(TimeoutError):
    """The run's flow file did not load within the operator's prepare timeout."""


class _CoordinatorProtocolError(RuntimeError):
    """A coordinator event does not match the parent-side protocol."""


@dataclass
class _RunHandle:
    process: multiprocessing.Process
    event_queue: Any
    cancel_event: Any
    start_event: Any
    assignment_event: Any
    windows_job: WindowsJob | None
    result_bundle: PendingResultBundle
    publication_event: threading.Event
    drain_thread: threading.Thread | None = None
    preparation_thread: threading.Thread | None = None
    success_quiesced: bool = False
    cancel_writer: Connection | None = None
    controls: RunControls | None = None
    # Events that arrived while waiting for a preparation event, oldest first.
    early_events: list[dict[str, Any]] = field(default_factory=list)
    # The flow's project-relative module file, named when it fails to load.
    module_file: str = ""


@dataclass(frozen=True)
class _RerunStart:
    """What a rerun starts with: the source's values with the caller's on top."""

    input: dict[str, Any] | None
    context: dict[str, Any] | None
    input_files: tuple[StagedInputFile, ...]
    assignment: RerunAssignment


@dataclass(kw_only=True)
class _MachineRunHandle(_RunHandle):
    """State entry lifecycle belongs only to machine coordinators, not ordinary flows."""

    machine_state_entry: InstanceRecord
    state_entry_finished: StateEntryFinished | None = None

    def finished(
        self,
        status: str,
        output: JsonValue = None,
        event: str | None = None,
        error: str | None = None,
    ) -> StateEntryFinished:
        """The end of this coordinator's work: the entry hook, a reaction or the exit hook."""
        record = self.machine_state_entry
        hook = record.hook
        return StateEntryFinished(
            record.run_id,
            record.entry,
            status,
            output,
            event,
            hook.number if hook is not None and hook.hook == "reaction" else None,
            exit=hook is not None and hook.hook == "exit",
            error=error,
        )


@dataclass(frozen=True)
class _RunStart:
    """What a run records once, with its first publication."""

    request: RunRequest
    process: RunProcess | None


@dataclass
class _SummaryReducer:
    """Coordinator-lifetime identities, not structural snapshots or detail.

    Each event changes one dictionary entry and one of five counters. Only the
    fixed counters are persisted: in-flight flows fail on operator restart.
    """

    wait_kinds: dict[str, str] = field(default_factory=dict)
    wait_owners: dict[str, int] = field(default_factory=dict)
    running_nodes: set[str] = field(default_factory=set)
    # Nodes expanded into items: the items carry the step time, not the group.
    groups: set[str] = field(default_factory=set)
    failure_node: str | None = None


@dataclass(frozen=True)
class _PublicationRollback:
    """The operator memory one run publication changes before its write commits."""

    terminal_seal: TerminalSealDescriptor | None
    activity_sequence: int | None
    created_sequence: int | None
    run_revision: int | None
    node_revisions: Mapping[tuple[str, str], int | None]
    trace_descriptors: Mapping[tuple[str, str], TraceDescriptor]

    @classmethod
    def capture(
        cls,
        operator: Operator,
        run: RunState,
        changed_node_ids: Iterable[str],
        trace_node_ids: Iterable[str],
    ) -> _PublicationRollback:
        node_keys = {(run.run_id, node_id) for node_id in (*run.nodes, *changed_node_ids)}
        return cls(
            terminal_seal=run.terminal_seal,
            activity_sequence=operator._run_activity_sequences.get(run.run_id),
            created_sequence=operator._run_created_sequences.get(run.run_id),
            run_revision=operator._run_revisions.get(run.run_id),
            node_revisions={key: operator._node_revisions.get(key) for key in node_keys},
            trace_descriptors={
                (run.run_id, node_id): operator._trace_descriptors[(run.run_id, node_id)]
                for node_id in trace_node_ids
            },
        )

    def restore(self, operator: Operator, run: RunState) -> None:
        run.terminal_seal = self.terminal_seal
        _restore_entry(operator._run_activity_sequences, run.run_id, self.activity_sequence)
        _restore_entry(operator._run_created_sequences, run.run_id, self.created_sequence)
        _restore_entry(operator._run_revisions, run.run_id, self.run_revision)
        for key, revision in self.node_revisions.items():
            _restore_entry(operator._node_revisions, key, revision)
        operator._trace_descriptors.update(self.trace_descriptors)


def _is_within(path: Path, roots: tuple[Path, ...]) -> bool:
    return any(path == root or path.is_relative_to(root) for root in roots)


def _restore_entry[K](entries: dict[K, int], key: K, value: int | None) -> None:
    if value is None:
        entries.pop(key, None)
    else:
        entries[key] = value


@dataclass(frozen=True)
class _ProcessGroupTeardown:
    quiesced: bool
    natural_exitcode: int | None = None

    def __bool__(self) -> bool:
        return self.quiesced


@dataclass(frozen=True)
class _RunNotifications:
    sequence: int
    run_callbacks: tuple[tuple[Callable[[RunState], None], RunState], ...]
    log_callbacks: tuple[tuple[Callable[[LogEntry], None], LogEntry], ...]
    detail_callbacks: tuple[tuple[Callable[[DetailUpdate], None], DetailUpdate], ...]
    update_subscribers: tuple[tuple[queue.Queue, tuple[OperatorUpdateEnvelope, ...]], ...]
    ready: threading.Event
    delivered: threading.Event


@dataclass(frozen=True)
class _AgentEvidenceMutation:
    entry: LogEntry
    agent_event: AgentEvent | None = None
    finalized_trace: bytes | None = None
    # The finished invocation reported usage, now added to its run's cost.
    cost_changed: bool = False


@dataclass(frozen=True)
class _ClassifierInvocationLifecycle:
    node_id: str
    invocation_index: int
    started_at: float
    declaration_digest: bytes
    terminal: bool


@dataclass(frozen=True)
class _TraceWrite:
    """One step's trace descriptor as published, with a new body or the one it keeps."""

    node_id: str
    descriptor: TraceDescriptor
    error: str | None
    body: bytes | None
    carried_from: int | None


@dataclass(frozen=True)
class _DetailWrites:
    """The details one publication announces, stored with it in one transaction."""

    log: SequencedLogEntry | None
    saved_output: SavedOutputRecord | None
    reused_output: ReusedOutputRecord | None
    agent_events: Mapping[str, AgentEvent]
    classifier_events: Mapping[str, ClassifierEvent]
    traces: tuple[_TraceWrite, ...]


@dataclass(frozen=True)
class _StructuralBaseline:
    as_of_sequence: int
    summaries: tuple[RunSummary, ...]
    snapshots: Mapping[str, RunSnapshot]
    # By (project, workflow ID), where an empty part means any.
    summary_indexes: Mapping[tuple[str, str], tuple[RunSummary, ...]]


@dataclass(frozen=True)
class _RunDetailCapture:
    run: RunState
    logs: tuple[SequencedLogEntry, ...]
    events: Mapping[str, tuple[AgentEvent, ...]]
    trace_bodies: Mapping[str, bytes]
    trace_errors: Mapping[str, str | None]


def _bound_reload_log_text(text: str) -> str:
    if len(text) <= _RELOAD_LOG_SUMMARY_LIMIT:
        return text
    return text[: _RELOAD_LOG_SUMMARY_LIMIT - 3] + "..."


def _summarize_reload_diagnostics(
    diagnostics: tuple[WorkflowDiscoveryDiagnostic, ...],
) -> str:
    summaries = [
        f"{diagnostic.kind} {diagnostic.path}: {diagnostic.message[:_RELOAD_LOG_MESSAGE_LIMIT]}"
        for diagnostic in diagnostics[:_RELOAD_LOG_DIAGNOSTIC_LIMIT]
    ]
    omitted = len(diagnostics) - len(summaries)
    if omitted:
        summaries.append(f"{omitted} additional diagnostic(s)")
    return _bound_reload_log_text("; ".join(summaries))


def _connections_folder(root: ConfiguredRoot) -> Path:
    """The project folder a provider is asked for."""
    try:
        return project_folder(root)
    except ValueError:
        # The project file was broken after the scan. A provider that reads it says so.
        return root.path


class Operator:
    """Discover workflows and coordinate each local run in a spawned process."""

    def __init__(
        self,
        workflow_paths: list[str] | None = None,
        watch: bool = True,
        schedule: bool = True,
        *,
        state_db: StateDbPath,
        schedules_enabled: bool = False,
        prepare_timeout: float = DEFAULT_PREPARE_TIMEOUT,
        discovery_timeout: float = DEFAULT_DISCOVERY_TIMEOUT,
        cancel_grace: float = DEFAULT_CANCEL_GRACE_SECONDS,
        stream_history_capacity: int = STREAM_HISTORY_CAPACITY,
        webhook_port: int = DEFAULT_WEBHOOK_PORT,
        allow_hosts: Iterable[str] = (),
        login_port: int = DEFAULT_LOGIN_PORT,
        structural_baseline_capacity: int = STRUCTURAL_BASELINE_CAPACITY,
        subscriber_queue_capacity: int = SUBSCRIBER_QUEUE_CAPACITY,
        max_agent_event_bytes: int = MAX_AGENT_EVENT_BYTES,
        max_trace_body_bytes: int = MAX_TRACE_BODY_BYTES,
        max_node_detail_bytes: int = MAX_NODE_DETAIL_BYTES,
        max_run_log_bytes: int = MAX_RUN_LOG_BYTES,
        max_run_log_entries: int = MAX_RUN_LOG_ENTRIES,
        max_run_detail_bytes: int = MAX_RUN_DETAIL_BYTES,
        machine_dev: bool = False,
        follow_up_backoff_seconds: float = 60.0,
        started_in: str | None = None,
    ) -> None:
        """Create an operator with local execution in spawned coordinators.

        ``started_in`` names the project folder that supplied ``workflow_paths``, if one did.

        ``state_db`` is the SQLite state database file, or ``":memory:"`` for a
        throwaway one. The operator opens and locks it before discovery and
        releases it when it closes, so a second operator on the same file fails
        here with ``StateStoreLockedError``. Runs, their steps and the update
        sequence are stored there and read back at startup. Runs a previous
        operator left unfinished are never resumed: their recorded process group
        is stopped, then they and their unfinished steps are marked failed with
        ``OPERATOR_RESTARTED_REASON``.

        Discovered cron schedules start disabled; ``schedules_enabled`` starts
        them all enabled instead, for this process. Enable and disable choices and
        schedule input are kept in ``state_db`` and apply again after a restart.

        ``allow_hosts`` are the host names, besides loopback ones, that a webhook
        request may name, such as a tunnel's public name.

        ``follow_up_backoff_seconds`` (dev loop only) is the wait before the first
        automatic follow-up of a refresh with failed streaming units; it doubles.
        """
        self._machine_dev = machine_dev
        # Read once: every receipt of this operator names the same owner.
        self._principal_name = operator_identity()
        if not 0 <= webhook_port <= 65535:
            raise ValueError("Webhook port must be between 0 and 65535")
        if cancel_grace < 0:
            raise ValueError("Cancellation grace must be non-negative")
        if stream_history_capacity <= 0:
            raise ValueError("Stream history capacity must be positive")
        if structural_baseline_capacity <= 0:
            raise ValueError("Structural baseline capacity must be positive")
        if subscriber_queue_capacity <= 0:
            raise ValueError("Subscriber queue capacity must be positive")
        if isinstance(max_run_log_entries, bool) or not isinstance(max_run_log_entries, int):
            raise TypeError("Run log entry limit must be an integer")
        if max_run_log_entries <= 0:
            raise ValueError("Run log entry limit must be positive")
        detail_limits = {
            "Agent event": max_agent_event_bytes,
            "Trace body": max_trace_body_bytes,
            "Node detail": max_node_detail_bytes,
            "Run log": max_run_log_bytes,
            "Run detail": max_run_detail_bytes,
        }
        for label, limit in detail_limits.items():
            if isinstance(limit, bool) or not isinstance(limit, int):
                raise TypeError(f"{label} byte limit must be an integer")
            if limit <= 0:
                raise ValueError(f"{label} byte limit must be positive")
        if max_node_detail_bytes < max(max_agent_event_bytes, max_trace_body_bytes):
            raise ValueError("Node detail byte limit must contain the largest detail body")
        if max_run_detail_bytes < max(max_node_detail_bytes, max_run_log_bytes):
            raise ValueError("Run detail byte limit must contain node detail and logs")
        self._max_agent_event_bytes = max_agent_event_bytes
        self._max_trace_body_bytes = max_trace_body_bytes
        self._max_node_detail_bytes = max_node_detail_bytes
        self._max_run_log_bytes = max_run_log_bytes
        self._max_run_log_entries = max_run_log_entries
        self._max_run_detail_bytes = max_run_detail_bytes
        self._cancel_grace = cancel_grace
        self._prepare_timeout = prepare_timeout
        self._registry = WorkflowRegistry(discovery_timeout=discovery_timeout)
        self._workflow_paths = workflow_paths or []
        self._started_in = started_in
        self._webhooks = WebhookServer(
            self, webhook_port, RequestHosts(allow_hosts, requests="webhook requests")
        )
        if not 0 < login_port <= 65535:
            raise ValueError("login_port must be between 1 and 65535")
        self._logins = IntegrationLogins(login_port, self._store_login)
        self._catalog_logins: dict[str, tuple[IntegrationProvider, str]] = {}
        self._catalog_logins_lock = threading.Lock()
        self.cloud_account = CloudAccountSlot()
        # One refresh at a time per account: a service may replace the refresh
        # token on use, so two refreshes with the same one would lose the login.
        self._account_refresh_locks: dict[str, threading.Lock] = {}
        self._webhook_routes = {}
        self._state_store = OperatorStateStore.open(state_db)
        result_store: ResultStore | None = None
        # Until the startup block below takes over cleanup through close(), any
        # failure must release the state database lock itself.
        try:
            initial_view = None
            if self._workflow_paths:
                initial_view = self._registry.scan(self._workflow_paths, validate=routes_for)
            if initial_view is not None:
                # Existing machines must remain inspectable when their source no
                # longer imports. Keep diagnostics visible; unrelated discovery
                # failures retain the normal strict startup contract.
                with self._state_store.transaction() as connection:
                    machines = MachinesTable.all(connection)
                roots = self._registry.configured_roots
                repairable_paths = set()
                for record in machines:
                    if record.run_status in TERMINAL_RUN_STATUSES:
                        continue
                    relative_file = record.machine.rsplit("::", 1)[0]
                    for root in roots:
                        if relative_file.startswith(root.id_prefix):
                            repairable_paths.add(
                                (
                                    root.path / relative_file.removeprefix(root.id_prefix)
                                ).resolve()
                            )
                raise_for_discovery_diagnostics(
                    tuple(
                        item
                        for item in initial_view.diagnostics
                        if not (
                            item.kind in {"import_error", "build_error"}
                            and Path(item.path).resolve() in repairable_paths
                        )
                    )
                )
            self._subscriber_queue_capacity = subscriber_queue_capacity
            self._mp = multiprocessing.get_context("spawn")
            self._runs: dict[str, RunState] = {}
            self._run_created_sequences: dict[str, int] = {}
            # (created sequence, run ID) of every stored run, oldest first. A new run's
            # sequence is above all others, so appending keeps the order.
            self._run_positions: list[tuple[int, str]] = []
            self._run_revisions: dict[str, int] = {}
            self._run_activity_sequences: dict[str, int] = {}
            self._node_revisions: dict[tuple[str, str], int] = {}
            # Logs, agent and classifier events, trace bodies and evaluations live in
            # the state database; memory keeps each run's and step's last sequence,
            # byte counts and current trace descriptor, loaded from it at startup.
            self._last_log_sequences: dict[str, int] = {}
            self._last_agent_event_sequences: dict[tuple[str, str], int] = {}
            self._last_classifier_event_sequences: dict[tuple[str, str], int] = {}
            self._trace_descriptors: dict[tuple[str, str], TraceDescriptor] = {}
            self._trace_errors: dict[tuple[str, str], str | None] = {}
            # Protocol checks for evidence a run's coordinator may still send. They
            # are released when its event drain ends: a finished run, or one loaded
            # at startup, never accepts evidence again.
            self._classifier_invocations: dict[
                str, dict[str, _ClassifierInvocationLifecycle]
            ] = {}
            self._agent_invocation_sequences: dict[tuple[str, str, str], int] = {}
            # Each invocation's runtime, fixed by its first evidence, and the digest of
            # its final body, so a replayed final trace can be told from a different one.
            self._agent_invocation_runtimes: dict[tuple[str, str, str], str] = {}
            self._agent_finished_invocations: dict[tuple[str, str, str], bytes] = {}
            self._run_log_bytes: dict[str, int] = {}
            self._run_detail_bytes: dict[str, int] = {}
            self._node_detail_bytes: dict[tuple[str, str], int] = {}
            self._active_runs: dict[str, _RunHandle] = {}
            self._summary_reducers: dict[str, _SummaryReducer] = {}
            self._wait_controls: dict[str, RunControls] = {}
            self._run_callbacks: list[Callable[[RunState], None]] = []
            self._log_callbacks: list[Callable[[LogEntry], None]] = []
            self._detail_callbacks: list[Callable[[DetailUpdate], None]] = []
            self._update_subscribers: list[queue.Queue] = []
            self._operator_instance_id = uuid4().hex
            # Loaded from the state database below, so they never go backwards.
            self._sequence = 0
            self._catalog_sequence = 0
            self._instance_first_sequence = 0
            self._stream_history: deque[OperatorUpdate] = deque(maxlen=stream_history_capacity)
            self._structural_baseline_capacity = structural_baseline_capacity
            self._structural_baselines: OrderedDict[int, _StructuralBaseline] = OrderedDict()
            self._lock = threading.RLock()
            self._evaluation_workers = EvaluationWorkers(self._complete_evaluation)
            self._watcher_stop = threading.Event()
            self._watcher_ready = threading.Event()
            self._table_cleanup_stop = threading.Event()
            self._table_cleanup_thread: threading.Thread | None = None
            self._watcher_thread: threading.Thread | None = None
            self._fatal_error: Exception | None = None
            self._fatal_error_ready = threading.Event()
            # Set at close so result loads still reading a bundle stop early.
            self._result_load_stop = threading.Event()
            self._closed = False
            result_store = ResultStore(self._state_store)
            self._result_store = result_store
            report_result_index(result_store)
            self._input_files = self._open_input_file_staging()
            self._workspace_root = open_workspace_root(self._state_store.path)
            self._step_outputs = StepOutputStore(self._state_store)
            self._frame_lake = FrameLake(self._state_store.path)
            self._tables = LocalTableCatalog(self._frame_lake.root)
            self._dataflows = DataflowRefreshes(
                self._state_store,
                self._start_refresh,
                self._tables.release_holds,
                self._refresh_left_pending,
                self._tables.failed_attempts,
                follow_up_backoff_seconds,
            )
            self._notification_stop_enqueued = False
            self._notification_shutdown_thread: threading.Thread | None = None
            self._notification_queue: queue.Queue[_RunNotifications | None] = queue.Queue()
            self._notification_thread: threading.Thread | None = None
            self._place_stored_flows()
            interrupted_runs = self._load_runs()
            # Before webhooks, the watcher or the scheduler can start a run whose
            # own evaluations would otherwise look like leftovers.
            self._fail_pending_evaluations()

            from .scheduler import Scheduler

            self._schedule_input_files = ScheduleInputFileFolder.for_store(self._state_store)
            try:
                self._scheduler = Scheduler(
                    self,
                    state=ScheduleState(
                        self._state_store,
                        self._schedule_input_files,
                        self._registry.project_of,
                    ),
                    enabled_by_default=schedules_enabled,
                )
            except BaseException:
                self._schedule_input_files.close()
                raise
        except BaseException as failure:
            if result_store is not None:
                try:
                    result_store.close()
                except Exception as exc:
                    failure.add_note(f"Operator result store close also failed: {exc}")
            try:
                self._state_store.close()
            except Exception as exc:
                failure.add_note(f"Operator state store close also failed: {exc}")
            raise
        try:
            self._scheduler.reconcile(self._registry.descriptors())
            self._index_dataflow_inputs()
            if initial_view is not None:
                self._reconcile_webhooks(initial_view.by_id.values())
            self._start_notification_dispatcher()
            self._fail_interrupted_runs(interrupted_runs)
            self._tables.reap_uploads()
            self._start_table_cleanup()
            self._machine_host = MachineHost(self)
            with self._state_store.transaction() as connection:
                parked = RunCallsTable.parents(connection)
            for parent in parked:
                run = self._runs[parent]
                if run.status not in _UNFINISHED_RUN_STATUSES:
                    continue
                with self._state_store.transaction() as connection:
                    request = RunsTable.read_request(connection, parent)
                    machine = MachinesTable.load(connection, parent)
                self.start_run(
                    run.workflow_id,
                    run_id=parent,
                    input=request.input,
                    context=request.context,
                    _resume=True,
                    _machine_state_entry=machine,
                )
            self._dataflows.repair(
                lambda run_id: (
                    run_id not in self._runs
                    or self._runs[run_id].status in TERMINAL_RUN_STATUSES
                )
            )
            self._drain_dataflow_triggers()  # commits that landed while it was stopped
            if watch and initial_view is not None:
                self._start_watcher()
            if schedule and initial_view is not None:
                self._scheduler.start()
        except BaseException as failure:
            with shutdown_cleanup():
                try:
                    self.close()
                except Exception as exc:
                    failure.add_note(f"Operator shutdown also failed: {exc}")
                raise

    def _open_input_file_staging(self) -> InputFileStaging:
        # Files a run used stay next to the state database, so they outlive the
        # operator with the run that used them; a throwaway database gets a
        # throwaway staging folder.
        if self._state_store.path is None:
            return InputFileStaging()
        root = self._state_store.path.parent / INPUT_FILE_FOLDER_NAME
        root.mkdir(mode=0o700, exist_ok=True)
        return InputFileStaging(root, keep_used_files=True)

    def _place_stored_flows(self) -> None:
        """Match runs and schedules an earlier start stored with the flows of this scan.

        Rows stored before they had a project get one; a flow this scan cannot place
        keeps none and is looked for at the next start. A schedule whose flow has a new
        ID moves to it.
        """
        path = self._state_store.path
        roots = self._registry.configured_roots
        if path is None or not roots:
            return
        # The folder the default database belongs to; another place says nothing.
        default = path.parts[-len(DEFAULT_STATE_DB.parts) :] == DEFAULT_STATE_DB.parts
        launch_folder = path.parents[len(DEFAULT_STATE_DB.parts) - 1] if default else None
        with self._state_store.transaction() as connection:
            for workflow_id in flows_without_project(connection):
                project = stored_flow_project(
                    workflow_id, roots, self._workflow_paths, launch_folder
                )
                if project:
                    assign_project(connection, workflow_id, project)
            move_stored_schedules(
                connection,
                self._registry.view.by_id,
                roots,
                self._workflow_paths,
                launch_folder,
            )

    def _load_runs(self) -> tuple[tuple[str, RunProcess | None], ...]:
        """Restore stored runs and sequences; return the runs left unfinished."""
        with self._state_store.transaction() as connection:
            metadata = OperatorMetadataTable.read(connection)
            loaded_runs = RunsTable.load_all(connection)
            parents, child_counts = RunCallsTable.family(connection)
            details = load_run_detail_totals(connection)
        self._state_db_created_at = metadata.created_at
        # The catalog of this instance is the one discovery just built, as of now.
        self._sequence = metadata.update_sequence
        self._catalog_sequence = metadata.update_sequence
        self._instance_first_sequence = metadata.update_sequence
        interrupted = []
        for loaded in loaded_runs:
            stored = loaded.stored
            run = stored.run
            run.parent_run_id = parents.get(run.run_id)
            run.child_run_count = child_counts.get(run.run_id, 0)
            self._runs[run.run_id] = run
            self._run_created_sequences[run.run_id] = stored.created_sequence
            self._run_positions.append((stored.created_sequence, run.run_id))
            self._run_revisions[run.run_id] = stored.revision
            self._run_activity_sequences[run.run_id] = stored.activity_sequence
            for node_id, revision in stored.node_revisions.items():
                self._node_revisions[(run.run_id, node_id)] = revision
            if run.status in _UNFINISHED_RUN_STATUSES:
                interrupted.append((run.run_id, loaded.process))
        self._last_log_sequences.update(details.last_log_sequences)
        self._run_log_bytes.update(details.run_log_bytes)
        self._last_agent_event_sequences.update(details.last_agent_event_sequences)
        self._last_classifier_event_sequences.update(details.last_classifier_event_sequences)
        self._node_detail_bytes.update(details.node_detail_bytes)
        self._run_detail_bytes.update(details.run_detail_bytes)
        for trace in details.traces:
            self._trace_descriptors[(trace.run_id, trace.node_id)] = trace.descriptor
            self._trace_errors[(trace.run_id, trace.node_id)] = trace.error
        return tuple(interrupted)

    def _fail_interrupted_runs(
        self, interrupted: tuple[tuple[str, RunProcess | None], ...]
    ) -> None:
        """Stop and fail the runs a previous operator left unfinished.

        They are never resumed. Each run's recorded process group is stopped
        first, so a run shown as failed cannot still be running.
        """
        for run_id, process in interrupted:
            if process is not None and stop_run_process(process, grace=self._cancel_grace):
                logger.warning(
                    "Stopped process group %d of run %s left by a previous operator",
                    process.process_group,
                    run_id,
                )
            with self._lock:
                run = self._runs[run_id]
                with self._state_store.transaction() as connection:
                    machine = MachinesTable.load(connection, run_id)
                with self._state_store.transaction() as connection:
                    parked = run_id in RunCallsTable.parents(connection)
                if machine is not None or parked:
                    continue
                run.status = RunStatus.FAILED
                now = time.time()
                run.ended_at = _restart_end(now, run.started_at)
                changed_node_ids = []
                trace_node_ids = []
                for node in run.nodes.values():
                    if node.status in (NodeStatus.PENDING, NodeStatus.RUNNING):
                        node.status = NodeStatus.FAILED
                        node.ended_at = _restart_end(now, node.started_at)
                        node.error = OPERATOR_RESTARTED_REASON
                        changed_node_ids.append(node.node_id)
                        # An agent trace that was still being recorded ends with the run.
                        key = (run_id, node.node_id)
                        descriptor = self._trace_descriptors.get(key)
                        if descriptor is not None and descriptor.status == "in_progress":
                            self._trace_descriptors[key] = replace(descriptor, status="error")
                            self._trace_errors[key] = OPERATOR_RESTARTED_REASON
                            trace_node_ids.append(node.node_id)
                notifications = self._publish_run_locked(
                    run,
                    changed_node_ids=tuple(changed_node_ids),
                    trace_node_ids=tuple(trace_node_ids),
                    terminal_reason=OPERATOR_RESTARTED_REASON,
                )
            self._wait_for_notifications(notifications)

    def _fail_pending_evaluations(self) -> None:
        """Fail the evaluations a previous operator left pending.

        Their workers ended with that operator, so no result can arrive for them.
        """
        with self._lock, self._state_store.transaction() as connection:
            for record in RunEvaluationsTable.list_pending(connection):
                RunEvaluationsTable.replace(
                    connection,
                    EvaluationRecord(
                        evaluation_id=record.evaluation_id,
                        run_id=record.run_id,
                        node_id=record.node_id,
                        status="failed",
                        created_at=record.created_at,
                        ended_at=max(record.created_at, time.time()),
                        error=OPERATOR_RESTARTED_REASON,
                    ),
                )

    @property
    def operator_instance_id(self) -> str:
        return self._operator_instance_id

    @property
    def instance_first_sequence(self) -> int:
        """The sequence this operator started from; it publishes only later ones."""
        return self._instance_first_sequence

    @property
    def current_sequence(self) -> int:
        with self._lock:
            return self._sequence

    @property
    def fatal_error(self) -> Exception | None:
        """Return the terminal watcher failure, if discovery can no longer continue."""
        with self._lock:
            return self._fatal_error

    def wait_for_failure(self, timeout: float | None = None) -> Exception | None:
        """Wait for a fatal operator failure without consuming it."""
        self._fatal_error_ready.wait(timeout)
        return self.fatal_error

    def update_history_bounds(self) -> tuple[int, int]:
        """Return the retained lifecycle update interval for V2 cursor validation."""
        with self._lock:
            return self._history_bounds_locked()

    def retained_structural_floor(self) -> int:
        """Return the oldest structural baseline that can still be continued."""
        with self._lock:
            self._materialize_structural_baseline_locked()
            return next(iter(self._structural_baselines), self._sequence)

    def has_retained_structural_baseline(self, as_of_sequence: int) -> bool:
        """Whether one V2 structural continuation still has its exact baseline."""
        with self._lock:
            return as_of_sequence in self._structural_baselines

    def get_catalog(self) -> CatalogSnapshot:
        """Return one complete, revisioned current-workflow catalog."""
        with self._lock:
            return self._catalog_snapshot(self._registry.view, self._catalog_sequence)

    def _catalog_snapshot(self, view: CatalogView, as_of_sequence: int) -> CatalogSnapshot:
        # get_catalog() and _publish_catalog() call this while self._lock is held.
        # Own registry projections before adding dynamic schedule/webhook state.
        workflows = deepcopy(self._registry.list_workflows(view))
        for info in workflows:
            route = next(
                (
                    item
                    for item in self._webhook_routes.values()
                    if item.workflow_id == info.workflow_id
                ),
                None,
            )
            if route is not None:
                info.webhook_path = route.path
                info.webhook_url = self._webhooks.url_for(route.path)
                info.webhook_active = self._webhooks.active
            if info.cron:
                info.schedule_enabled = self._scheduler.is_enabled(info.workflow_id)
                info.schedule_input = self._scheduler.input_for(info.workflow_id)
                nxt = (
                    self._scheduler.next_run_time(info.cron) if info.schedule_enabled else None
                )
                info.next_run_at = nxt.timestamp() if nxt else None
                info.last_run_at = self._scheduler.last_triggered(info.workflow_id)
        return CatalogSnapshot(
            revision=view.revision,
            operator_instance_id=self._operator_instance_id,
            as_of_sequence=as_of_sequence,
            workflows=tuple(workflows),
            scan_targets=view.scan_targets,
            diagnostics=view.diagnostics,
            started_in=self._started_in,
        )

    def list_workflows(self) -> list[WorkflowInfo]:
        return list(self.get_catalog().workflows)

    def list_diagnostics(self):
        return list(self.get_catalog().diagnostics)

    def resolve_workflow_id(self, selector: str, project: str = "") -> str:
        """The ID of the flow a selector names, among one project's flows when given."""
        return self._registry.resolve(selector, project).workflow_id

    def list_runs(self, workflow_selector: str) -> list[RunState]:
        with self._lock:
            captures = [self._capture_run_detail_locked(run) for run in self._runs.values()]
        runs = [_materialize_run_detail(capture) for capture in captures]
        return self._matching_runs(runs, workflow_selector)

    def list_evaluations(self, run_id: str, node_id: str = "") -> list[EvaluationRecord]:
        """Return owned execution records independently of structural run lifecycle."""
        with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                raise KeyError(run_id)
            if node_id and node_id not in run.nodes:
                raise KeyError(node_id)
            with self._state_store.transaction() as connection:
                return list(RunEvaluationsTable.list_run(connection, run_id, node_id))

    def _submit_evaluation(self, run_id: str, node_id: str, request: EvaluationRequest) -> None:
        with self._lock:
            run = self._runs[run_id]
            if node_id not in run.nodes:
                raise _CoordinatorProtocolError("Evaluation references an unpublished node")
            with self._state_store.transaction() as connection:
                if (
                    RunEvaluationsTable.get(connection, run_id, request.evaluation_id)
                    is not None
                ):
                    raise _CoordinatorProtocolError("Duplicate evaluation submission")
                RunEvaluationsTable.insert(
                    connection,
                    EvaluationRecord(
                        evaluation_id=request.evaluation_id,
                        run_id=run_id,
                        node_id=node_id,
                        status="pending",
                        created_at=request.created_at,
                    ),
                )
        if request.error is not None:
            self._complete_evaluation(
                run_id, request.evaluation_id, EvaluationOutcome(error=request.error)
            )
            return
        try:
            self._evaluation_workers.submit(run_id, request)
        except Exception as error:
            self._complete_evaluation(
                run_id,
                request.evaluation_id,
                EvaluationOutcome(
                    error=f"Evaluation submission failed: {type(error).__name__}: {error}"
                ),
            )

    def _complete_evaluation(
        self, run_id: str, evaluation_id: str, outcome: EvaluationOutcome
    ) -> None:
        # This is deliberately not _apply_event / _publish_run_locked: a late
        # evaluation must not reopen a coordinator channel or advance lifecycle.
        with self._lock, self._state_store.transaction() as connection:
            previous = RunEvaluationsTable.get(connection, run_id, evaluation_id)
            if previous is None:
                raise KeyError(evaluation_id)
            RunEvaluationsTable.replace(
                connection,
                EvaluationRecord(
                    evaluation_id=evaluation_id,
                    run_id=run_id,
                    node_id=previous.node_id,
                    status="completed" if outcome.result is not None else "failed",
                    created_at=previous.created_at,
                    ended_at=max(previous.created_at, time.time()),
                    result=outcome.result,
                    error=outcome.error,
                ),
            )

    def get_run(self, run_id: str) -> RunState | None:
        with self._lock:
            run = self._runs.get(run_id)
            capture = self._capture_run_detail_locked(run) if run is not None else None
        return _materialize_run_detail(capture) if capture is not None else None

    def get_run_summary(self, run_id: str) -> tuple[RunSummary, int]:
        """Capture one list-safe row and its watch cut under the publication lock."""
        with self._lock:
            return self._run_summary_locked(self._runs[run_id]), self._sequence

    def capture_run_summaries(self, workflow_selector: str = "") -> tuple[RunSummary, ...]:
        """Share one immutable summary index with an independently bounded reader.

        The reader owns its lifetime; structural synchronization traffic must not
        evict an interactive traversal. No node snapshots or detail bodies escape.
        """
        with self._lock:
            baseline = self._materialize_structural_baseline_locked()
            workflow_id = self._resolve_summary_workflow_id(
                baseline.summaries, workflow_selector, ""
            )
            return baseline.summary_indexes.get(("", workflow_id), ())

    def list_run_summaries(
        self,
        workflow_selector: str = "",
        *,
        project: str = "",
        status: str | None = None,
        page_size: int = 0,
        page_token: str = "",
    ) -> RunSummaryPage:
        """Return one page from an immutable retained structural baseline.

        ``status`` keeps the runs with that human status; ``None`` keeps every run.
        """
        size = _bounded_page_size(page_size)
        _validate_human_status(status)
        with self._lock:
            if page_token:
                token = _decode_page_token(page_token)
                if token["operator_instance_id"] != self._operator_instance_id:
                    raise StructuralBaselineUnavailableError(
                        "Operator instance changed; restart snapshot synchronization"
                    )
                if token["workflow_selector"] != workflow_selector:
                    raise ValueError("Page token workflow selector does not match request")
                if token["project"] != project:
                    raise ValueError("Page token project does not match request")
                if token["status"] != (status or ""):
                    raise ValueError("Page token status does not match request")
                baseline = self._retained_structural_baseline_locked(token["as_of_sequence"])
                resolved_workflow_id = token["resolved_workflow_id"]
                cursor_sequence = token["created_sequence"]
                cursor_run_id = token["run_id"]
            else:
                baseline = self._materialize_structural_baseline_locked()
                resolved_workflow_id = self._resolve_summary_workflow_id(
                    baseline.summary_indexes.get((project, ""), ()),
                    workflow_selector,
                    project,
                )
                cursor_sequence = None
                cursor_run_id = ""

            summaries = baseline.summary_indexes.get((project, resolved_workflow_id), ())
            start = 0
            if cursor_sequence is not None:
                start = bisect_right(
                    summaries,
                    (-cursor_sequence, cursor_run_id),
                    key=lambda item: (-item.created_sequence, item.run_id),
                )
            # Reads on from the page's start only, so a whole filtered list costs one pass.
            matching = (
                summaries[index]
                for index in range(start, len(summaries))
                if status is None or summaries[index].human_status == status
            )
            candidates = tuple(islice(matching, size + 1))
            selected = _take_bounded_summaries(candidates, size)
            next_page_token = ""
            if len(selected) < len(candidates):
                last = selected[-1]
                next_page_token = _encode_page_token(
                    operator_instance_id=self._operator_instance_id,
                    as_of_sequence=baseline.as_of_sequence,
                    project=project,
                    status=status or "",
                    workflow_selector=workflow_selector,
                    resolved_workflow_id=resolved_workflow_id,
                    created_sequence=last.created_sequence,
                    run_id=last.run_id,
                )
            return RunSummaryPage(
                operator_instance_id=self._operator_instance_id,
                as_of_sequence=baseline.as_of_sequence,
                runs=tuple(selected),
                next_page_token=next_page_token,
            )

    def list_run_summaries_by_position(
        self,
        workflow_selector: str = "",
        *,
        project: str = "",
        status: str | None = None,
        page_size: int = 0,
        page_token: str = "",
    ) -> RunSummaryPage:
        """Return the newest runs, or those created before the token's run, as they are now.

        The token names a stored position, not this instance or a snapshot, so it also
        works after a restart. Only the page's runs are summarized.
        """
        size = _bounded_page_size(page_size)
        _validate_human_status(status)
        with self._lock:
            if page_token:
                token = _RunPositionToken.decode(page_token)
                if (token.workflow_selector, token.project, token.status) != (
                    workflow_selector,
                    project,
                    status,
                ):
                    raise ValueError(
                        "Page token does not match the request's workflow selector, "
                        "project and status"
                    )
                if token.state_db_created_at != self._state_db_created_at:
                    raise ValueError("Page token is from another state database")
                workflow_id = token.workflow_id
                end = bisect_left(self._run_positions, (token.created_sequence, token.run_id))
            else:
                workflow_id = workflow_selector and self._resolve_summary_workflow_id(
                    tuple(
                        run
                        for run in self._runs.values()
                        if not project or run.project == project
                    ),
                    workflow_selector,
                    project,
                )
                end = len(self._run_positions)
            older = (
                self._runs[self._run_positions[index][1]] for index in range(end - 1, -1, -1)
            )
            candidates = tuple(
                self._run_summary_locked(run)
                for run in islice(
                    (
                        run
                        for run in older
                        if (not project or run.project == project)
                        and workflow_id in ("", run.workflow_id or run.flow_name)
                        and (status is None or run.human_status == status)
                    ),
                    size + 1,
                )
            )
            selected = _take_bounded_summaries(candidates, size)
            next_page_token = ""
            if len(selected) < len(candidates):
                next_page_token = _RunPositionToken(
                    state_db_created_at=self._state_db_created_at,
                    workflow_selector=workflow_selector,
                    workflow_id=workflow_id,
                    project=project,
                    status=status,
                    created_sequence=selected[-1].created_sequence,
                    run_id=selected[-1].run_id,
                ).encode()
            return RunSummaryPage(
                operator_instance_id=self._operator_instance_id,
                as_of_sequence=self._sequence,
                runs=tuple(selected),
                next_page_token=next_page_token,
            )

    def get_run_snapshot(
        self,
        run_id: str,
        *,
        operator_instance_id: str,
        as_of_sequence: int,
    ) -> RunSnapshot | None:
        """Return one run from an exact retained structural baseline."""
        with self._lock:
            if operator_instance_id != self._operator_instance_id:
                raise StructuralBaselineUnavailableError(
                    "Operator instance changed; restart snapshot synchronization"
                )
            baseline = self._retained_structural_baseline_locked(as_of_sequence)
            return baseline.snapshots.get(run_id)

    def get_latest_run_snapshot(
        self,
        run_id: str,
        *,
        operator_instance_id: str,
    ) -> RunSnapshot | None:
        """Return the latest structural run and detail watermarks atomically."""
        with self._lock:
            if operator_instance_id != self._operator_instance_id:
                raise StructuralBaselineUnavailableError(
                    "Operator instance changed; restart snapshot synchronization"
                )
            run = self._runs.get(run_id)
            if run is None:
                return None
            as_of_sequence = self._sequence
            return self._run_snapshot_locked(
                run,
                summary=self._run_summary_locked(run),
                as_of_sequence=as_of_sequence,
            )

    def list_logs(
        self,
        run_id: str = "",
        *,
        page_token: str = "",
        after_sequence: int = 0,
        page_size: int = 0,
        before_sequence: int = 0,
        node_id: str = "",
        order: int = _DESCRIPTOR_PAGE_ORDER_FORWARD,
    ) -> LogPage:
        """Return a byte-bounded page of immutable log body descriptors."""
        size = _bounded_page_size(page_size)
        order = _validated_descriptor_page_order(order)
        after_sequence = _validated_descriptor_cursor(after_sequence, "after_sequence")
        before_sequence = _validated_descriptor_cursor(before_sequence, "before_sequence")
        if order == _DESCRIPTOR_PAGE_ORDER_FORWARD and before_sequence:
            raise ValueError("before_sequence is only valid for newest-first pages")
        if order == _DESCRIPTOR_PAGE_ORDER_NEWEST_FIRST and after_sequence:
            raise ValueError("after_sequence is only valid for forward pages")
        with self._lock:
            token = (
                _decode_transport_token(page_token, "logs")
                if page_token
                else self._current_log_page_token_locked(run_id)
            )
            self._validate_transport_token_locked(token)
            run_id = token["run_id"]
            through_sequence = token["through_sequence"]
            if "cursor" in token:
                if token["order"] != order:
                    raise ValueError("Page order does not match the continuation token")
                if token["node_id"] != node_id:
                    raise ValueError("Log node filter does not match the continuation token")
                requested_cursor = (
                    after_sequence
                    if order == _DESCRIPTOR_PAGE_ORDER_FORWARD
                    else before_sequence
                )
                if requested_cursor and requested_cursor != token["cursor"]:
                    raise ValueError("Page cursor does not match the continuation token")
                cursor = token["cursor"]
            else:
                cursor = (
                    after_sequence
                    if order == _DESCRIPTOR_PAGE_ORDER_FORWARD
                    else before_sequence or through_sequence + 1
                )
            if run_id not in self._runs:
                raise KeyError(run_id)
            newest_first = order == _DESCRIPTOR_PAGE_ORDER_NEWEST_FIRST
            with self._state_store.transaction() as connection:
                candidates = RunLogsTable.page(
                    connection,
                    run_id,
                    after=0 if newest_first else cursor,
                    through=min(cursor - 1, through_sequence)
                    if newest_first
                    else through_sequence,
                    limit=size + 1,
                    node_id=node_id,
                    newest_first=newest_first,
                )
            descriptors = [
                self._log_descriptor_locked(
                    run_id,
                    item,
                    as_of_sequence=token["as_of_sequence"],
                )
                for item in candidates
            ]
            selected = _take_bounded_descriptors(descriptors, size)
            next_page_token = ""
            if selected and len(selected) < len(descriptors):
                next_page_token = _encode_transport_token(
                    **{
                        **token,
                        "node_id": node_id,
                        "order": order,
                        "cursor": selected[-1].sequence,
                    }
                )
            return LogPage(
                operator_instance_id=self._operator_instance_id,
                as_of_sequence=token["as_of_sequence"],
                logs=tuple(selected),
                next_page_token=next_page_token,
            )

    def list_agent_events(
        self,
        run_id: str = "",
        node_id: str = "",
        *,
        page_token: str = "",
        after_event_sequence: int = 0,
        page_size: int = 0,
        before_event_sequence: int = 0,
        order: int = _DESCRIPTOR_PAGE_ORDER_FORWARD,
    ) -> AgentEventPage:
        """Return a byte-bounded page of immutable event body descriptors."""
        size = _bounded_page_size(page_size)
        order = _validated_descriptor_page_order(order)
        after_event_sequence = _validated_descriptor_cursor(
            after_event_sequence, "after_event_sequence"
        )
        before_event_sequence = _validated_descriptor_cursor(
            before_event_sequence, "before_event_sequence"
        )
        if order == _DESCRIPTOR_PAGE_ORDER_FORWARD and before_event_sequence:
            raise ValueError("before_event_sequence is only valid for newest-first pages")
        if order == _DESCRIPTOR_PAGE_ORDER_NEWEST_FIRST and after_event_sequence:
            raise ValueError("after_event_sequence is only valid for forward pages")
        with self._lock:
            token = (
                _decode_transport_token(page_token, "events")
                if page_token
                else self._current_event_page_token_locked(run_id, node_id)
            )
            self._validate_transport_token_locked(token)
            run_id = token["run_id"]
            node_id = token["node_id"]
            through_sequence = token["through_sequence"]
            if "cursor" in token:
                if token["order"] != order:
                    raise ValueError("Page order does not match the continuation token")
                requested_cursor = (
                    after_event_sequence
                    if order == _DESCRIPTOR_PAGE_ORDER_FORWARD
                    else before_event_sequence
                )
                if requested_cursor and requested_cursor != token["cursor"]:
                    raise ValueError("Page cursor does not match the continuation token")
                cursor = token["cursor"]
            else:
                cursor = (
                    after_event_sequence
                    if order == _DESCRIPTOR_PAGE_ORDER_FORWARD
                    else before_event_sequence or through_sequence + 1
                )
            run = self._runs.get(run_id)
            if run is None:
                raise KeyError(run_id)
            if not self._has_node_locked(run_id, run, node_id):
                raise KeyError(node_id)
            newest_first = order == _DESCRIPTOR_PAGE_ORDER_NEWEST_FIRST
            with self._state_store.transaction() as connection:
                candidates = RunAgentEventsTable.page(
                    connection,
                    run_id,
                    node_id,
                    after=0 if newest_first else cursor,
                    through=min(cursor - 1, through_sequence)
                    if newest_first
                    else through_sequence,
                    limit=size + 1,
                    newest_first=newest_first,
                )
            descriptors = [
                self._agent_event_descriptor_locked(
                    run_id,
                    node_id,
                    item,
                    as_of_sequence=token["as_of_sequence"],
                )
                for item in candidates
            ]
            selected = _take_bounded_descriptors(descriptors, size)
            next_page_token = ""
            if selected and len(selected) < len(descriptors):
                next_page_token = _encode_transport_token(
                    **{
                        **token,
                        "order": order,
                        "cursor": selected[-1].event_sequence,
                    }
                )
            return AgentEventPage(
                operator_instance_id=self._operator_instance_id,
                as_of_sequence=token["as_of_sequence"],
                run_id=run_id,
                node_id=node_id,
                events=tuple(selected),
                next_page_token=next_page_token,
            )

    def list_classifier_events(
        self,
        run_id: str = "",
        node_id: str = "",
        *,
        page_token: str = "",
        after_event_sequence: int = 0,
        page_size: int = 0,
        before_event_sequence: int = 0,
        order: int = _DESCRIPTOR_PAGE_ORDER_FORWARD,
    ) -> ClassifierEventPage:
        """Page immutable classifier snapshots independently of agent evidence."""
        size = _bounded_page_size(page_size)
        order = _validated_descriptor_page_order(order)
        after_event_sequence = _validated_descriptor_cursor(
            after_event_sequence, "after_event_sequence"
        )
        before_event_sequence = _validated_descriptor_cursor(
            before_event_sequence, "before_event_sequence"
        )
        if order == _DESCRIPTOR_PAGE_ORDER_FORWARD and before_event_sequence:
            raise ValueError("before_event_sequence is only valid for newest-first pages")
        if order == _DESCRIPTOR_PAGE_ORDER_NEWEST_FIRST and after_event_sequence:
            raise ValueError("after_event_sequence is only valid for forward pages")
        with self._lock:
            token = _decode_transport_token(
                page_token
                or self._classifier_event_page_token_locked(run_id, node_id, self._sequence),
                "classifier-events",
            )
            self._validate_transport_token_locked(token)
            if run_id and run_id != token["run_id"]:
                raise ValueError("Classifier page token run does not match request")
            if node_id and node_id != token["node_id"]:
                raise ValueError("Classifier page token node does not match request")
            run_id = token["run_id"]
            node_id = token["node_id"]
            through_sequence = token["through_sequence"]
            if "cursor" in token:
                if token["order"] != order:
                    raise ValueError("Page order does not match the continuation token")
                requested_cursor = (
                    after_event_sequence
                    if order == _DESCRIPTOR_PAGE_ORDER_FORWARD
                    else before_event_sequence
                )
                if requested_cursor and requested_cursor != token["cursor"]:
                    raise ValueError("Page cursor does not match the continuation token")
                cursor = token["cursor"]
            else:
                cursor = (
                    after_event_sequence
                    if order == _DESCRIPTOR_PAGE_ORDER_FORWARD
                    else before_event_sequence or through_sequence + 1
                )
            if through_sequence > self._last_classifier_event_sequences.get(
                (run_id, node_id), 0
            ):
                raise ValueError("Classifier page token exceeds retained history")
            newest_first = order == _DESCRIPTOR_PAGE_ORDER_NEWEST_FIRST
            with self._state_store.transaction() as connection:
                candidates = RunClassifierEventsTable.page(
                    connection,
                    run_id,
                    node_id,
                    after=0 if newest_first else cursor,
                    through=min(cursor - 1, through_sequence)
                    if newest_first
                    else through_sequence,
                    limit=size + 1,
                    newest_first=newest_first,
                )
            descriptors = [
                self._classifier_event_descriptor_locked(
                    run_id, node_id, item, as_of_sequence=token["as_of_sequence"]
                )
                for item in candidates
            ]
            selected = _take_bounded_descriptors(descriptors, size)
            next_page_token = ""
            if selected and len(selected) < len(descriptors):
                next_page_token = _encode_transport_token(
                    **{**token, "order": order, "cursor": selected[-1].event_sequence}
                )
            return ClassifierEventPage(
                operator_instance_id=self._operator_instance_id,
                as_of_sequence=token["as_of_sequence"],
                run_id=run_id,
                node_id=node_id,
                events=tuple(selected),
                next_page_token=next_page_token,
            )

    def read_detail(self, body_token: str) -> bytes:
        """Resolve one immutable log or event body from an opaque token."""
        token = _decode_transport_token(
            body_token, {"log-body", "event-body", "classifier-event-body"}
        )
        with self._lock:
            self._validate_transport_token_locked(token)
            run_id = token["run_id"]
            sequence = token["sequence"]
            with self._state_store.transaction() as connection:
                if token["kind"] == "log-body":
                    log_item = RunLogsTable.get(connection, run_id, sequence)
                    if log_item is None:
                        raise KeyError(sequence)
                    body = log_item.entry.message
                elif token["kind"] == "classifier-event-body":
                    classifier_event = RunClassifierEventsTable.get(
                        connection, run_id, token["node_id"], sequence
                    )
                    if classifier_event is None:
                        raise KeyError(sequence)
                    if classifier_event.invocation_id != token["invocation_id"]:
                        raise ValueError("Classifier body token invocation does not match")
                    body = classifier_event.event_json
                else:
                    agent_event = RunAgentEventsTable.get(
                        connection, run_id, token["node_id"], sequence
                    )
                    if agent_event is None:
                        raise KeyError(sequence)
                    body = agent_event.event_json
        return body.encode()

    def read_trace(
        self,
        run_id: str,
        node_id: str,
        *,
        operator_instance_id: str,
        revision: int = 0,
    ) -> FinalizedTrace:
        """Read one immutable finalized trace body from the state database."""
        with self._lock:
            if operator_instance_id != self._operator_instance_id:
                raise StructuralBaselineUnavailableError(
                    "Operator instance changed; restart snapshot synchronization"
                )
            run = self._runs.get(run_id)
            if run is None:
                raise KeyError(run_id)
            if not self._has_node_locked(run_id, run, node_id):
                raise KeyError(node_id)
            with self._state_store.transaction() as connection:
                body = RunTracesTable.read_body(connection, run_id, node_id, revision or None)
            if body is None:
                raise KeyError(revision)
            return FinalizedTrace(revision=body.revision, data=body.data)

    def _materialize_structural_baseline_locked(self) -> _StructuralBaseline:
        as_of_sequence = self._sequence
        retained = self._structural_baselines.get(as_of_sequence)
        if retained is not None:
            self._structural_baselines.move_to_end(as_of_sequence)
            return retained

        summaries = []
        snapshots = {}
        summary_indexes: dict[tuple[str, str], list[RunSummary]] = {("", ""): []}
        for run in self._runs.values():
            summary = self._run_summary_locked(run)
            summaries.append(summary)
            workflow_id = summary.workflow_id or summary.flow_name
            for key in {
                (project, selected)
                for project in ("", summary.project)
                for selected in ("", workflow_id)
            }:
                summary_indexes.setdefault(key, []).append(summary)
            snapshots[run.run_id] = self._run_snapshot_locked(
                run,
                summary=summary,
                as_of_sequence=as_of_sequence,
            )
        frozen_indexes = {
            key: tuple(sorted(items, key=lambda item: (-item.created_sequence, item.run_id)))
            for key, items in summary_indexes.items()
        }
        baseline = _StructuralBaseline(
            as_of_sequence=as_of_sequence,
            summaries=frozen_indexes[("", "")],
            snapshots=MappingProxyType(snapshots),
            summary_indexes=MappingProxyType(frozen_indexes),
        )
        self._structural_baselines[as_of_sequence] = baseline
        while len(self._structural_baselines) > self._structural_baseline_capacity:
            self._structural_baselines.popitem(last=False)
        return baseline

    def _retained_structural_baseline_locked(self, as_of_sequence: int) -> _StructuralBaseline:
        try:
            baseline = self._structural_baselines[as_of_sequence]
        except KeyError:
            raise StructuralBaselineUnavailableError(
                f"Structural baseline {as_of_sequence} is unavailable; "
                "restart snapshot synchronization"
            ) from None
        self._structural_baselines.move_to_end(as_of_sequence)
        return baseline

    def _run_snapshot_locked(
        self,
        run: RunState,
        *,
        summary: RunSummary,
        as_of_sequence: int,
    ) -> RunSnapshot:
        classifier_node_ids = {node_id for node_id, _ in run.topology.classifier_metadata_json}
        nodes = tuple(
            NodeSnapshot(
                node_id=node.node_id,
                name=node.name,
                map_parent=node.map_parent,
                map_index=node.map_index,
                label=node.label,
                node_type=node.node_type,
                status=node.status,
                started_at=node.started_at,
                ended_at=node.ended_at,
                running_elapsed_seconds=(
                    node.elapsed if node.status is NodeStatus.RUNNING else None
                ),
                error=node.error,
                step_io=node.step_io,
                reused_from_run_id=node.reused_from_run_id,
                skip_reason=node.skip_reason,
                error_code=node.error_code,
                retry=node.retry,
                trace=self._trace_descriptors.get((run.run_id, node.node_id)),
                revision=self._node_revisions.get(
                    (run.run_id, node.node_id),
                    self._run_created_sequences.get(run.run_id, 0),
                ),
                event_page_token=(
                    self._classifier_event_page_token_locked(
                        run.run_id, node.node_id, as_of_sequence
                    )
                    if node.node_id in classifier_node_ids
                    else self._event_page_token_locked(run.run_id, node.node_id, as_of_sequence)
                ),
            )
            for node in run.nodes.values()
        )
        latest_log_sequence = self._last_log_sequences.get(run.run_id, 0)
        return RunSnapshot(
            operator_instance_id=self._operator_instance_id,
            as_of_sequence=as_of_sequence,
            summary=summary,
            nodes=nodes,
            latest_log_sequence=latest_log_sequence,
            log_page_token=_encode_transport_token(
                kind="logs",
                operator_instance_id=self._operator_instance_id,
                as_of_sequence=as_of_sequence,
                run_id=run.run_id,
                through_sequence=latest_log_sequence,
            ),
            topology=run.topology,
            terminal_seal=run.terminal_seal,
            input=run.input,
            expansions=dict(run.expansions),
        )

    def _current_log_page_token_locked(self, run_id: str) -> dict[str, Any]:
        if run_id not in self._runs:
            raise KeyError(run_id)
        return {
            "v": 1,
            "kind": "logs",
            "operator_instance_id": self._operator_instance_id,
            "as_of_sequence": self._sequence,
            "run_id": run_id,
            "through_sequence": self._last_log_sequences.get(run_id, 0),
        }

    def _current_event_page_token_locked(self, run_id: str, node_id: str) -> dict[str, Any]:
        run = self._runs.get(run_id)
        if run is None:
            raise KeyError(run_id)
        if not self._has_node_locked(run_id, run, node_id):
            raise KeyError(node_id)
        return _decode_transport_token(
            self._event_page_token_locked(run_id, node_id, self._sequence),
            "events",
        )

    def _event_page_token_locked(
        self,
        run_id: str,
        node_id: str,
        as_of_sequence: int,
    ) -> str:
        return _encode_transport_token(
            kind="events",
            operator_instance_id=self._operator_instance_id,
            as_of_sequence=as_of_sequence,
            run_id=run_id,
            node_id=node_id,
            through_sequence=self._last_agent_event_sequences.get((run_id, node_id), 0),
        )

    def _classifier_event_page_token_locked(
        self, run_id: str, node_id: str, as_of_sequence: int, *, live: bool = True
    ) -> str:
        """``live=False``: a stored snapshot's classifier step, no longer in run.nodes."""
        run = self._runs.get(run_id)
        if run is None:
            raise KeyError(run_id)
        if live and (
            node_id not in run.nodes
            or not any(
                declared_node == node_id
                for declared_node, _ in run.topology.classifier_metadata_json
            )
        ):
            raise KeyError(node_id)
        return _encode_transport_token(
            kind="classifier-events",
            operator_instance_id=self._operator_instance_id,
            created_sequence=self._run_created_sequences[run_id],
            as_of_sequence=as_of_sequence,
            run_id=run_id,
            node_id=node_id,
            through_sequence=self._last_classifier_event_sequences.get((run_id, node_id), 0),
        )

    def reissue_detail_tokens(self, run_id: str, snapshot: RunSnapshot) -> RunSnapshot:
        """A stored snapshot with its page tokens issued by this operator instance.

        A machine state entry's snapshot is stored when the entry ends, with the
        tokens of the operator process that ran it; after a restart those no
        longer validate. Bodies are immutable rows and sequences survive a
        restart, so only the issuing instance changes.
        """
        with self._lock:
            if run_id not in self._runs:
                raise KeyError(run_id)
            sequence = snapshot.as_of_sequence
            classifiers = {node_id for node_id, _ in snapshot.topology.classifier_metadata_json}
            nodes = tuple(
                replace(
                    node,
                    event_page_token=(
                        self._classifier_event_page_token_locked(
                            run_id, node.node_id, sequence, live=False
                        )
                        if node.node_id in classifiers
                        else self._event_page_token_locked(run_id, node.node_id, sequence)
                    ),
                )
                for node in snapshot.nodes
            )
            return replace(
                snapshot,
                operator_instance_id=self._operator_instance_id,
                nodes=nodes,
                log_page_token=_encode_transport_token(
                    kind="logs",
                    operator_instance_id=self._operator_instance_id,
                    as_of_sequence=sequence,
                    run_id=run_id,
                    through_sequence=snapshot.latest_log_sequence,
                ),
            )

    def _validate_transport_token_locked(self, token: Mapping[str, Any]) -> None:
        if token["operator_instance_id"] != self._operator_instance_id:
            raise StructuralBaselineUnavailableError(
                "Operator instance changed; restart detail hydration"
            )
        run_id = token["run_id"]
        run = self._runs.get(run_id)
        if run is None:
            raise KeyError(run_id)
        node_id = token.get("node_id")
        if node_id and not self._has_node_locked(run_id, run, node_id):
            raise KeyError(node_id)
        if token["kind"] in {"classifier-events", "classifier-event-body"}:
            created_sequence = self._run_created_sequences.get(run_id)
            if token["created_sequence"] != created_sequence:
                raise StructuralBaselineUnavailableError(
                    "Run identity changed; restart classifier detail hydration"
                )
            if created_sequence is None or not (
                created_sequence <= token["as_of_sequence"] <= self._sequence
            ):
                raise ValueError("Classifier token has an invalid publication sequence")
            if node_id in run.nodes and not any(
                declared_node == node_id
                for declared_node, _ in run.topology.classifier_metadata_json
            ):
                raise KeyError(node_id)

    def _has_node_locked(self, run_id: str, run: RunState, node_id: str) -> bool:
        """A node of the run, including a machine's earlier state entries.

        A machine run's live nodes are its current entry's only; the steps of the
        entries it left keep their stored events, addressed as e<N>.<step>.
        """
        if node_id in run.nodes:
            return True
        number, dot, _ = node_id.partition(".")
        if not dot or not number.startswith("e") or not number[1:].isdigit():
            return False
        with self._state_store.transaction() as connection:
            current = MachinesTable.current_entry(connection, run_id)
        return current is not None and 1 <= int(number[1:]) <= current

    def _log_descriptor_locked(
        self,
        run_id: str,
        item: SequencedLogEntry,
        *,
        as_of_sequence: int,
    ) -> LogRecordDescriptor:
        return LogRecordDescriptor(
            sequence=item.sequence,
            timestamp=item.entry.timestamp,
            level=item.entry.level,
            node_id=item.entry.node_id,
            size_bytes=item.size_bytes,
            channel=item.entry.channel,
            attempt=item.entry.attempt,
            body_token=_encode_transport_token(
                kind="log-body",
                operator_instance_id=self._operator_instance_id,
                as_of_sequence=as_of_sequence,
                run_id=run_id,
                sequence=item.sequence,
            ),
        )

    def _agent_event_descriptor_locked(
        self,
        run_id: str,
        node_id: str,
        item: AgentEvent,
        *,
        as_of_sequence: int,
    ) -> AgentEventDescriptor:
        return AgentEventDescriptor(
            invocation_id=item.invocation_id,
            event_sequence=item.event_sequence,
            size_bytes=item.size_bytes,
            body_token=_encode_transport_token(
                kind="event-body",
                operator_instance_id=self._operator_instance_id,
                as_of_sequence=as_of_sequence,
                run_id=run_id,
                node_id=node_id,
                sequence=item.event_sequence,
            ),
            native_event_kind=item.native_event_kind,
            agent_event_kind=item.agent_event_kind,
            turn=item.turn,
            duration_ms=item.duration_ms,
            error=item.error,
            tool_call_count=item.tool_call_count,
        )

    def _classifier_event_descriptor_locked(
        self,
        run_id: str,
        node_id: str,
        item: ClassifierEvent,
        *,
        as_of_sequence: int,
    ) -> ClassifierEventDescriptor:
        return ClassifierEventDescriptor(
            invocation_id=item.invocation_id,
            invocation_index=item.invocation_index,
            answers=item.answers,
            event_sequence=item.event_sequence,
            size_bytes=item.size_bytes,
            body_token=_encode_transport_token(
                kind="classifier-event-body",
                operator_instance_id=self._operator_instance_id,
                created_sequence=self._run_created_sequences[run_id],
                as_of_sequence=as_of_sequence,
                run_id=run_id,
                node_id=node_id,
                invocation_id=item.invocation_id,
                sequence=item.event_sequence,
            ),
            event_kind=item.event_kind,
            duration_ms=item.duration_ms,
            error=item.error,
        )

    def _capture_run_detail_locked(self, run: RunState) -> _RunDetailCapture:
        captured_run = deepcopy(run)
        trace_bodies = {}
        trace_errors = {}
        events = {}
        with self._state_store.transaction() as connection:
            for node_id in run.nodes:
                key = (run.run_id, node_id)
                events[node_id] = RunAgentEventsTable.list_node(connection, run.run_id, node_id)
                descriptor = self._trace_descriptors.get(key)
                captured_run.nodes[node_id].trace = descriptor
                if descriptor is not None and descriptor.available:
                    body = RunTracesTable.read_body(
                        connection, run.run_id, node_id, descriptor.revision
                    )
                    if body is not None:
                        trace_bodies[node_id] = body.data
                trace_errors[node_id] = self._trace_errors.get(key)
            logs = RunLogsTable.list_run(connection, run.run_id)
        return _RunDetailCapture(
            run=captured_run,
            logs=logs,
            events=MappingProxyType(events),
            trace_bodies=MappingProxyType(trace_bodies),
            trace_errors=MappingProxyType(trace_errors),
        )

    def _resolve_summary_workflow_id(
        self,
        summaries: tuple[RunSummary | RunState, ...],
        workflow_selector: str,
        project: str,
    ) -> str:
        if not workflow_selector:
            return ""
        if any(summary.workflow_id == workflow_selector for summary in summaries):
            return workflow_selector
        try:
            return self._registry.resolve(workflow_selector, project).workflow_id
        except AmbiguousWorkflow:
            raise
        except KeyError:
            matching_ids = sorted(
                {
                    summary.workflow_id or summary.flow_name
                    for summary in summaries
                    if summary.flow_name == workflow_selector
                    or summary.workflow_display_name == workflow_selector
                }
            )
            if len(matching_ids) > 1:
                raise AmbiguousWorkflow(workflow_selector, tuple(matching_ids)) from None
            return matching_ids[0] if matching_ids else _MISSING_WORKFLOW_ID

    def _matching_runs(self, runs: list[RunState], workflow_selector: str) -> list[RunState]:
        if not workflow_selector:
            return runs
        exact = [run for run in runs if run.workflow_id == workflow_selector]
        if exact:
            return exact
        try:
            workflow_id = self._registry.resolve(workflow_selector).workflow_id
        except AmbiguousWorkflow:
            raise
        except KeyError:
            matching_ids = sorted(
                {
                    run.workflow_id or run.flow_name
                    for run in runs
                    if run.flow_name == workflow_selector
                    or run.workflow_display_name == workflow_selector
                }
            )
            if len(matching_ids) > 1:
                raise AmbiguousWorkflow(workflow_selector, tuple(matching_ids)) from None
            if not matching_ids:
                return []
            workflow_id = matching_ids[0]
        return [run for run in runs if (run.workflow_id or run.flow_name) == workflow_id]

    def _run_summary_locked(self, run: RunState) -> RunSummary:
        return RunSummary(
            run_id=run.run_id,
            flow_name=run.flow_name,
            status=run.status,
            triggered_at=run.triggered_at,
            started_at=run.started_at,
            ended_at=run.ended_at,
            triggered_by=run.triggered_by,
            workflow_id=run.workflow_id,
            workflow_display_name=run.workflow_display_name,
            created_sequence=self._run_created_sequences.get(run.run_id, 0),
            revision=self._run_revisions.get(run.run_id, 0),
            kind=run.kind,
            waiting_on=run.waiting_on,
            running_outside_wait=run.running_outside_wait,
            error_code=run.error_code,
            error_step=run.error_step,
            error_message=run.error_message,
            rerun_of_run_id=run.rerun_of_run_id,
            skips=run.skips,
            run_name=run.run_name,
            parent_run_id=run.parent_run_id,
            child_run_count=run.child_run_count,
            cost=run.cost,
            project=run.project,
            step_ms=run.step_ms,
        )

    def saved_output_index(self, run_id: str) -> SavedOutputIndex | None:
        """What a run saved for later reruns, per step slug; ``None`` for an unknown run."""
        with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                return None
            run_active = run.status in {
                RunStatus.REQUESTING,
                RunStatus.PENDING,
                RunStatus.RUNNING,
            }
            return self._step_outputs.index(run_id, run_active=run_active)

    def saved_output_provider(self) -> LocalSavedOutputProvider:
        """Loads saved outputs and binds what they refer to their read-only copies."""
        return self._step_outputs.provider(self._frame_lake.root)

    def preview_frame(self, ref: FrameRef, *, max_rows: int) -> FramePreview:
        """The schema and first rows of a frame in this operator's lake, from one chunk.

        Raises ``FileNotFoundError`` when the frame is not there (its run was
        deleted, or the reference names no stored frame).
        """
        return preview_frame(ref, LocalFrameStore(self._frame_lake.root), max_rows=max_rows)

    def get_run_result(
        self,
        run_id: str,
        *,
        entry: int | None = None,
        node_id: str | None = None,
        reaction: int | None = None,
        exit: bool = False,
    ) -> Any:
        """Return a successful run's decoded workflow result.

        Results are available only after terminal success. Failed, cancelled,
        pending, and unknown runs retain their existing state semantics and do
        not expose a partial payload.
        """
        return decode_workflow_result(
            self._get_run_result_payload(
                run_id, entry=entry, node_id=node_id, reaction=reaction, exit=exit
            )
        )

    def _get_run_result_payload(
        self,
        run_id: str,
        *,
        entry: int | None = None,
        node_id: str | None = None,
        reaction: int | None = None,
        exit: bool = False,
    ) -> EncodedWorkflowResult:
        """Load one validated result payload from the persisted result store.

        A result is indexed only once its run has ended in success, so an indexed
        result is served even when the run itself is not known in memory, such as
        after an operator restart.
        """
        if reaction is not None and (entry is None or reaction < 1):
            raise ValueError("a reaction run is a positive number inside a state entry")
        if exit and (entry is None or reaction is not None):
            raise ValueError("the exit hook run is inside a state entry, not a reaction run")
        if entry is not None or node_id is not None:
            if entry is not None and entry < 1:
                raise ValueError("state entry must be positive")
            if reaction is not None:
                qualified = reaction_result_node(entry, reaction, node_id)
            elif exit:
                qualified = exit_result_node(entry, node_id)
            else:
                qualified = (
                    f"e{entry}.{node_id}" if entry is not None and node_id else node_id or ""
                )
            with self._state_store.transaction() as connection:
                if (
                    connection.execute(
                        "SELECT 1 FROM runs WHERE run_id=?", (run_id,)
                    ).fetchone()
                    is None
                ):
                    raise KeyError(run_id)
                value_json = StepResultTable.get(connection, run_id, entry or 0, qualified)
            if value_json is None:
                raise RunResultNotReadyError(
                    "Requested step or state entry has no accepted result"
                )
            return EncodedWorkflowResult(value_json=value_json)
        with self._lock:
            run = self._runs.get(run_id)
            if run is not None:
                status = run.status
                if status in {
                    RunStatus.REQUESTING,
                    RunStatus.PENDING,
                    RunStatus.RUNNING,
                    RunStatus.WAITING,
                }:
                    raise RunResultNotReadyError(f"Run {run_id} is not terminal")
                if status != RunStatus.SUCCESS:
                    raise RunResultUnavailableError(
                        f"Run {run_id} ended with status {status.value}"
                    )
            with self._state_store.transaction() as connection:
                stored = RunResultTable.get(connection, run_id)
            if stored is None:
                if run is None:
                    raise KeyError(run_id)
                raise RunResultUnavailableError(f"Run {run_id} result is unavailable")
        return self._result_store.load(stored, cancel_signal=self._result_load_stop)

    @property
    def input_files(self) -> InputFileStaging:
        """Run input files uploaded for StartRun and schedule input."""
        return self._input_files

    def stage_input_file(
        self, selector: str, field_name: str, name: str, media_type: str, content: bytes
    ) -> StagedInputFile:
        """Stage one upload for a declared input field of a workflow."""
        descriptor = self._registry.resolve(selector)
        if field_name not in input_file_fields(descriptor.input_schema_json).declared:
            raise StagedInputFileError(
                f"Workflow {descriptor.workflow_id} declares no input field {field_name!r}"
            )
        return self._input_files.stage(name, media_type, content)

    @property
    def workspace_root(self) -> Path:
        """The store folder that keeps this operator's workspaces."""
        return self._workspace_root

    def stage_input_directory(
        self, selector: str, field_name: str, chunks: Iterable[DirectoryChunk]
    ) -> StagedDirectory:
        """Copy a directory a client streams into the store, for a declared input field."""
        descriptor = self._registry.resolve(selector)
        if field_name not in input_file_fields(descriptor.input_schema_json).declared:
            raise StagedDirectoryError(
                f"Workflow {descriptor.workflow_id} declares no input field {field_name!r}"
            )
        return stage_input_directory(self._workspace_root, chunks)

    def input_file_fields(self, selector: str) -> InputFileFields:
        """The input fields a workflow declares, and which of them hold a list."""
        return input_file_fields(self._registry.resolve(selector).input_schema_json)

    @contextmanager
    def schedule_input_file_claims(self) -> Iterator[ScheduleInputFileClaims]:
        """Copy the files of one schedule request into the schedule input folder.

        Pass the claims to ``set_schedule_enabled``; files it does not keep are
        removed when the block ends.
        """
        with self._schedule_input_files.claims(self._input_files) as claims:
            yield claims

    def set_schedule_enabled(
        self,
        selector: str,
        enabled: bool,
        run_input: dict[str, JsonValue] | None = None,
        input_files: ScheduleInputFileClaims | None = None,
    ) -> WorkflowInfo:
        """Enable or disable one workflow's cron schedule and publish the change.

        ``run_input`` sets the input cron runs start with and is accepted only when
        enabling; without it the stored input is kept (initially the workflow's
        defaults). ``input_files`` holds the files ``run_input`` refers to, copied
        through ``schedule_input_file_claims``. The input is validated against the
        workflow's input model when each run starts, as for any other run. The
        choice is kept in the state database: it survives rediscovery, source
        reload and restarts. A stored schedule whose flow is gone can still be
        disabled, by its workflow ID.
        """
        if run_input is not None and not enabled:
            raise ValueError("Schedule input can only be set when enabling the schedule")
        if input_files is not None and run_input is None:
            raise ValueError("Schedule input files require schedule input")
        if run_input is not None:
            # The one check for every caller: input that is not finite JSON could
            # never be sent back to clients.
            run_input = schedule_input_from_python(run_input)
        # A reload swaps the registry view inside this boundary, so the view read
        # here is never older than one a reload has published, and it still holds
        # the resolved workflow.
        with self._scheduler.reconciliation_boundary():
            try:
                descriptor = self._scheduled_descriptor(selector)
            except UnknownWorkflow:
                stored = None if enabled else self._scheduler.turn_off_stored(selector)
                if stored is None:
                    raise
                return stored_schedule_info(stored)
            if enabled:
                resolve_catalog_connections(
                    descriptor, self.project_folder(descriptor), triggered="schedule"
                )
                # Every cron run would fail without its required fields.
                missing = missing_required_input(
                    descriptor.input_schema_json,
                    run_input
                    if run_input is not None
                    else self._scheduler.input_for(descriptor.workflow_id),
                )
                if missing:
                    raise MissingRunInputError(missing)
            self._scheduler.set_enabled(
                descriptor.workflow_id,
                enabled,
                run_input,
                () if input_files is None else input_files.files,
            )
            if input_files is not None:
                input_files.keep()
            if descriptor.kind == "dataflow":
                self._index_dataflow_inputs()
            catalog = self._publish_catalog(self._registry.view)
        return next(
            info for info in catalog.workflows if info.workflow_id == descriptor.workflow_id
        )

    def publish_schedule_state(self) -> None:
        """Republish the catalog so clients see current next and last run times."""
        with self._scheduler.reconciliation_boundary():
            self._publish_catalog(self._registry.view)

    def _scheduled_descriptor(self, selector: str) -> WorkflowDescriptor:
        descriptor = self._registry.resolve(selector)
        if descriptor.cron is None and descriptor.kind != "dataflow":
            raise NoScheduleError(f"Workflow {descriptor.workflow_id} has no cron schedule")
        return descriptor

    @staticmethod
    def _catalog_accounts(
        descriptor: WorkflowDescriptor, root: ConfiguredRoot, triggered_by: TriggerKind
    ) -> tuple[Path | None, CatalogBindings | None]:
        """The project folder and the accounts a start uses.

        Read again for every start: a project file may have been added since the scan.
        """
        project = _connections_folder(root) if declares_built_in(descriptor) else None
        return project, resolve_catalog_connections(
            descriptor,
            project,
            triggered="schedule"
            if descriptor.cron is not None or triggered_by is TriggerKind.SCHEDULED
            else "webhook"
            if descriptor.webhook_path is not None or triggered_by is TriggerKind.WEBHOOK
            else None,
        )

    def start_run(
        self,
        flow_name: str,
        triggered_by: TriggerKind = TriggerKind.MANUAL,
        *,
        run_id: str | None = None,
        input: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        expected_version: str = "",
        input_files: tuple[StagedInputFile, ...] = (),
        _machine_state_entry: InstanceRecord | None = None,
        _key_claim: list[JsonValue] | None = None,
        _key_release: str | None = None,
        _resume: bool = False,
        _refresh: bool = False,
        rerun: Rerun | None = None,
    ) -> str:
        """Publish a requesting run, then prepare it asynchronously.

        The run is stored with its input and context in JSON form and with
        ``input_files``, the staged files its input uses, so they outlive the
        operator together with the run.

        A ``rerun`` is checked first, against the code that will run, and waits for
        the answer. A refused rerun raises ``RerunRefusedError`` and records nothing.
        """
        if run_id is not None and not isinstance(run_id, str):
            raise InvalidRunIdError("run_id must be a string")
        if run_id and len(run_id.encode("utf-8")) > MAX_RUN_ID_BYTES:
            raise InvalidRunIdError(f"run_id exceeds {MAX_RUN_ID_BYTES}-byte UTF-8 limit")
        triggered_at = time.time()
        rerun_assignment: RerunAssignment | None = None
        if rerun is not None:
            rerun_start = self._prepare_rerun(flow_name, rerun, input, context, input_files)
            input = rerun_start.input
            context = rerun_start.context
            input_files = rerun_start.input_files
            rerun_assignment = rerun_start.assignment
        try:
            request = RunRequest(
                # A file tree an earlier release stored inline becomes this run's own
                # folder: steps edit a directory in place, so runs never share one.
                input=(
                    None
                    if input is None
                    else read_stored_trees(to_jsonable_python(input), own_copy=True)
                ),
                context=None if context is None else to_jsonable_python(context),
                input_files=input_files,
            )
        except PydanticSerializationError as exc:
            raise ValueError(
                f"Run input and context must be JSON-serializable to be stored: {exc}"
            ) from exc
        descriptor, configured_root = self._registry.resolve_source(flow_name)
        if (
            expected_version
            and workflow_revision(descriptor_to_info(descriptor)) != expected_version
        ):
            raise ValueError("Workflow version changed; reload the start form")
        if (descriptor.kind == "dataflow") != _refresh:
            raise ValueError(f"{flow_name}: a data flow runs only as a refresh, and only it")
        # A caller who waits for the answer learns now that its input fails the
        # schema recorded for the flow, and no run is recorded (ava.call starts as an
        # API caller). A cron run fails instead; the run itself still applies the
        # model's own validators.
        check_input = (
            _machine_state_entry is None
            and _key_claim is None
            and not _resume
            and not descriptor.machine_spec_json
            and triggered_by in _CALLER_STARTS
        )
        if (descriptor.machine_spec_json or descriptor.key_fields) and (
            _machine_state_entry is None and _key_claim is None and not _resume
        ):
            if check_input:
                check_run_input(descriptor.input_schema_json, input)
            if descriptor.machine_spec_json:
                # Refused now, as a flow is; each state entry looks its accounts up again.
                self._catalog_accounts(descriptor, configured_root, triggered_by)
            return self._machine_host.start(flow_name, request, run_id, triggered_by)
        if _machine_state_entry is not None:
            with self._state_store.transaction() as connection:
                request = RunsTable.read_request(connection, _machine_state_entry.run_id)
            input, context = request.input, request.context
        catalog_project, catalog_bindings = self._catalog_accounts(
            descriptor, configured_root, triggered_by
        )
        import_root, workflow_relative_module_file = resolve_live_source(
            configured_root, descriptor.locator
        )
        with self._lock:
            if self._closed:
                raise RuntimeError("Operator is closed")
            run_id = run_id or f"run_{str(uuid4())[:8]}"
            # Stored runs are loaded at startup, so this also refuses the ID of a run
            # from before a restart, and of any result such a run stored.
            if run_id in self._active_runs or (
                run_id in self._runs and _machine_state_entry is None and not _resume
            ):
                raise RunAlreadyExistsError(f"Run {run_id} already exists")
            # A reused run ID still reports the existing run first.
            if check_input:
                check_run_input(descriptor.input_schema_json, input)
            require_worker_descriptor_transfer()
            event_queue = self._mp.Queue()
            control_parent, control_child = self._mp.Pipe()
            cancel_reader, cancel_writer = self._mp.Pipe(duplex=False)
            machine_reader, machine_writer = self._mp.Pipe(duplex=False)
            accounts_parent, accounts_child = self._mp.Pipe()
            controls = RunControls(control_parent, machine_writer=machine_writer)
            cancel_event = self._mp.Event()
            start_event = self._mp.Event()
            assignment_event = self._mp.Event()
            result_bundle = self._result_store.prepare()
            try:
                transferred_result_bundle = duplicate_bundle_descriptor_for_spawn(result_bundle)
                process = self._mp.Process(
                    target=run_worker,
                    args=(
                        str(import_root),
                        workflow_relative_module_file,
                        descriptor.locator.builder_symbol,
                        run_id,
                        assignment_event,
                        input,
                        context,
                        event_queue,
                        cancel_event,
                        start_event,
                        transferred_result_bundle,
                        (result_bundle.device, result_bundle.inode),
                        str(self._step_outputs.run_folder(run_id)),
                        control_child,
                        cancel_reader,
                        _machine_state_entry,
                        machine_reader,
                        self._resume_results(run_id) if _resume else None,
                        accounts_child,
                        None
                        if rerun_assignment is None
                        else rerun_assignment.model_dump_json(),
                        catalog_bindings,
                        None if catalog_project is None else str(catalog_project),
                    ),
                    kwargs={
                        "frame_lake": str(self._frame_lake.root),
                        "table_holder": self._table_holder(
                            run_id if rerun is None else rerun.run_id
                        ),
                        "table_owners": table_owners(
                            item.dataflow_spec_json
                            for item in self._registry.descriptors()
                            if item.dataflow_spec_json
                        ),
                        "principal_name": self._principal_name,
                        "run_lock": None
                        if self._state_store.run_lock is None
                        else multiprocessing.reduction.DupFd(
                            self._state_store.run_lock.descriptor
                        ),
                    },
                    name=f"avalanche-run-{run_id}",
                    daemon=False,
                )
                windows_job = create_kill_on_close_job()
            except BaseException:
                self._result_store.discard(result_bundle)
                for endpoint in (
                    control_parent,
                    control_child,
                    cancel_reader,
                    cancel_writer,
                    machine_reader,
                    machine_writer,
                    accounts_parent,
                    accounts_child,
                ):
                    endpoint.close()
                _close_event_queue(event_queue)
                raise
            make_handle = (
                _RunHandle
                if _machine_state_entry is None
                else partial(_MachineRunHandle, machine_state_entry=_machine_state_entry)
            )
            handle = make_handle(
                process=process,
                event_queue=event_queue,
                cancel_event=cancel_event,
                start_event=start_event,
                assignment_event=assignment_event,
                windows_job=windows_job,
                result_bundle=result_bundle,
                publication_event=threading.Event(),
                cancel_writer=cancel_writer,
                controls=controls,
                module_file=workflow_relative_module_file,
            )
            # Reserve the ID before releasing the lock so concurrent callers
            # cannot create a second coordinator with the same caller-owned ID.
            self._active_runs[run_id] = handle
            self._wait_controls[run_id] = controls
        accounts_served = False
        try:
            with self._lock:
                if self._closed:
                    raise RuntimeError("Operator closed while creating run")
                process.start()
                control_child.close()
                cancel_reader.close()
                machine_reader.close()
                accounts_child.close()
                # The server thread owns the operator's end from here and closes it
                # when the worker exits.
                start_account_server(
                    accounts_parent, self._integration_credentials, run_id=run_id
                )
                accounts_served = True
                if process.pid is None:
                    raise RuntimeError("Run coordinator did not expose a process ID")
                assign_process(windows_job, process.pid)
                # Only a lasting database needs the process group, to stop it after
                # a restart; a throwaway one is never read again.
                start = _RunStart(
                    request=request,
                    process=None
                    if self._state_store.path is None
                    else identify_run_process(process.pid),
                )
                run_lock = self._state_store.run_lock
                if run_lock is not None and start.process is not None:
                    run_lock.record(run_id, start.process)
                assignment_event.set()
            if rerun is not None:
                self._await_rerun_check(handle)
            with self._lock:
                if self._closed:
                    raise RuntimeError("Operator closed while creating run")
                run = (
                    self._runs[run_id]
                    if _machine_state_entry is not None or _resume
                    else RunState(
                        run_id=run_id,
                        flow_name=descriptor.display_name,
                        status=RunStatus.REQUESTING,
                        triggered_at=triggered_at,
                        triggered_by=triggered_by,
                        workflow_id=descriptor.workflow_id,
                        workflow_display_name=descriptor.display_name,
                        rerun_of_run_id=None if rerun is None else rerun.run_id,
                        kind="dataflow" if _refresh else "flow",
                        project=configured_root.project,
                    )
                )
                self._runs[run_id] = run
                if _machine_state_entry is None and not _resume:

                    def claim_key(connection: sqlite3.Connection) -> None:
                        if _key_claim is not None:
                            from avalanche.run_keys import canonical_json

                            if _key_release is not None:
                                # A fresh start frees the earlier run's key in this write.
                                MachinesTable.release_key(connection, _key_release)
                            connection.execute(
                                "UPDATE runs SET key=? WHERE run_id=?",
                                (canonical_json(_key_claim), run_id),
                            )

                    notifications = self._publish_run_locked(
                        run,
                        start=start,
                        machine_write=claim_key if _key_claim is not None else None,
                    )
                else:

                    def record_process(connection: sqlite3.Connection) -> None:
                        process_record = start.process
                        if process_record is not None:
                            connection.execute(
                                "UPDATE runs SET process_group=?, process_started=?, "
                                "process_booted=? WHERE run_id=?",
                                (
                                    process_record.process_group,
                                    process_record.started,
                                    process_record.booted,
                                    run_id,
                                ),
                            )

                    notifications = self._publish_run_locked(run, machine_write=record_process)
            self._wait_for_notifications(notifications)
            preparation_thread = threading.Thread(
                target=self._prepare_requested_run,
                args=(
                    run_id,
                    descriptor.workflow_id,
                    descriptor.display_name,
                    triggered_by,
                    triggered_at,
                    handle,
                ),
                name=f"avalanche-prepare-{run_id}",
                daemon=True,
            )
            with self._lock:
                if self._closed:
                    raise RuntimeError("Operator closed while creating run")
                handle.preparation_thread = preparation_thread
                preparation_thread.start()
            return run_id
        except BaseException as failure:
            cancel_event.set()
            handle.publication_event.set()
            handle.start_event.set()
            _teardown_process_group(process, windows_job)
            with self._lock:
                run = self._runs.get(run_id)
                if run is not None and _machine_state_entry is None and not _resume:
                    self._forget_run_details_locked(run)
                    try:
                        with self._state_store.transaction() as connection:
                            RunsTable.discard_start(connection, run_id)
                    except (StateStoreError, sqlite3.Error) as exc:
                        failure.add_note(f"Removing the stored run also failed: {exc}")
                if _machine_state_entry is None and not _resume:
                    self._runs.pop(run_id, None)
                    created_sequence = self._run_created_sequences.pop(run_id, None)
                    if created_sequence is not None:
                        self._run_positions.remove((created_sequence, run_id))
                    self._run_revisions.pop(run_id, None)
                    self._run_activity_sequences.pop(run_id, None)
                    if run is not None:
                        for node_id in run.nodes:
                            self._node_revisions.pop((run_id, node_id), None)
                self._active_runs.pop(run_id, None)
            self._result_store.discard(result_bundle)
            _close_run_controls(handle)
            control_child.close()
            cancel_reader.close()
            accounts_child.close()
            if not accounts_served:
                accounts_parent.close()
            _close_event_queue(event_queue)
            raise

    def refresh_dataflow(
        self, name: str, *, full: bool = False, force: bool = False
    ) -> RefreshAnswer:
        """Refresh data flow ``name`` now, or queue one follow-up if a refresh runs.

        A full refresh of a data flow with streaming tables needs ``force``
        (``FullRefreshRefusedError``): it resets them and reprocesses every input.
        """
        descriptor = self._registry.resolve(name)
        if descriptor.kind != "dataflow":
            raise DataflowNotFoundError(f"{name} is not a data flow")
        spec = DataflowSpec.model_validate_json(descriptor.dataflow_spec_json)
        refuse_unforced_full(spec, full=full, force=force)
        return self._dataflows.trigger(descriptor.display_name, "manual", full=full)

    def quarantined_commits(self, table: str | None) -> list[tuple[str, QuarantinedCommit]]:
        """(table, commit) quarantined by ``table``, or by every streaming table."""
        written = self.table_versions()  # a table before its first commit has nothing held
        tables = (
            [table]
            if table
            else [
                entry.name
                for descriptor in self._registry.descriptors()
                if descriptor.kind == "dataflow"
                for entry in DataflowSpec.model_validate_json(
                    descriptor.dataflow_spec_json
                ).tables
                if entry.kind == "streaming_table" and entry.name in written
            ]
        )
        return [(name, commit) for name in tables for commit in self._tables.quarantined(name)]

    def retry_input_commit(self, table: str, version: int) -> tuple[str, RefreshAnswer]:
        """Force-retry quarantined input ``version`` of ``table``, refreshing at once.

        Commits ``retry`` (``NotQuarantinedError`` when not quarantined), then fires
        a ``manual`` refresh of the data flow that owns the table.
        """
        owners = [
            descriptor.display_name
            for descriptor in self._registry.descriptors()
            if descriptor.kind == "dataflow"
            and any(
                entry.name == table
                for entry in DataflowSpec.model_validate_json(
                    descriptor.dataflow_spec_json
                ).tables
            )
        ]
        if not owners:
            raise DataflowNotFoundError(f"no data flow writes table {table!r}")
        writer = CommitWriter(id=f"w_{uuid4().hex}", run="manual", step="retry", seq=0)
        commit_id = self._tables.retry_quarantined(table, version, writer)
        logger.info("force-retry %s %s", table, commit_id)
        return commit_id, self._dataflows.trigger(owners[0], "manual")

    def reset_streaming_position(self, table: str, input_version: int) -> int:
        """Reset streaming table ``table`` to input version N; the reset's version.

        Its position becomes ``through=N``, so the next refresh reprocesses the input
        commits above N; output rows from them stay (append-only). Refused with
        ``RefreshRunningError`` while its data flow refreshes.
        """
        for descriptor in self._registry.descriptors():
            if descriptor.kind != "dataflow":
                continue
            spec = DataflowSpec.model_validate_json(descriptor.dataflow_spec_json)
            entry = next((e for e in spec.tables if e.name == table), None)
            if entry is not None:
                break
        else:
            raise TableNotFoundError(f"no data flow computes table {table!r}")
        if entry.reads_commits is None:
            raise ValueError(f"{table!r} does not read input commits: only a reader resets")
        source = self._tables.table(entry.reads_commits)
        if not 0 <= input_version <= source.latest_version:
            raise ValueError(
                f"input version {input_version} is not in 0..{source.latest_version} "
                f"of {source.name!r}"
            )
        claim = self._dataflows.claim(descriptor.display_name)
        try:
            writer = CommitWriter(id=f"w_{uuid4().hex}", run=claim, step="reset", seq=0)
            version = reset_streaming_table(
                self._tables, table, source.table_id, input_version, writer
            )
        finally:
            self._dataflows.ended(claim)
        if version is None:
            raise ValueError(f"{table!r} has no version yet: nothing to reset")
        return version

    def table_versions(self) -> dict[str, int]:
        """The latest version of every named table."""
        return {info.name: info.latest_version for info in self._tables.tables()}

    def list_dataflows(self) -> list[tuple[WorkflowDescriptor, bool, DataflowState]]:
        """Every data flow: its descriptor, whether its triggers are on, its state."""
        return [
            (
                descriptor,
                self._scheduler.is_enabled(descriptor.workflow_id),
                self._dataflows.state(descriptor.display_name),
            )
            for descriptor in self._registry.descriptors()
            if descriptor.kind == "dataflow"
        ]

    def start_due_follow_ups(self) -> None:
        """Start the backed-off follow-ups of data flows that are due."""
        self._dataflows.start_due_follow_ups()

    def trigger_dataflow(
        self,
        descriptor: WorkflowDescriptor,
        trigger: RefreshTrigger,
        cause: tuple[str, int] | None = None,
    ) -> RefreshAnswer:
        """A schedule tick or an input commit: refresh, or queue the one follow-up."""
        return self._dataflows.trigger(descriptor.display_name, trigger, cause=cause)

    def _index_dataflow_inputs(self) -> None:
        """Write the on_commit index: each enabled on_commit data flow's outside inputs.

        Commits to those tables insert trigger rows in their own transaction; a
        disabled data flow is absent, so its inputs' commits insert none.
        """
        inputs: dict[str, tuple[str, ...]] = {}
        for descriptor in self._registry.descriptors():
            if descriptor.kind != "dataflow":
                continue
            spec = DataflowSpec.model_validate_json(descriptor.dataflow_spec_json)
            if spec.on_commit and self._scheduler.is_enabled(descriptor.workflow_id):
                inputs[descriptor.display_name] = spec.external_inputs
        self._tables.set_dataflow_inputs(inputs)

    def _drain_dataflow_triggers(self) -> None:
        """Fire one commit trigger per trigger row the catalog's commits inserted."""
        for name, table, version in self._tables.take_dataflow_triggers():
            try:
                descriptor = self._registry.resolve(name)
            except (UnknownWorkflow, AmbiguousWorkflow):
                logger.warning("Data flow %s is gone; commit trigger dropped", name)
                continue
            if descriptor.kind == "dataflow" and self._scheduler.is_enabled(
                descriptor.workflow_id
            ):
                self.trigger_dataflow(descriptor, "commit", (table, version))

    def _start_refresh(
        self,
        name: str,
        run_id: str,
        trigger: RefreshTrigger,
        full: bool,
        cause: tuple[str, int] | None,
    ) -> None:
        self.start_run(
            name,
            TriggerKind.SCHEDULED if trigger == "schedule" else TriggerKind.MANUAL,
            run_id=run_id,
            # refresh_dataflow refused an unforced full one: a full here is forced.
            input=RefreshInput(full=full, force=full).model_dump(),
            _refresh=True,
        )
        with self._state_store.transaction() as connection:
            connection.execute(
                "INSERT INTO dataflow_refreshes (run_id, dataflow, trigger, full_refresh, "
                "trigger_table, trigger_version) VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, name, trigger, int(full), *(cause or (None, None))),
            )

    def _refresh_ended(self, run_id: str) -> None:
        """A run ended: if it was a refresh, free its data flow and start the follow-up."""
        with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.kind != "dataflow" or self._closed:
                return
        self._dataflows.ended(run_id)

    def _refresh_left_pending(self, name: str, run_id: str) -> bool:
        """A successful refresh left pending streaming input commits (the cap cut them).

        Cost per streaming table: one table lookup each for it and its input, and
        one read of its latest commit record.
        """
        with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.status != RunStatus.SUCCESS:
                return False
        spec = DataflowSpec.model_validate_json(self._registry.resolve(name).dataflow_spec_json)
        for entry in spec.tables:
            if entry.reads_commits is None:
                continue
            source = self._tables.table(entry.reads_commits)
            try:
                info = self._tables.table(entry.name)
            except TableNotFoundError:
                return source.latest_version > 0
            position = self._tables.position_of(info.table_id, info.latest_version)
            done = position.value.get(source.table_id, InputDone())
            if pending_versions(done, source.latest_version):
                return True
        return False

    def _resume_results(self, run_id: str) -> dict[str, str]:
        with self._state_store.transaction() as connection:
            rows = connection.execute(
                "SELECT node_id, value_json FROM step_results WHERE run_id=? AND node_id != ''",
                (run_id,),
            ).fetchall()
        return {row[0]: row[1] for row in rows}

    def _table_holder(self, run_id: str) -> str:
        """Who holds the table versions ``run_id`` reads: the root of its rerun chain.

        A machine state entry runs under the instance's own run id, which is never
        a rerun, so the instance holds them. A rerun reads what its source read.
        """
        with self._lock:
            holder = run_id
            seen = {holder}
            while (run := self._runs.get(holder)) is not None and run.rerun_of_run_id:
                if run.rerun_of_run_id in seen:
                    break
                holder = run.rerun_of_run_id
                seen.add(holder)
            return holder

    def _prepare_rerun(
        self,
        flow_name: str,
        rerun: Rerun,
        input: dict[str, Any] | None,
        context: dict[str, Any] | None,
        input_files: tuple[StagedInputFile, ...],
    ) -> _RerunStart:
        """Load the source run; the caller's input and context replace it field by field.

        Merging by field lets a caller change one input, or attach one file, without
        restating the rest. A source file whose field was replaced is not kept.
        """
        descriptor, _ = self._registry.resolve_source(flow_name)
        # Machines and keyed flows start through the machine host, which keys runs by
        # input and saves no step outputs to reuse.
        if descriptor.machine_spec_json:
            raise ValueError("state machine runs cannot be rerun from a step")
        if descriptor.key_fields:
            raise ValueError(KEYED_RERUN_REFUSAL)
        with self._lock:
            source = self._runs.get(rerun.run_id)
            if source is None:
                raise UnknownRerunSourceError(f"Run {rerun.run_id} not found")
            if source.workflow_id != descriptor.workflow_id:
                raise ValueError(
                    f"Run {rerun.run_id} is a run of {source.workflow_id}, not "
                    f"{descriptor.workflow_id}; a rerun is always of the same flow"
                )
            index = self.saved_output_index(rerun.run_id)
            with self._state_store.transaction() as connection:
                request = RunsTable.read_request(connection, rerun.run_id)
        self._refuse_pre_rename_source(request.input, index)
        given_input = input or {}
        kept_input = {
            field_name: value
            for field_name, value in (request.input or {}).items()
            if field_name not in given_input
        }
        merged_context = {**(request.context or {}), **(context or {})}
        return _RerunStart(
            input={**kept_input, **given_input} or None,
            context=merged_context or None,
            input_files=(
                *self._input_files.restore_used_files(kept_input.values(), request.input_files),
                *input_files,
            ),
            assignment=self._step_outputs.rerun_assignment(rerun, index, self._frame_lake.root),
        )

    def _refuse_pre_rename_source(
        self, run_input: object, index: SavedOutputIndex | None
    ) -> None:
        """Refuse before planning when the source input or a saved output has an old label."""
        if stored_before_rename(run_input):
            raise RerunSourceBeforeRenameError
        provider = self.saved_output_provider()
        for entry in index.outputs.values() if index else ():
            if not isinstance(entry, SavedStepOutput):
                continue
            # Raw stored JSON, read before any strict validation: an old manifest
            # would otherwise fail as a generic _Manifest error.
            if any(stored_before_rename(raw) for raw in provider.raw_saved_values(entry)):
                raise RerunSourceBeforeRenameError

    def _await_rerun_check(self, handle: _RunHandle) -> None:
        """Wait for the coordinator's rerun checks; raise unless the rerun may start."""
        try:
            event = self._await_preparation_event(
                handle, frozenset({"rerun_accepted", "rerun_refused"})
            )
        except _PreparationFailedError as exc:
            raise RerunStartError(exc.error[:_MAX_RERUN_START_ERROR_LENGTH]) from exc
        if event["type"] == "rerun_refused":
            try:
                refusal = RerunRefusal.model_validate_json(event["refusal"])
            except ValueError as exc:
                raise _CoordinatorProtocolError("invalid rerun refusal") from exc
            raise RerunRefusedError(refusal)

    def _integration_credentials(self, names: Sequence[str]) -> AccountsResponse:
        """The stored accounts among ``names``, for a run's worker at a step start.

        A browser login is answered with an access token that is valid now: an
        expired one is refreshed first and the new tokens are stored.
        """
        with self._state_store.transaction() as connection:
            stored = IntegrationAccountsTable.credentials(connection, names)
        accounts: dict[str, Credential] = {}
        expired: dict[str, str] = {}
        unavailable: dict[str, str] = {}
        for name, credential in stored.items():
            if isinstance(credential, ApiKeyCredential):
                accounts[name] = credential
                continue
            try:
                accounts[name] = self._fresh_login(name).for_step()
            except AccountLoginExpiredError as error:
                expired[name] = error.reason
            except AccountUnavailableError as error:
                unavailable[name] = error.reason
        return AccountsResponse(accounts=accounts, expired=expired, unavailable=unavailable)

    def _fresh_login(self, name: str) -> OAuthCredential:
        """The stored browser login of ``name`` with an access token valid now."""
        with self._lock:
            refresh_lock = self._account_refresh_locks.setdefault(name, threading.Lock())
        with refresh_lock:
            # Read again under the lock: another step may just have refreshed it.
            with self._state_store.transaction() as connection:
                stored = IntegrationAccountsTable.credentials(connection, (name,)).get(name)
            if not isinstance(stored, OAuthCredential):
                raise AccountLoginExpiredError(name, "the account was removed or replaced")
            try:
                renewed = asyncio.run(oauth.fresh(name, stored))
            except AccountUnavailableError:
                if stored.expires_at is not None and stored.expires_at > time.time():
                    # Not refreshed, but the token it has still works for now.
                    return stored
                raise
            if renewed is not stored:
                with self._state_store.transaction() as connection:
                    IntegrationAccountsTable.renew(
                        connection, name, previous=stored, renewed=renewed
                    )
            return renewed

    def list_integrations(self, project: str | None = None) -> tuple[IntegrationStatus, ...]:
        """Every integration the current catalog declares, with its account status.

        With a project, only what its flows declare, with that project's connections.

        Read from discovery's stored declarations and the account table's names:
        no workflow is imported, no network is called and no credential is read.
        """
        return self._integration_statuses(project).integrations

    def integration_list(
        self, project: str | None = None, *, offered: bool = False
    ) -> IntegrationStatusList:
        """The integrations with the projects to choose from for a built-in.

        ``offered`` adds every other integration the installed provider offers.
        """
        listed = self._integration_statuses(project, offered=offered)
        projects = self.connection_projects(undeclared=offered)
        return listed.model_copy(update={"projects": projects})

    def _integration_statuses(
        self, project: str | None = None, *, offered: bool = False
    ) -> IntegrationStatusList:
        descriptors: Iterable[WorkflowDescriptor] = self._registry.view.by_id.values()
        if project is not None:
            folder = self._named_project_folder(project)
            descriptors = [item for item in descriptors if self._project_of(item) == project]
        else:
            _, folder = self._only_project()
        with self._state_store.transaction() as connection:
            connected = {
                account.name: account
                for account in IntegrationAccountsTable.connected(connection)
            }
        return integration_statuses(
            descriptors, connected, offered=offered, project=folder
        )

    def connection_projects(self, *, undeclared: bool = False) -> tuple[str, ...]:
        """The projects one must be named from to connect a built-in; empty without a choice.

        Those whose flows use built-ins; for one no flow declares, every local project.
        """
        used = self._built_in_projects()
        if undeclared:
            used = tuple(sorted({root.project for root in self._registry.configured_roots}))
        if len(used) < 2:
            return ()
        try:
            provider = integration_provider()
        except (ProviderNotInstalledError, ProviderSelectionError, ProviderUnavailableError):
            return ()
        # A provider that cannot tell projects apart has the same connections for all.
        return used if isinstance(provider, ProjectIntegrationProvider) else ()

    def _project_of(self, descriptor: WorkflowDescriptor) -> str | None:
        root = self._registry.root_of(descriptor)
        return None if root is None else root.project

    def _built_in_projects(self) -> tuple[str, ...]:
        """The projects whose flows use a built-in, by name."""
        names = {
            self._project_of(item)
            for item in self._registry.view.by_id.values()
            if declares_built_in(item)
        }
        return tuple(sorted(name for name in names if name is not None))

    def _named_project_folder(self, name: str) -> Path:
        roots = self._registry.configured_roots
        root = next((root for root in roots if root.project == name), None)
        if root is None:
            known = ", ".join(sorted({root.project for root in roots})) or "none"
            raise IntegrationProjectError(
                f"No local project is named {name!r}. Local projects: {known}."
            )
        return _connections_folder(root)

    def project_folder(self, descriptor: WorkflowDescriptor) -> Path | None:
        """The folder of the project a workflow is in; None when it has no source."""
        root = self._registry.root_of(descriptor)
        return None if root is None else _connections_folder(root)

    def _only_project(self) -> tuple[str | None, Path | None]:
        """The project built-ins are for when none is named, by name and folder.

        None when several use them: the provider then chooses, as before it could be told.
        """
        used = self._built_in_projects()
        if len(used) == 1:
            return used[0], self._named_project_folder(used[0])
        folders = {_connections_folder(root) for root in self._registry.configured_roots}
        return None, folders.pop() if not used and len(folders) == 1 else None

    def _chosen_project(
        self,
        status: IntegrationStatus,
        project: str | None,
        command: Literal["connect", "disconnect"],
    ) -> tuple[str | None, Path | None]:
        """The project whose connection to a built-in is changed, by name and folder.

        Never a guess: with several to choose from, one must be named.
        """
        if project is not None:
            return project, self._named_project_folder(project)
        undeclared = not status.used_by
        if choices := self.connection_projects(undeclared=undeclared):
            names = ", ".join(choices)
            if undeclared:  # `ava connect` takes only what a flow declares.
                raise IntegrationProjectError(
                    f"There are several local projects: {names}. Choose the one to "
                    f"{command} {status.name} for."
                )
            raise IntegrationProjectError(
                f"Several projects use built-in integrations: {names}. Name one, "
                f"for example: ava {command} {status.name} --project {choices[0]}"
            )
        return self._only_project()

    def connect_integration(self, name: str, credential: ApiKeyCredential) -> IntegrationStatus:
        """Store an API key as the account of a declared integration.

        Connecting again replaces the account. A name no workflow declares is
        refused, so a mistyped name cannot store a key nothing will ever use.
        """
        status = self._declared_integration(name)
        check_credential_fits(status, credential)
        connected_at = time.time()
        with self._state_store.transaction() as connection:
            IntegrationAccountsTable.write(
                connection, name, credential, connected_at=connected_at
            )
        self.publish_update(IntegrationAccountsChanged())
        return status.model_copy(
            update={
                "connected": True,
                "connected_at": connected_at,
                "account_state": "connected",
            }
        )

    def start_integration_login(
        self, request: StartIntegrationLoginRequest
    ) -> IntegrationLogin:
        """Start a browser login for a declared integration, or one the provider offers.

        Returns once the consent page's address is known. The caller opens it
        in a browser on this machine; the service sends the browser back to the
        operator's loopback listener, and the operator exchanges the result and
        stores the tokens, replacing the account the integration had.
        """
        status = self._known_integration(request.name, request.project)
        if isinstance(status.declaration, CatalogDeclaration):
            _, folder = self._chosen_project(status, request.project, "connect")
            if request.client_id is not None or request.client_secret is not None:
                raise IntegrationLoginError("Catalog logins do not accept client credentials.")
            provider = integration_provider(folder)
            named_provider = named_integration_provider(provider)
            if named_provider is not None:
                slug = request.slug or request.name
                for connection in named_provider.named_connections():
                    if connection.slug == slug and (
                        connection.name != request.name or connection.kind != request.kind
                    ):
                        raise IntegrationLoginError(
                            f"Connection {slug!r} already exists; "
                            "its integration and kind are immutable."
                        )
                if request.kind == "per_user" and named_provider.starting_user() is None:
                    raise IntegrationLoginError(
                        "A per-user connection requires a starting human. "
                        "Sign in, then connect again."
                    )
                login = named_provider.start_login(request.name, slug=slug, kind=request.kind)
            else:
                if request.slug is not None or request.kind != "shared":
                    raise IntegrationLoginError(
                        "This provider does not support named connections."
                    )
                login = provider.start_login(request.name)
            # Prefix the operator's public handle, not the provider's identifier,
            # so provider IDs cannot collide with local browser login IDs.
            login_id = "catalog:" + uuid.uuid4().hex
            with self._catalog_logins_lock:
                self._catalog_logins[login_id] = (provider, login.login_id)
            return IntegrationLogin(**login.model_dump(exclude={"login_id"}), login_id=login_id)
        if request.slug is not None or request.kind != "shared":
            raise IntegrationLoginError(
                "--slug and --per-user are for catalog integrations only."
            )
        if request.project is not None:
            raise IntegrationLoginError("--project is for catalog integrations only.")
        try:
            login = oauth.declared_login(
                status.declaration,
                client_id=request.client_id,
                client_secret=request.client_secret,
            )
        except IntegrationConnectError as refused:
            raise IntegrationLoginError(str(refused)) from None
        return self._logins.start(request.name, login)

    def integration_login(self, login_id: str, wait_seconds: float) -> IntegrationLogin:
        """How far a browser login is, waiting up to ``wait_seconds`` for it to end."""
        with self._catalog_logins_lock:
            catalog_login = self._catalog_logins.get(login_id)
        if catalog_login is not None:
            provider, provider_id = catalog_login
            deadline = time.monotonic() + wait_seconds
            while True:
                login = provider.login_status(provider_id)
                if login.status != "waiting" or time.monotonic() >= deadline:
                    if login.status == "connected":
                        self.publish_update(IntegrationAccountsChanged())
                    return IntegrationLogin(
                        **login.model_dump(exclude={"login_id"}), login_id=login_id
                    )
                time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
        return self._logins.get(login_id, wait_seconds)

    def _store_login(self, name: str, credential: OAuthCredential) -> None:
        with self._state_store.transaction() as connection:
            IntegrationAccountsTable.write(
                connection, name, credential, connected_at=time.time()
            )
        self.publish_update(IntegrationAccountsChanged())

    def _known_integration(self, name: str, project: str | None = None) -> IntegrationStatus:
        """A declared integration, else an entry the installed provider offers."""
        try:
            return self._declared_integration(name, project)
        except UnknownIntegrationError:
            for status in self._integration_statuses(project, offered=True).integrations:
                if status.name == name:
                    return status
            raise

    def _declared_integration(self, name: str, project: str | None = None) -> IntegrationStatus:
        declared = {status.name: status for status in self.list_integrations(project)}
        status = declared.get(name)
        if status is None:
            known = ", ".join(sorted(declared)) or "none"
            where = "discovered workflow" if project is None else f"flow of project {project!r}"
            raise UnknownIntegrationError(
                f"No {where} declares an integration named {name!r}. "
                f"Declared integrations: {known}."
            )
        return status

    def disconnect_integration(
        self, name: str, *, slug: str | None = None, project: str | None = None
    ) -> IntegrationStatus:
        """Remove the stored account of a declared integration.

        A step that declares it fails from its next start; a step already
        running keeps the account it was given. Removing an account that does
        not exist changes nothing.
        """
        status = self._known_integration(name, project)
        if isinstance(status.declaration, CatalogDeclaration):
            project, folder = self._chosen_project(status, project, "disconnect")
            provider = integration_provider(folder)
            if isinstance(provider, NamedIntegrationProvider):
                target = slug or name
                if not any(item.slug == target for item in status.connections):
                    return status
                provider.disconnect(target)
            else:
                if slug is not None:
                    raise UnknownIntegrationError(
                        "This provider does not support named connections."
                    )
                provider.disconnect(name)
            self.publish_update(IntegrationAccountsChanged())
            return self._known_integration(status.name, project)
        if slug is not None:
            raise UnknownIntegrationError("--slug is for catalog integrations only.")
        if project is not None:
            raise IntegrationProjectError("--project is for catalog integrations only.")
        with self._state_store.transaction() as connection:
            removed = IntegrationAccountsTable.delete(connection, name)
        if removed:
            self.publish_update(IntegrationAccountsChanged())
        return status.model_copy(
            update={
                "connected": False,
                "connected_at": None,
                "account_state": "missing" if status.login else "none",
            }
        )

    def link_cloud_project(self, name: str, project_id: str | None) -> CloudProject:
        """Link a project this operator scans to a cloud project, or to a new one."""
        return self.cloud_account.link_project(
            self._registry.configured_roots, name, project_id
        )

    def project_environment(self, name: str) -> tuple[FlowEnvironment, ...]:
        """The env names each flow of a project declares, and whether each is set here."""
        return project_environment(self._registry.configured_roots, name)

    def cloud_links(self) -> tuple[CloudLinkStatus, ...]:
        """The projects this operator scans, each with the cloud project it is linked to."""
        return self.cloud_account.links(self._registry.configured_roots)

    def preview_cloud_deploy(self, name: str) -> CloudDeployPreview:
        """What deploying a project this operator scans would do in the cloud."""
        return self.cloud_account.preview_deploy(self._registry.configured_roots, name)

    def start_cloud_deploy(self, name: str) -> CloudDeploy:
        """Start deploying a project this operator scans."""
        return self.cloud_account.start_deploy(self._registry.configured_roots, name)

    def running_cloud_deploy(self, name: str) -> CloudDeploy | None:
        """The running cloud deploy of a project this operator scans."""
        return self.cloud_account.running_deploy(self._registry.configured_roots, name)

    def last_cloud_deployment(self, name: str) -> CloudDeployment | None:
        """The newest cloud deployment of a project this operator scans."""
        return self.cloud_account.last_deployment(self._registry.configured_roots, name)

    def integration_icon(self, name: str) -> IntegrationIcon:
        """The image file a declared integration names as its icon.

        The path is read inside the scanned folder of the workflow whose
        declaration describes the integration.
        """
        status = self._declared_integration(name)
        if isinstance(status.declaration, CatalogDeclaration):
            raise IntegrationIconError(
                "Catalog icons are image addresses in the integration status."
            )
        icon = status.declaration.icon
        if icon is None:
            raise IntegrationIconError(f"Integration {name!r} declares no icon.")
        descriptor = self._registry.view.by_id[status.used_by[0].workflow_id]
        roots = {root.alias: root.path for root in self._registry.configured_roots}
        return read_integration_icon(roots[descriptor.locator.root_alias], icon)

    def _prepare_requested_run(
        self,
        run_id: str,
        workflow_id: str,
        catalog_display_name: str,
        triggered_by: TriggerKind,
        triggered_at: float,
        handle: _RunHandle,
    ) -> None:
        try:
            prepared, buffered_events = self._await_prepared(handle)
            prepared_run = self._run_from_prepared(
                run_id,
                workflow_id,
                catalog_display_name,
                triggered_by,
                triggered_at,
                prepared,
            )
            drain = threading.Thread(
                target=self._drain_run_events,
                args=(run_id, handle, buffered_events),
                name=f"avalanche-drain-{run_id}",
                daemon=True,
            )
            with self._lock:
                run = self._runs.get(run_id)
                if run is None:
                    return
                if self._closed:
                    raise RuntimeError("Operator closed while preparing run")
                if not isinstance(handle, _MachineRunHandle):
                    run.flow_name = prepared_run.flow_name
                    run.workflow_display_name = prepared_run.workflow_display_name
                run.topology = prepared_run.topology
                run.input = prepared_run.input
                run.run_name = prepared_run.run_name
                # A resumed rerun keeps the steps it reused.
                reused = {
                    node_id: node
                    for node_id, node in run.nodes.items()
                    if node.status == NodeStatus.REUSED and node_id in prepared_run.nodes
                }
                run.nodes = prepared_run.nodes | reused
                # The resumed run re-runs its steps: their skips are counted again.
                run.recount_skips()
                if handle.cancel_event.is_set():
                    run.status = RunStatus.CANCELLED
                    run.ended_at = time.time()
                else:
                    run.status = RunStatus.PENDING
                handle.drain_thread = drain

                def replace_state_entry_nodes(connection: sqlite3.Connection) -> None:
                    if isinstance(handle, _MachineRunHandle):
                        connection.execute(
                            "DELETE FROM run_nodes WHERE run_id=? AND node_id NOT IN ("
                            + ",".join("?" for _ in run.nodes)
                            + ")",
                            (run_id, *run.nodes),
                        )

                notifications = self._publish_run_locked(
                    run,
                    machine_write=replace_state_entry_nodes,
                    nodes_expanded=isinstance(handle, _MachineRunHandle),
                    changed_node_ids=tuple(run.nodes)
                    if isinstance(handle, _MachineRunHandle)
                    else (),
                )
            self._wait_for_notifications(notifications)
            drain.start()
            handle.publication_event.set()
            handle.start_event.set()
        except BaseException as exc:
            self._finish_requested_preparation_failure(run_id, handle, exc)

    def _finish_requested_preparation_failure(
        self,
        run_id: str,
        handle: _RunHandle,
        exc: BaseException,
    ) -> None:
        cancelled = handle.cancel_event.is_set()
        input_invalid = isinstance(exc, _PreparationFailedError) and exc.code == INPUT_INVALID
        if input_invalid:
            code, summary = INPUT_INVALID, error_message(INPUT_INVALID)
        elif isinstance(exc, _PreparationTimeoutError):
            code = "flow_load_timeout"
            summary = error_message(
                code, file=handle.module_file, seconds=self._prepare_timeout
            )
        elif isinstance(exc, _PreparationFailedError):
            code = "flow_load_failed"
            summary = error_message(
                code,
                file=handle.module_file,
                error_type=exc.error.partition(":")[0],
            )
        else:
            code = summary = None
        entry = LogEntry(
            timestamp=datetime.now(),
            level=LogLevel.ERROR,
            node_id="operator",
            # The run's input failed its model: its message, not a code traceback.
            message=exc.error
            if input_invalid
            else str(exc)
            if isinstance(exc, _PreparationTimeoutError)
            else f"Workflow preparation failed: {exc}",
        )
        with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.status in TERMINAL_RUN_STATUSES:
                notifications = None
            else:
                # A machine run goes on: its host holds a failed entry for a retry, and a
                # reaction or exit hook that fails is reported on its own line only.
                machine = isinstance(handle, _MachineRunHandle)
                if not machine:
                    run.status = RunStatus.CANCELLED if cancelled else RunStatus.FAILED
                    run.ended_at = time.time()
                hook = machine and handle.machine_state_entry.hook is not None
                if code is not None and not cancelled and not hook:
                    run.error_code = code
                    run.error_message = summary
                log_entry = None
                if not cancelled:
                    self._append_log_locked(run, entry)
                    log_entry = entry
                notifications = self._publish_run_locked(run, log_entry=log_entry)
            self._active_runs.pop(run_id, None)
        handle.cancel_event.set()
        handle.publication_event.set()
        handle.start_event.set()
        _teardown_process_group(handle.process, handle.windows_job)
        self._result_store.discard(handle.result_bundle)
        _close_run_controls(handle)
        _close_event_queue(handle.event_queue)
        if notifications is not None:
            self._wait_for_notifications(notifications)
        self._refresh_ended(run_id)
        if isinstance(handle, _MachineRunHandle):
            cause = exc.error if isinstance(exc, _PreparationFailedError) else str(exc)
            self._machine_host.queue.put(
                handle.finished("failed", error=None if cancelled else cause)
            )

    def wait_control(self, run_id: str, request: WaitControlRequest) -> WaitControlResponse:
        with self._lock:
            if run_id not in self._runs:
                raise WaitRefusalError("unknown_run", 404)
            live = run_id in self._active_runs
        if request.kind == "decision":
            # An answer to a decision state of a machine goes to the machine's owner:
            # no coordinator runs while it waits. At most two row reads per request.
            with self._state_store.transaction() as connection:
                machine = MachinesTable.load(connection, run_id)
                owned = machine is not None and names_decision_state(
                    connection, machine, request.address, live=live
                )
            if owned:
                return self._machine_host.decide(run_id, request)
        with self._lock:
            closed = self._runs[run_id].status in TERMINAL_RUN_STATUSES
            if closed or (
                self._runs[run_id].status == RunStatus.WAITING
                and run_id not in self._active_runs
            ):
                with self._state_store.transaction() as connection:
                    return WaitsTable.read(connection, run_id, request)
            controls = self._wait_controls.get(run_id)
            with self._state_store.transaction() as connection:
                machine = MachinesTable.load(connection, run_id)
                if machine is not None and request.kind != "list":
                    replay = connection.execute(
                        "SELECT 1 FROM wait_receipts WHERE run_id=? AND scope=? "
                        "AND address=? AND idempotency_key=?",
                        (run_id, request.kind, request.address, request.idempotency_key),
                    ).fetchone()
                    if replay is not None:
                        return WaitsTable.read(connection, run_id, request)
                stored = (
                    WaitsTable.read(connection, run_id, request)
                    if machine is not None and request.kind == "list"
                    else None
                )
                stored_count = (
                    connection.execute(
                        "SELECT COUNT(*) FROM wait_decisions WHERE run_id=?", (run_id,)
                    ).fetchone()[0]
                    if stored is not None
                    else 0
                )
            if controls is None:
                if stored is not None:
                    return stored
                raise WaitRefusalError("coordinator_unavailable", 503)
            finished_cards = controls.final_snapshot is not None
        if stored is None:
            return controls.request(request)
        if stored.next_offset is not None or finished_cards:
            return stored
        available = request.limit - len(stored.waits)
        if available <= 0:
            # A subsequent page can inspect live state entry waits without losing the
            # stored prefix.
            return stored.model_copy(update={"next_offset": request.offset + request.limit})
        live = controls.request(
            request.model_copy(
                update={"offset": max(0, request.offset - stored_count), "limit": available}
            )
        )
        return WaitControlResponse(
            waits=stored.waits + live.waits,
            next_offset=stored_count + live.next_offset
            if live.next_offset is not None
            else None,
        )

    def run_links(self, run_id: str) -> dict[str, list[RunLink]]:
        if self.get_run(run_id) is None:
            raise KeyError(run_id)
        with self._state_store.transaction() as connection:
            return {
                "parents": RunCallsTable.links(connection, run_id, parents=True),
                "children": RunCallsTable.links(connection, run_id, parents=False),
            }

    def cancel_run(self, run_id: str) -> None:
        run = self.get_run(run_id)
        if run is None or run.status in TERMINAL_RUN_STATUSES:
            return
        with self._state_store.transaction() as connection:
            children = RunCallsTable.links(connection, run_id, parents=False)
        self._cancel_run_process(run_id)
        with self._state_store.transaction() as connection:
            machine = MachinesTable.load(connection, run_id)
        if machine is not None:
            self._machine_host.cancel(run_id)
        for link in children:
            if link.created and link.child_run_id != run_id:
                self.cancel_run(link.child_run_id)

    def _cancel_run_process(self, run_id: str) -> None:
        with self._lock:
            handle = self._active_runs.get(run_id)
            run = self._runs.get(run_id)
            if handle is not None:
                already_requested = handle.cancel_event.is_set()
                handle.cancel_event.set()
                handle.start_event.set()
            else:
                already_requested = True
            if (
                run is None
                or run.status
                not in {
                    RunStatus.REQUESTING,
                    RunStatus.PENDING,
                    RunStatus.RUNNING,
                }
                and handle is None
            ):
                return
        if handle is not None and not already_requested:
            if handle.cancel_writer is not None:
                try:
                    handle.cancel_writer.send_bytes(b"cancel")
                except (BrokenPipeError, OSError):
                    pass  # The coordinator already exited; teardown below owns cleanup.
            threading.Thread(
                target=self._force_cancel_after_grace,
                args=(run_id, handle),
                name=f"avalanche-cancel-{run_id}",
                daemon=True,
            ).start()

    def on_run_update(self, callback: Callable[[RunState], None]) -> None:
        with self._lock:
            self._run_callbacks.append(callback)

    def on_log(self, callback: Callable[[LogEntry], None]) -> None:
        with self._lock:
            self._log_callbacks.append(callback)

    def on_detail_update(self, callback: Callable[[DetailUpdate], None]) -> None:
        with self._lock:
            self._detail_callbacks.append(callback)

    def start_stream(self) -> None:
        """In-process callbacks are already live once registered."""

    def subscribe_operator_updates(
        self, operator_instance_id: str = "", after_sequence: int = 0
    ) -> queue.Queue:
        """Atomically replay retained updates or require a structural reset."""
        subscription: queue.Queue = queue.Queue(maxsize=self._subscriber_queue_capacity)
        with self._lock:
            history_floor, latest_sequence = self._history_bounds_locked()
            epoch_is_stale = operator_instance_id != self._operator_instance_id and (
                bool(operator_instance_id) or after_sequence != 0
            )
            cursor_is_stale = (
                after_sequence > latest_sequence or after_sequence < history_floor - 1
            )
            replay = [
                update for update in self._stream_history if update.sequence > after_sequence
            ]
            if (
                epoch_is_stale
                or cursor_is_stale
                or len(replay) > self._subscriber_queue_capacity
            ):
                subscription.put_nowait(self._update_reset_locked())
                return subscription

            for update in replay:
                subscription.put_nowait(
                    OperatorUpdateEnvelope(
                        operator_instance_id=self._operator_instance_id,
                        update=update,
                    )
                )
            self._update_subscribers.append(subscription)
        return subscription

    def _history_bounds_locked(self) -> tuple[int, int]:
        latest_sequence = self._sequence
        history_floor = (
            self._stream_history[0].sequence if self._stream_history else latest_sequence + 1
        )
        return history_floor, latest_sequence

    def _update_reset_locked(self) -> OperatorUpdateEnvelope:
        history_floor, latest_sequence = self._history_bounds_locked()
        return OperatorUpdateEnvelope(
            operator_instance_id=self._operator_instance_id,
            reset_required=ResetRequired(
                history_floor=history_floor,
                latest_sequence=latest_sequence,
            ),
        )

    def unsubscribe_operator_updates(self, subscription: queue.Queue) -> None:
        with self._lock:
            self._update_subscribers = [
                item for item in self._update_subscribers if item is not subscription
            ]

    def close(self) -> None:
        """Stop services boundedly and drain accepted notifications in order."""
        with self._lock:
            first_close = not self._closed
            self._closed = True
            handles = list(self._active_runs.items())
        if first_close:
            self._watcher_stop.set()
            self._table_cleanup_stop.set()
            self._result_load_stop.set()
            self._scheduler.stop()
            if hasattr(self, "_machine_host"):
                self._machine_host.close()
            self._webhooks.close()
            self._logins.close()
            if self._watcher_thread is not None:
                self._watcher_thread.join(timeout=2.0)
            if self._table_cleanup_thread is not None:
                self._table_cleanup_thread.join(timeout=2.0)
            self._evaluation_workers.close()

        # Stopping an operator is not a request to cancel its runs. In particular,
        # a parked call has no executing step: keep its durable wait and receipts
        # untouched so startup takes exactly the same recovery path as a crash.
        # Quiesce coordinators without sending the user-cancellation protocol.
        for _, handle in handles:
            _teardown_process_group(handle.process, handle.windows_job)

        delayed_drains = []
        drain_deadline = time.monotonic() + 2.0
        current_thread = threading.current_thread()
        for _, handle in handles:
            preparation = handle.preparation_thread
            if preparation is not None and preparation is not current_thread:
                preparation.join(timeout=max(0.0, drain_deadline - time.monotonic()))
        for run_id, handle in handles:
            drain = handle.drain_thread
            if drain is not None and drain is not current_thread:
                drain.join(timeout=max(0.0, drain_deadline - time.monotonic()))
            if drain is not None and drain.is_alive():
                delayed_drains.append((run_id, handle))
                continue
            with self._lock:
                if self._active_runs.get(run_id) is handle:
                    self._active_runs.pop(run_id, None)
        if first_close:
            self._begin_notification_shutdown(tuple(delayed_drains))
            # Runs are stopped, so no coordinator still reads a staged input file.
            self._input_files.close()
            self._schedule_input_files.close()
            self._step_outputs.close()
            self._frame_lake.close()

    def _forget_run_details_locked(self, run: RunState) -> None:
        """Drop a removed run's detail counters and protocol checks from memory.

        Its stored rows go with its ``runs`` row.
        """
        self._release_evidence_checks_locked(run.run_id)
        self._last_log_sequences.pop(run.run_id, None)
        self._run_log_bytes.pop(run.run_id, None)
        self._run_detail_bytes.pop(run.run_id, None)
        for node_id in run.nodes:
            key = (run.run_id, node_id)
            self._last_agent_event_sequences.pop(key, None)
            self._last_classifier_event_sequences.pop(key, None)
            self._node_detail_bytes.pop(key, None)
            self._trace_descriptors.pop(key, None)
            self._trace_errors.pop(key, None)

    def _release_evidence_checks_locked(self, run_id: str) -> None:
        """Release the checks that guard evidence from a run's coordinator."""
        self._classifier_invocations.pop(run_id, None)
        for checks in (
            self._agent_invocation_sequences,
            self._agent_invocation_runtimes,
            self._agent_finished_invocations,
        ):
            for key in [key for key in checks if key[0] == run_id]:
                del checks[key]

    def _begin_notification_shutdown(
        self,
        delayed_drains: tuple[tuple[str, _RunHandle], ...],
    ) -> None:
        if not delayed_drains:
            self._stop_notification_dispatcher()
            self._release_storage()
            return
        shutdown_thread = threading.Thread(
            target=self._finish_notification_shutdown,
            args=(delayed_drains,),
            name="avalanche-notification-shutdown",
            daemon=True,
        )
        with self._lock:
            self._notification_shutdown_thread = shutdown_thread
        shutdown_thread.start()

    def _finish_notification_shutdown(
        self,
        delayed_drains: tuple[tuple[str, _RunHandle], ...],
    ) -> None:
        for run_id, handle in delayed_drains:
            drain = handle.drain_thread
            if drain is not None:
                drain.join()
            with self._lock:
                if self._active_runs.get(run_id) is handle:
                    self._active_runs.pop(run_id, None)
        self._stop_notification_dispatcher()
        self._release_storage()

    def _release_storage(self) -> None:
        # Runs after the last drain thread, so no writer outlives the state lock.
        try:
            self._close_result_store()
        except BaseException as failure:
            try:
                self._state_store.close()
            except Exception as exc:
                failure.add_note(f"Operator state store close also failed: {exc}")
            raise
        self._state_store.close()

    def _close_result_store(self) -> None:
        self._result_store.close()

    def _start_notification_dispatcher(self) -> None:
        notification_thread = threading.Thread(
            target=self._notification_loop,
            name="avalanche-notifications",
            daemon=True,
        )
        self._notification_thread = notification_thread
        notification_thread.start()

    def _stop_notification_dispatcher(self) -> None:
        with self._lock:
            if self._notification_stop_enqueued:
                return
            self._notification_stop_enqueued = True
            notification_thread = self._notification_thread
            if notification_thread is None or notification_thread.ident is None:
                return
            self._notification_queue.put_nowait(None)
        if threading.current_thread() is not notification_thread:
            notification_thread.join(timeout=2.0)

    def _start_table_cleanup(self) -> None:
        self._table_cleanup_thread = threading.Thread(
            target=self._table_cleanup_loop, name="avalanche-table-cleanup", daemon=True
        )
        self._table_cleanup_thread.start()

    def _table_cleanup_loop(self) -> None:
        """Sweep table files, expired workspaces and deleted ones' files until close.

        Runs now and every ten minutes.

        A failed sweep is logged and the next one retries: every sweep decides from
        the catalog rows alone, so nothing is lost by skipping one.
        """
        while True:
            try:
                cleaned = self._tables.cleanup(datetime.now(UTC))
                if cleaned.files:
                    logger.info(
                        "Table cleanup deleted %d replaced files (%d bytes)",
                        cleaned.files,
                        cleaned.bytes,
                    )
            except Exception:
                logger.exception("Table cleanup sweep failed; the next sweep retries")
            try:
                workspaces = LocalWorkspaceStore()
                if expired := workspaces.expire(time.time()):
                    logger.info("Deleted %d expired workspaces", len(expired))
                removed = workspaces.sweep(time.time())
                if removed:
                    logger.info("Workspace cleanup deleted %d unused files", removed)
            except Exception:
                logger.exception("Workspace cleanup sweep failed; the next sweep retries")
            if self._table_cleanup_stop.wait(_TABLE_CLEANUP_INTERVAL_SECONDS):
                return

    def _start_watcher(self) -> None:
        self._watcher_thread = threading.Thread(
            target=self._watch_loop, name="avalanche-watcher", daemon=True
        )
        self._watcher_thread.start()
        if not self._watcher_ready.wait(timeout=2.0):
            self._watcher_stop.set()
            self._watcher_thread.join(timeout=2.0)
            raise RuntimeError("Workflow watcher did not become ready")
        failure = self.wait_for_failure(timeout=0)
        if failure is not None:
            raise failure

    def _watch_loop(self) -> None:
        try:
            for changed_files in self._source_changes():
                self._watcher_ready.set()
                if not changed_files:
                    continue
                try:
                    self._refresh_workflows(changed_files)
                except WorkflowDiscoveryError as exc:
                    # An edit can temporarily fail discovery. The registry keeps
                    # diagnostics/last-valid definitions; a later edit repairs it.
                    logger.warning(
                        "Workflow reload unavailable: %s", _bound_reload_log_text(str(exc))
                    )
                self._machine_host.queue.put(CatalogReloaded())
        except Exception as exc:
            self._record_fatal_error(exc)
            logger.error("Workflow watcher failed: %s", exc)
        finally:
            self._watcher_ready.set()
            logger.info("Workflow watcher stopped")

    def _source_changes(self) -> Iterator[tuple[str, ...]]:
        """Watch the live source; an empty tuple means nothing changed for a moment."""
        from watchfiles import watch

        source_roots = self._registry.source_roots()
        state_paths = self._state_paths()

        def keep(path: str) -> bool:
            return is_watch_path_included(path, source_roots) and not _is_within(
                Path(path).resolve(), state_paths
            )

        logger.info("Workflow watcher started: roots=%s", tuple(map(str, source_roots)))
        for changes in watch(
            *source_roots,
            stop_event=self._watcher_stop,
            watch_filter=lambda _, path: keep(path),
            rust_timeout=50,
            yield_on_timeout=True,
        ):
            yield tuple(sorted(path for _, path in changes))

    def _state_paths(self) -> tuple[Path, ...]:
        """The state database files and the folders beside it, which the operator
        writes itself, so a database inside a watched source root never triggers a
        reload."""
        database = self._state_store.path
        if database is None:
            return ()
        database = database.resolve()
        folder = database.parent
        return (
            *(Path(f"{database}{suffix}") for suffix in ("", "-wal", "-shm", "-journal")),
            folder / RESULTS_DIRECTORY,
            folder / INPUT_FILE_FOLDER_NAME,
            folder / SCHEDULE_INPUT_FOLDER_NAME,
            folder / WORKSPACE_FOLDER_NAME,
            folder / STEP_OUTPUT_FOLDER_NAME,
            folder / LAKE_FOLDER_NAME,
        )

    def _record_fatal_error(self, error: Exception) -> None:
        with self._lock:
            if self._closed or self._fatal_error is not None:
                return
            self._fatal_error = error
            self._fatal_error_ready.set()
        self._watcher_stop.set()

    def _refresh_workflows(self, changed_files: tuple[str, ...] = ()) -> None:
        self._publish_workflow_reload_status(reloading=True)
        try:
            self._reload_workflow_catalog(changed_files)
        finally:
            self._publish_workflow_reload_status(reloading=False)

    def _reload_workflow_catalog(self, changed_files: tuple[str, ...] = ()) -> None:
        previous = self._registry.view
        try:
            self._install_workflow_catalog(previous, changed_files)
        except WorkflowDiscoveryError:
            # The last valid flows stay; what stopped the reload is news to open clients.
            rejected = self._registry.view
            if rejected is not previous:
                self._publish_catalog(rejected)
            raise

    def _install_workflow_catalog(
        self, previous: CatalogView, changed_files: tuple[str, ...]
    ) -> None:
        logger.info(
            "Workflow reload started: revision=%d changed_files=%s",
            previous.revision,
            changed_files,
        )
        # Publishing descriptors and replacing schedules are one logical update.
        # Otherwise an old cron can resolve newly-published same-ID source in the
        # small window between these two operations.
        with self._scheduler.reconciliation_boundary():
            view = (
                self._registry.rescan(changed_files, validate=routes_for)
                if changed_files
                else self._registry.rescan(validate=routes_for)
            )
            raise_for_discovery_diagnostics(view.diagnostics)
            if view is previous:
                logger.info(
                    "Workflow reload unchanged: revision=%d",
                    previous.revision,
                )
                return
            try:
                self._scheduler.reconcile(view.by_id.values())
                self._reconcile_webhooks(view.by_id.values())
                self._index_dataflow_inputs()
            except (NonRetryableError, OSError) as exc:
                self._registry.restore_view(view, previous)
                if isinstance(exc, OSError):
                    self._scheduler.reconcile(previous.by_id.values())
                self._reconcile_webhooks(previous.by_id.values())
                message = (
                    "Workflow reload reconciliation failed: "
                    f"{_bound_reload_log_text(f'{type(exc).__name__}: {exc}')}"
                )
                logger.error("%s", message)
                raise RuntimeError(message) from exc
        self._publish_catalog(view)
        logger.info(
            "Workflow reload succeeded: revision=%d->%d workflows=%d",
            previous.revision,
            view.revision,
            len(view.by_id),
        )

    def _reconcile_webhooks(self, descriptors) -> None:
        routes = routes_for(tuple(descriptors))
        self._webhooks.reconcile(routes)
        self._webhook_routes = routes

    def _await_prepared(
        self, handle: _RunHandle
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        return (
            self._await_preparation_event(handle, frozenset({"prepared"})),
            handle.early_events,
        )

    def _await_preparation_event(
        self, handle: _RunHandle, awaited: frozenset[str]
    ) -> dict[str, Any]:
        deadline = time.monotonic() + self._prepare_timeout
        while time.monotonic() < deadline:
            try:
                event = handle.event_queue.get(timeout=0.1)
            except queue.Empty:
                if handle.cancel_event.is_set():
                    raise RuntimeError("Run preparation cancelled")
                if not handle.process.is_alive():
                    raise RuntimeError(
                        f"Run coordinator exited during preparation (exit code "
                        f"{handle.process.exitcode})"
                    )
                continue
            event_type = _validate_preparation_event(event)
            if event_type in awaited:
                return event
            if event_type == "prepare_failed":
                raise _PreparationFailedError(event["error"], event["traceback"], event["code"])
            handle.early_events.append(event)
        raise _PreparationTimeoutError(
            f"Loading {handle.module_file} took longer than {self._prepare_timeout:g} s; "
            "start the operator with a larger --prepare-timeout"
        )

    @staticmethod
    def _run_from_prepared(
        run_id: str,
        workflow_id: str,
        catalog_display_name: str,
        triggered_by: TriggerKind,
        triggered_at: float,
        prepared: dict[str, Any],
    ) -> RunState:
        display_name = prepared.get("display_name") or catalog_display_name
        node_ids = tuple(prepared["node_ids"])
        topology = WorkflowTopology(
            map_specs=tuple(
                (key, MapSpec.model_validate_json(json.dumps(value), strict=True))
                for key, value in prepared.get("map_specs", {}).items()
            ),
            node_ids=node_ids,
            graph=tuple(
                (node_id, tuple(prepared["graph"].get(node_id, ()))) for node_id in node_ids
            ),
            node_types=tuple(
                (node_id, prepared["node_types"][node_id]) for node_id in node_ids
            ),
            display_names=tuple(
                (node_id, prepared["display_names"][node_id]) for node_id in node_ids
            ),
            agent_field_schemas_json=tuple(
                (node_id, prepared["agent_field_schemas_json"][node_id])
                for node_id in node_ids
                if node_id in prepared["agent_field_schemas_json"]
            ),
            agent_instruction_lines=tuple(
                (node_id, prepared["agent_instruction_lines"][node_id])
                for node_id in node_ids
                if node_id in prepared["agent_instruction_lines"]
            ),
            agent_runtime_kinds=tuple(
                (node_id, prepared["agent_runtime_kinds"][node_id])
                for node_id in node_ids
                if node_id in prepared["agent_runtime_kinds"]
            ),
            agent_models=tuple(
                (node_id, prepared["agent_models"][node_id])
                for node_id in node_ids
                if node_id in prepared["agent_models"]
            ),
            standard_step_docstring_lines=tuple(
                (node_id, prepared["standard_step_docstring_lines"][node_id])
                for node_id in node_ids
                if node_id in prepared["standard_step_docstring_lines"]
            ),
            classifier_metadata_json=tuple(
                _classifier_metadata_mapping(prepared["classifier_metadata_json"]).items()
            ),
            evaluation_metadata_json=tuple(
                _evaluation_metadata_mapping(prepared["evaluation_metadata_json"]).items()
            ),
            step_interface_json=tuple(
                (node_id, prepared["step_interface_json"][node_id]) for node_id in node_ids
            ),
            input_declaration_json=prepared["input_declaration_json"],
        )
        run = RunState(
            run_id=run_id,
            flow_name=display_name,
            workflow_id=workflow_id,
            workflow_display_name=display_name,
            topology=topology,
            status=RunStatus.PENDING,
            triggered_by=triggered_by,
            triggered_at=triggered_at,
            input=(
                None
                if prepared["input"] is None
                else RunInput(
                    values_json=prepared["input"]["values_json"],
                    supplied_fields=tuple(prepared["input"]["supplied_fields"]),
                )
            ),
            run_name=prepared["run_name"],
        )
        for node_id in node_ids:
            run.nodes[node_id] = NodeState(
                node_id=node_id,
                name=prepared["display_names"][node_id],
                node_type=prepared["node_types"][node_id],
            )
        return run

    def _drain_run_events(
        self,
        run_id: str,
        handle: _RunHandle,
        buffered_events: list[dict[str, Any]],
    ) -> None:
        handle.publication_event.wait()
        terminal = False
        pending = list(buffered_events)
        dead_polls = 0
        try:
            while not terminal and not self._closed:
                if pending:
                    event = pending.pop(0)
                else:
                    try:
                        event = handle.event_queue.get(timeout=0.1)
                        dead_polls = 0
                    except queue.Empty:
                        if self._closed:
                            break
                        if handle.process.is_alive():
                            continue
                        dead_polls += 1
                        if dead_polls < 3:
                            continue
                        self._finish_exited_run(run_id, handle)
                        break
                if self._closed:
                    break
                try:
                    if _is_provisional_success_event(event):
                        _validate_run_event(event)
                        try:
                            quiesced = _teardown_process_group(
                                handle.process,
                                handle.windows_job,
                                wait_before_term=2.0,
                            )
                        except Exception as exc:
                            raise _CoordinatorProtocolError(
                                "worker process-group quiescence failed"
                            ) from exc
                        if not quiesced:
                            raise _CoordinatorProtocolError(
                                "worker process group could not be quiesced"
                            )
                        natural_exitcode = getattr(
                            quiesced,
                            "natural_exitcode",
                            None,
                        )
                        if natural_exitcode not in {None, 0}:
                            raise _CoordinatorProtocolError(
                                "coordinator exited unsuccessfully after provisional success"
                            )
                        handle.success_quiesced = True
                        if not handle.cancel_event.is_set():
                            late_event = _event_after_provisional_success(handle.event_queue)
                            if late_event is not None:
                                raise _CoordinatorProtocolError(
                                    "coordinator emitted an event after provisional success"
                                )
                    terminal = self._apply_event(run_id, handle, event)
                except _CoordinatorProtocolError as exc:
                    self._finish_protocol_fault(run_id, handle, event, exc)
                    break
        finally:
            try:
                if not _teardown_process_group(
                    handle.process,
                    handle.windows_job,
                    wait_before_term=2.0,
                ):
                    raise RuntimeError("Run process group is still alive; uploads kept")
            except Exception:
                logger.exception("Run coordinator cleanup failed for %s", run_id)
            else:
                try:
                    self._tables.reap_uploads(run_id)
                except (OSError, sqlite3.Error) as error:
                    self._record_fatal_error(error)
                    raise
            finally:
                with self._lock:
                    self._active_runs.pop(run_id, None)
                    # The coordinator is gone: no more evidence can arrive for this run.
                    self._release_evidence_checks_locked(run_id)
                _close_run_controls(handle)
                _close_event_queue(handle.event_queue)
                if self._closed and not terminal:
                    self._result_store.discard(handle.result_bundle)
                if (
                    isinstance(handle, _MachineRunHandle)
                    and handle.state_entry_finished is not None
                    and not self._closed
                ):
                    self._machine_host.queue.put(handle.state_entry_finished)
                self._refresh_ended(run_id)
                if not self._closed:
                    # The run's commits may have inserted on_commit trigger rows.
                    self._drain_dataflow_triggers()

    def _apply_event(
        self,
        run_id: str,
        handle: _RunHandle,
        event: dict[str, Any],
    ) -> bool:
        event_type = _validate_run_event(event, validate_result=False)
        if event_type == "step_result":
            payload = EncodedWorkflowResult(value_json=event["value_json"])
            entry = (
                handle.machine_state_entry.entry if isinstance(handle, _MachineRunHandle) else 0
            )
            with self._state_store.transaction() as connection:
                StepResultTable.put(
                    connection, run_id, entry, event["node_id"], payload.value_json
                )
            return False
        if event_type == "machine_step":
            from .machine_host import MachineStep
            from .machine_steps import MachineStepRequest, MachineStepResponse

            request = MachineStepRequest.model_validate_json(event["request_json"])
            reply = Future()
            self._machine_host.queue.put(MachineStep(request, reply))

            def deliver(future):
                try:
                    response = MachineStepResponse(
                        node_id=request.node_id, output=future.result()
                    )
                except Exception as exc:
                    # Host-operation exceptions cross the coordinator pipe as failures.
                    response = MachineStepResponse(node_id=request.node_id, error=str(exc))
                if handle.controls is None or handle.controls.machine_writer is None:
                    raise _CoordinatorProtocolError("Missing machine reply pipe")
                try:
                    # A completed future may deliver on this observer while a later
                    # response delivers on the host owner; frame writes must serialize.
                    with handle.controls.machine_lock:
                        handle.controls.machine_writer.send_bytes(
                            response.model_dump_json().encode()
                        )
                except (BrokenPipeError, OSError):
                    pass  # Cancellation or operator shutdown already stopped the coordinator.

            reply.add_done_callback(deliver)
            return False
        if event_type == "wait_snapshot":
            snapshot = FinalWaitSnapshot.model_validate_json(event["snapshot"])
            with self._lock:
                controls = self._wait_controls[run_id]
                with controls.lock:
                    if controls.final_snapshot is not None:
                        raise _CoordinatorProtocolError("duplicate final wait snapshot")
                    with self._state_store.transaction() as connection:
                        WaitsTable.finish(connection, run_id, snapshot, controls.receipts)
                    controls.final_snapshot = snapshot
            return False
        if event_type == "evaluation_submitted":
            self._submit_evaluation(
                run_id, event["node_id"], EvaluationRequest.model_validate(event["submission"])
            )
            return False
        classifier_invocation = (
            _classifier_invocation_from_payload(event["event"])
            if event_type == "classifier_evidence"
            else None
        )
        terminal = event_type == "terminal"
        result_manifest_sha256 = (
            _result_manifest_digest_from_event(event)
            if terminal and event["status"] == "success"
            else None
        )
        if result_manifest_sha256 is not None and not handle.success_quiesced:
            raise _CoordinatorProtocolError(
                "workflow success was not quiesced before result validation"
            )
        cancelled_result = result_manifest_sha256 is not None and handle.cancel_event.is_set()
        stored_result: StoredWorkflowResult | None = None
        result_value_json: str | None = None
        try:
            if result_manifest_sha256 is not None and not cancelled_result:
                stored_result, result_value_json = self._result_store.accept_with_value(
                    handle.result_bundle,
                    result_manifest_sha256,
                    cancel_signal=handle.cancel_event,
                )
        except ResultPublicationCancelledError:
            cancelled_result = True
            stored_result = None
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise _CoordinatorProtocolError(
                f"invalid workflow result publication: {exc}"
            ) from exc
        if terminal and stored_result is None:
            self._result_store.discard(handle.result_bundle)
        if terminal and isinstance(handle, _MachineRunHandle):
            outcome = json.loads(event.get("machine_outcome_json", "null"))
            handle.state_entry_finished = handle.finished(
                event["status"],
                outcome["output"] if outcome is not None else None,
                outcome["event"] if outcome is not None else None,
            )
            if stored_result is not None and result_value_json is not None:
                entry = handle.machine_state_entry.entry
                hook = handle.machine_state_entry.hook
                with self._state_store.transaction() as connection:
                    StepResultTable.put(
                        connection,
                        run_id,
                        entry,
                        # The return of the entry hook, of "entry N, reaction M" or of
                        # "entry N, exit".
                        ""
                        if hook is None
                        else exit_result_node(entry)
                        if hook.hook == "exit"
                        else reaction_result_node(entry, hook.number),
                        result_value_json,
                    )
                if handle.machine_state_entry.spec.states[
                    handle.machine_state_entry.state
                ].final:
                    with self._state_store.transaction() as connection:
                        RunResultTable.insert(connection, run_id, stored_result)
                else:
                    self._result_store.discard(stored_result)
            return True

        discard_stored_result = False
        recorded_result = False
        saved_output: SavedOutputRecord | None = None
        reused_output: ReusedOutputRecord | None = None
        try:
            with self._lock:
                run = self._runs.get(run_id)
                if run is None:
                    discard_stored_result = stored_result is not None
                else:
                    reducer = self._summary_reducers.get(run_id)
                    if reducer is None:
                        reducer = self._summary_reducers[run_id] = _SummaryReducer()
                    summary_changed = False
                    terminal_reason: str | None = None
                    changed_node_ids: tuple[str, ...] = ()
                    status_node_ids: tuple[str, ...] | None = None
                    trace_node_ids: tuple[str, ...] = ()
                    finalized_traces: dict[str, bytes] = {}
                    agent_events: dict[str, AgentEvent] = {}
                    classifier_events: dict[str, ClassifierEvent] = {}
                    log_entry: LogEntry | None = None
                    mutated = False

                    if event_type == "running":
                        if run.status != RunStatus.CANCELLED:
                            run.status = RunStatus.RUNNING
                            run.started_at = event["timestamp"]
                            summary_changed = True
                            mutated = True
                    elif event_type in {"wait_armed", "wait_resolved"}:
                        if run.status in TERMINAL_RUN_STATUSES:
                            return False  # Cancellation can race already queued wait events.
                        node_id = event["node_id"]
                        owner = node_id if node_id in run.nodes else node_id.split("[", 1)[0]
                        if owner not in run.nodes:
                            raise _CoordinatorProtocolError("wait references unpublished node")
                        counts = list(run.open_waits)
                        if event_type == "wait_armed":
                            if node_id in reducer.wait_kinds:
                                raise _CoordinatorProtocolError("wait armed twice")
                            kind = event["kind"]
                            reducer.wait_kinds[node_id] = kind
                            counts[WAIT_KIND_SLOT[kind]] += 1
                            previous = reducer.wait_owners.get(owner, 0)
                            reducer.wait_owners[owner] = previous + 1
                            if previous == 0 and owner in reducer.running_nodes:
                                run.running_outside_wait -= 1
                                run.stop_step_clock(run.nodes[owner], time.time())
                        else:
                            kind = reducer.wait_kinds.pop(node_id)
                            counts[WAIT_KIND_SLOT[kind]] -= 1
                            remaining = reducer.wait_owners[owner] - 1
                            if remaining:
                                reducer.wait_owners[owner] = remaining
                            else:
                                del reducer.wait_owners[owner]
                                if owner in reducer.running_nodes:
                                    run.running_outside_wait += 1
                                    if owner not in reducer.groups:
                                        run.nodes[owner].clock_from = time.time()
                        run.open_waits = (counts[0], counts[1], counts[2], counts[3], counts[4])
                        summary_changed = True
                        mutated = True
                    elif event_type == "nodes_expanded":
                        try:
                            expansion = NodesExpanded.model_validate_json(
                                event["expansion"], strict=True
                            )
                            changed_node_ids = expand_run(run, expansion)
                        except ValueError as exc:
                            raise _CoordinatorProtocolError("invalid nodes expansion") from exc
                        reducer.groups.add(expansion.parent)
                        run.nodes[expansion.parent].clock_from = None
                        status_node_ids = ()
                        mutated = True
                    elif event_type == "node_reused":
                        reused_output = ReusedOutputRecord.model_validate_json(
                            event["reused_output"]
                        )
                        node = run.nodes.get(reused_output.node_id)
                        if node is None:
                            raise _CoordinatorProtocolError(
                                "node event references unpublished node "
                                f"{_bounded_ascii(reused_output.node_id)}"
                            )
                        if run.status != RunStatus.CANCELLED:
                            node.status = NodeStatus.REUSED
                            node.reused_from_run_id = reused_output.source_run_id
                            changed_node_ids = (node.node_id,)
                            status_node_ids = changed_node_ids
                            mutated = True
                    elif event_type == "node_retrying":
                        node = run.nodes.get(event["node_id"])
                        if node is None:
                            raise _CoordinatorProtocolError(
                                "node event references unpublished node "
                                f"{_bounded_ascii(event['node_id'])}"
                            )
                        if run.status != RunStatus.CANCELLED:
                            # The next attempt starts with its own node_started.
                            run.stop_step_clock(node, event["timestamp"])
                            summary_changed = True
                            node.retry = StepRetry(
                                attempt=event["attempt"],
                                max_attempts=event["max_attempts"],
                                last_attempt_error=event["error"],
                            )
                            changed_node_ids = (node.node_id,)
                            status_node_ids = changed_node_ids
                            mutated = True
                    elif event_type.startswith("node_"):
                        node = run.nodes.get(event["node_id"])
                        if node is None:
                            raise _CoordinatorProtocolError(
                                "node event references unpublished node "
                                f"{_bounded_ascii(event['node_id'])}"
                            )
                        # A resumed rerun restores its reused steps as finished; they
                        # stay reused.
                        restored_reuse = (
                            event_type == "node_succeeded" and node.status == NodeStatus.REUSED
                        )
                        if run.status != RunStatus.CANCELLED and not restored_reuse:
                            status = {
                                "node_started": NodeStatus.RUNNING,
                                "node_succeeded": NodeStatus.SUCCESS,
                                "node_failed": NodeStatus.FAILED,
                                "node_skipped": NodeStatus.SKIPPED,
                            }[event_type]
                            if node.node_id in reducer.running_nodes:
                                reducer.running_nodes.remove(node.node_id)
                                if node.node_id not in reducer.wait_owners:
                                    run.running_outside_wait -= 1
                            if status == NodeStatus.RUNNING:
                                reducer.running_nodes.add(node.node_id)
                                if node.node_id not in reducer.wait_owners:
                                    run.running_outside_wait += 1
                            if status == NodeStatus.FAILED:
                                reducer.failure_node = node.node_id
                                run.error_code = "node_failed"
                                run.error_step = error_step(node.node_id)
                                run.error_message = error_message(
                                    "node_failed",
                                    node.node_id,
                                    error_type=event["error_type"],
                                    reason=event.get("error_code", "step_failed"),
                                )
                            elif reducer.failure_node == node.node_id:
                                reducer.failure_node = None
                                run.error_code = run.error_step = run.error_message = None
                            summary_changed = True
                            if status != NodeStatus.RUNNING:
                                run.stop_step_clock(node, event["timestamp"])
                            elif not (
                                node.node_id in reducer.groups
                                or node.node_id in reducer.wait_owners
                            ):
                                node.clock_from = event["timestamp"]
                            node.status = status
                            if status == NodeStatus.SUCCESS and "saved_output" in event:
                                saved_output = _saved_output_from_event(event)
                            if status == NodeStatus.RUNNING:
                                node.started_at = event["timestamp"]
                            else:
                                node.ended_at = event["timestamp"]
                                node.error = (
                                    event["error"] if status == NodeStatus.FAILED else None
                                )
                                node.error_code = (
                                    event.get("error_code")
                                    if status == NodeStatus.FAILED
                                    else None
                                )
                                node.skip_reason = (
                                    event["reason"] if status == NodeStatus.SKIPPED else None
                                )
                                if status == NodeStatus.SKIPPED:
                                    run.note_skip(node)
                            changed_node_ids = (node.node_id,)
                            status_node_ids = changed_node_ids
                            mutated = True
                    elif event_type in {"step_inputs", "step_output"}:
                        node = run.nodes.get(event["node_id"])
                        if node is None:
                            raise _CoordinatorProtocolError(
                                "step value event references unpublished node "
                                f"{_bounded_ascii(event['node_id'])}"
                            )
                        if run.status != RunStatus.CANCELLED:
                            node.step_io = _step_io_from_event(event_type, event, node.step_io)
                            changed_node_ids = (node.node_id,)
                            status_node_ids = changed_node_ids
                            mutated = True
                    elif event_type == "agent_evidence":
                        node_id = event["node_id"]
                        if node_id not in run.nodes:
                            raise _CoordinatorProtocolError(
                                "agent evidence references unpublished node "
                                f"{_bounded_ascii(node_id)}"
                            )
                        mutation = self._record_agent_evidence_event_locked(
                            run, node_id, event["event"]
                        )
                        if mutation is not None:
                            log_entry = mutation.entry
                            changed_node_ids = (node_id,)
                            trace_node_ids = (node_id,)
                            status_node_ids = ()
                            if mutation.agent_event is not None:
                                agent_events[node_id] = mutation.agent_event
                            if mutation.finalized_trace is not None:
                                finalized_traces[node_id] = mutation.finalized_trace
                            summary_changed = mutation.cost_changed
                            mutated = True
                    elif event_type == "classifier_evidence":
                        active_handle = self._active_runs.get(run_id)
                        if active_handle is not None and active_handle is not handle:
                            return False
                        if classifier_invocation is None:
                            raise _CoordinatorProtocolError(
                                "missing validated classifier invocation"
                            )
                        node_id = event["node_id"]
                        classifier_event = self._record_classifier_evidence_event_locked(
                            run, node_id, classifier_invocation
                        )
                        if classifier_event is not None:
                            classifier_events[node_id] = classifier_event
                            changed_node_ids = (node_id,)
                            status_node_ids = ()
                            mutated = True
                    elif event_type == "log":
                        if run.status in TERMINAL_RUN_STATUSES:
                            return False
                        log_node_id = event["node_id"]
                        if log_node_id not in run.nodes:
                            matches = (
                                node.node_id
                                for node in run.nodes.values()
                                if node.name == log_node_id
                            )
                            matched_node_id = next(matches, None)
                            if matched_node_id is not None and next(matches, None) is None:
                                log_node_id = matched_node_id
                        log_entry = LogEntry(
                            channel=event.get("channel"),
                            attempt=event.get("attempt"),
                            timestamp=datetime.fromtimestamp(event["timestamp"]),
                            level=_LEVEL_MAP.get(event["level"], LogLevel.INFO),
                            node_id=log_node_id,
                            message=event["message"],
                        )
                        self._append_log_locked(run, log_entry)
                        mutated = True
                    elif terminal:
                        if run.status != RunStatus.CANCELLED:
                            effective_status = (
                                "cancelled"
                                if event["status"] == "success"
                                and (cancelled_result or handle.cancel_event.is_set())
                                else event["status"]
                            )
                            if effective_status == "success" and any(
                                not invocation.terminal
                                for invocation in self._classifier_invocations.get(
                                    run_id, {}
                                ).values()
                            ):
                                raise _CoordinatorProtocolError(
                                    "workflow success has unfinished classifier invocations"
                                )
                            # Index the result before the run is marked successful. If
                            # it cannot be recorded, the run fails with the reason in
                            # its log instead of succeeding without a result.
                            record_failure: LogEntry | None = None
                            if stored_result is not None and effective_status == "success":
                                try:
                                    with self._state_store.transaction() as connection:
                                        RunResultTable.insert(connection, run_id, stored_result)
                                    recorded_result = True
                                except (sqlite3.Error, StateStoreError) as exc:
                                    effective_status = "failed"
                                    discard_stored_result = True
                                    record_failure = LogEntry(
                                        timestamp=datetime.now(),
                                        level=LogLevel.ERROR,
                                        node_id="operator",
                                        message=(
                                            "Could not record the workflow result in the "
                                            f"operator state database: {exc}"
                                        ),
                                    )
                            elif stored_result is not None:
                                discard_stored_result = True
                            # Skipped steps leave the run succeeded: skipped is a
                            # step state, and run.skips tags the run with them.
                            run.status = {
                                "success": RunStatus.SUCCESS,
                                "failed": RunStatus.FAILED,
                                "cancelled": RunStatus.CANCELLED,
                            }[effective_status]
                            if effective_status == "failed":
                                terminal_reason = (
                                    record_failure.message
                                    if record_failure is not None
                                    else event["error"]
                                )
                                if run.error_code is None:
                                    run.error_code = (
                                        "result_store_failed"
                                        if record_failure is not None
                                        else event.get("error_code", "coordinator_failed")
                                    )
                                    run.error_message = error_message(run.error_code)
                            if record_failure is not None:
                                try:
                                    self._append_log_locked(run, record_failure)
                                    log_entry = record_failure
                                except _CoordinatorProtocolError:
                                    # A full detail budget must not hide the failure.
                                    logger.error("%s", record_failure.message)
                        elif stored_result is not None:
                            discard_stored_result = True
                        run.ended_at = time.time()
                        changed_node_ids = self._skip_unfinished_nodes_locked(run)
                        status_node_ids = changed_node_ids
                        summary_changed = True
                        mutated = True

                    if not mutated:
                        return terminal
                    notifications = self._publish_run_locked(
                        run,
                        summary_changed=summary_changed,
                        nodes_expanded=event_type == "nodes_expanded",
                        changed_node_ids=changed_node_ids,
                        status_node_ids=status_node_ids,
                        trace_node_ids=trace_node_ids,
                        finalized_traces=finalized_traces,
                        agent_events=agent_events,
                        classifier_events=classifier_events,
                        log_entry=log_entry,
                        terminal_reason=terminal_reason,
                        saved_output=saved_output,
                        reused_output=reused_output,
                    )
        except BaseException as error:
            if stored_result is not None:
                try:
                    if recorded_result:
                        with self._state_store.transaction() as connection:
                            RunResultTable.delete(connection, run_id)
                    self._result_store.discard(stored_result)
                except Exception as cleanup_error:
                    error.add_note(f"Rejected workflow result cleanup failed: {cleanup_error}")
                    logger.exception("Rejected workflow result cleanup failed for %s", run_id)
            raise

        if discard_stored_result and stored_result is not None:
            self._result_store.discard(stored_result)
        if run is None:
            return terminal
        self._wait_for_notifications(notifications)
        return terminal

    def _record_agent_evidence_event(
        self,
        run: RunState,
        node_id: str,
        event_json: str,
    ) -> LogEntry | None:
        """Atomically validate, retain, and publish one agent event."""
        with self._lock:
            mutation = self._record_agent_evidence_event_locked(run, node_id, event_json)
            if mutation is None:
                return None
            finalized_traces = (
                {node_id: mutation.finalized_trace}
                if mutation.finalized_trace is not None
                else {}
            )
            notifications = self._publish_run_locked(
                run,
                summary_changed=mutation.cost_changed,
                changed_node_ids=(node_id,),
                status_node_ids=(),
                trace_node_ids=(node_id,),
                finalized_traces=finalized_traces,
                agent_events=(
                    {node_id: mutation.agent_event} if mutation.agent_event is not None else {}
                ),
                log_entry=mutation.entry,
            )
        self._wait_for_notifications(notifications)
        return mutation.entry

    def _record_agent_evidence_event_locked(
        self,
        run: RunState,
        node_id: str,
        event_json: str,
    ) -> _AgentEvidenceMutation | None:
        from avalanche.agent.live import (
            AGENT_EVIDENCE,
            AgentLiveEvent,
            AgentTraceFinished,
            AgentTraceUnavailable,
            TurnFinished,
            terminal_runtime_kind,
        )

        if node_id not in run.nodes:
            raise _CoordinatorProtocolError("agent evidence references unpublished node")
        # A coarse bound before parsing; each kind's own limit is checked below.
        parse_limit = max(self._max_agent_event_bytes, self._max_trace_body_bytes)
        if len(event_json) > parse_limit:
            raise _CoordinatorProtocolError(f"agent evidence exceeds {parse_limit} byte limit")
        try:
            evidence = AGENT_EVIDENCE.validate_json(event_json, strict=True)
        except ValueError as exc:
            # Validation errors can quote agent inputs and outputs; never log them.
            raise _CoordinatorProtocolError("invalid agent evidence body") from exc
        invocation_id = evidence.invocation_id
        key = (run.run_id, node_id)
        invocation_key = (run.run_id, node_id, invocation_id)
        # A live event without a native part names no runtime.
        runtime_kind = (
            evidence.runtime_kind
            if isinstance(evidence, AgentLiveEvent)
            else terminal_runtime_kind(evidence)
        )
        if runtime_kind is not None:
            locked_runtime = self._agent_invocation_runtimes.setdefault(
                invocation_key, runtime_kind
            )
            if runtime_kind != locked_runtime:
                raise _CoordinatorProtocolError(
                    f"agent invocation started on runtime {locked_runtime!r} "
                    f"but sent evidence from {runtime_kind!r}"
                )
        # Events are numbered 1, 2, ... per step, so the last number is also the count.
        event_count = self._last_agent_event_sequences.get(key, 0)
        previous_descriptor = self._trace_descriptors.get(
            key, TraceDescriptor(status="in_progress")
        )
        finalized_trace: bytes | None = None
        projected_agent_event: AgentEvent | None = None
        sequence = 0
        level = LogLevel.INFO
        error = self._trace_errors.get(key)
        if isinstance(evidence, AgentLiveEvent):
            sequence = evidence.sequence
            if sequence <= self._agent_invocation_sequences.get(invocation_key, 0):
                return None
            if invocation_key in self._agent_finished_invocations:
                raise _CoordinatorProtocolError(
                    "agent invocation sent a live event after its final trace"
                )
            stored_json = evidence.model_dump_json()
            event_size = len(stored_json.encode())
            if event_size > self._max_agent_event_bytes:
                raise _CoordinatorProtocolError(
                    f"agent event exceeds {self._max_agent_event_bytes} byte limit"
                )
            common = evidence.common
            turn_finished = common if isinstance(common, TurnFinished) else None
            projected_agent_event = AgentEvent(
                invocation_id=invocation_id,
                event_sequence=event_count + 1,
                event_json=stored_json,
                size_bytes=event_size,
                native_event_kind=(evidence.native.kind if evidence.native is not None else ""),
                agent_event_kind=common.kind if common is not None else "native",
                turn=evidence.turn,
                duration_ms=(
                    turn_finished.turn.duration_ms if turn_finished is not None else None
                ),
                error=evidence.failed,
                tool_call_count=(
                    turn_finished.tool_call_count if turn_finished is not None else 0
                ),
            )
            detail = []
            if evidence.turn is not None:
                detail.append(f"turn={evidence.turn}")
            if projected_agent_event.duration_ms is not None:
                detail.append(f"duration={projected_agent_event.duration_ms}ms")
            if evidence.error is not None:
                detail.append(f"error={evidence.error}")
            message = f"Agent {evidence.kind_label}"
            if detail:
                message += " " + " ".join(detail)
            status = previous_descriptor.status
            if evidence.failed:
                level = LogLevel.ERROR
                status = "error"
                if evidence.error is not None:
                    error = evidence.error
            descriptor = replace(
                previous_descriptor,
                status=status,
                event_count=event_count + 1,
                latest_event_sequence=event_count + 1,
            )
        else:
            finalized_trace = evidence.model_dump_json().encode()
            final_digest = hashlib.sha256(finalized_trace).digest()
            previous_final = self._agent_finished_invocations.get(invocation_key)
            if previous_final is not None:
                if previous_final == final_digest:
                    return None
                raise _CoordinatorProtocolError("agent invocation sent a second final trace")
            if len(finalized_trace) > self._max_trace_body_bytes:
                raise _CoordinatorProtocolError(
                    f"agent terminal detail exceeds {self._max_trace_body_bytes} byte limit"
                )
            match evidence:
                case AgentTraceFinished(header=header):
                    status = header.status
                    error = None
                    descriptor = TraceDescriptor(
                        status=status,
                        revision=previous_descriptor.revision,
                        available=True,
                        complete=evidence.complete,
                        event_count=event_count,
                        size_bytes=len(finalized_trace),
                        latest_event_sequence=event_count,
                        header=_trace_header(header),
                    )
                    message = f"Agent trace {status}"
                    if status == "failed":
                        level = LogLevel.ERROR
                case AgentTraceUnavailable():
                    error = evidence.error
                    descriptor = TraceDescriptor(
                        status="unavailable",
                        revision=previous_descriptor.revision,
                        available=True,
                        complete=evidence.complete,
                        event_count=event_count,
                        size_bytes=len(finalized_trace),
                        latest_event_sequence=event_count,
                    )
                    message = f"Agent trace unavailable: {error}"
                    level = LogLevel.WARN
            self._agent_finished_invocations[invocation_key] = final_digest

        entry = LogEntry(
            timestamp=datetime.now(),
            level=level,
            node_id=node_id,
            message=message,
        )
        body_size = (
            projected_agent_event.size_bytes
            if projected_agent_event is not None
            else len(finalized_trace or b"")
        )
        log_size = len(entry.message.encode())
        self._ensure_detail_capacity_locked(
            run.run_id,
            node_id,
            log_bytes=log_size,
            log_entries=1,
            node_bytes=body_size,
        )
        if projected_agent_event is not None:
            self._last_agent_event_sequences[key] = projected_agent_event.event_sequence
            self._agent_invocation_sequences[invocation_key] = sequence
        self._trace_descriptors[key] = descriptor
        self._trace_errors[key] = error
        self._append_log_unchecked_locked(run, entry, log_size)
        if body_size:
            self._node_detail_bytes[key] = self._node_detail_bytes.get(key, 0) + body_size
            self._run_detail_bytes[run.run_id] = (
                self._run_detail_bytes.get(run.run_id, 0) + body_size
            )
        # The run's cost counts each finished invocation once (a repeated final trace
        # returned above), every attempt included; the run row stores it in the
        # publication that stores this trace.
        usage = descriptor.header.usage if finalized_trace and descriptor.header else None
        if usage is not None:
            run.cost = run.cost.add(usage)
        return _AgentEvidenceMutation(
            entry=entry,
            agent_event=projected_agent_event,
            finalized_trace=finalized_trace,
            cost_changed=usage is not None,
        )

    def _record_classifier_evidence_event_locked(
        self,
        run: RunState,
        node_id: str,
        invocation: ClassifierInvocation,
    ) -> ClassifierEvent | None:
        if run.terminal_seal is not None or run.status in TERMINAL_RUN_STATUSES:
            return None
        if node_id not in run.nodes:
            raise _CoordinatorProtocolError(
                f"classifier evidence references unpublished node {_bounded_ascii(node_id)}"
            )
        declaration_json = next(
            (
                metadata
                for declared_node, metadata in run.topology.classifier_metadata_json
                if declared_node == node_id
            ),
            None,
        )
        if declaration_json is None:
            raise _CoordinatorProtocolError(
                "classifier evidence references a non-classifier node"
            )
        try:
            prepared_declaration = ClassifierDeclaration.model_validate_json(
                declaration_json, strict=True
            )
            invocation_declaration_json = invocation.declaration.model_dump_json()
            event_json = invocation.model_dump_json()
            event_size = len(event_json.encode())
        except (ValueError, TypeError, RecursionError) as exc:
            raise _CoordinatorProtocolError(
                "classifier invocation is not valid UTF-8 JSON"
            ) from exc
        if invocation.declaration.model_dump_json(
            exclude={"questions"}
        ) != prepared_declaration.model_dump_json(exclude={"questions"}):
            raise _CoordinatorProtocolError(
                "classifier invocation declaration differs from the prepared workflow"
            )
        declaration_digest = hashlib.sha256(invocation_declaration_json.encode()).digest()
        invocations = self._classifier_invocations.get(run.run_id, {})
        previous = invocations.get(invocation.invocation_id)
        if invocation.status == "running":
            if previous is not None:
                raise _CoordinatorProtocolError("classifier invocation ID was already started")
        elif previous is None:
            raise _CoordinatorProtocolError(
                "classifier terminal evidence has no recorded start"
            )
        elif (
            previous.terminal
            or previous.node_id != node_id
            or previous.invocation_index != invocation.invocation_index
            or previous.started_at != invocation.started_at
            or previous.declaration_digest != declaration_digest
        ):
            raise _CoordinatorProtocolError(
                "classifier terminal evidence changes invocation identity"
            )

        if event_size > MAX_CLASSIFIER_EVENT_BYTES:
            raise _CoordinatorProtocolError(
                f"classifier event exceeds {MAX_CLASSIFIER_EVENT_BYTES} byte limit"
            )
        self._ensure_detail_capacity_locked(run.run_id, node_id, node_bytes=event_size)
        answers: list[ClassifierAnswerSummary] = []
        if invocation.result is not None:
            for question_id, answer in invocation.result.answers.items():
                if isinstance(answer, ChoiceAnswer):
                    answers.append(ClassifierChoiceSummary(question_id, answer.choice))
                elif isinstance(answer, NoulAnswer):
                    answers.append(ClassifierNoulSummary(question_id, answer.noul))
                else:
                    answers.append(ClassifierScoreSummary(question_id, answer.score))
        key = (run.run_id, node_id)
        event_sequence = self._last_classifier_event_sequences.get(key, 0) + 1
        item = ClassifierEvent(
            invocation_id=invocation.invocation_id,
            invocation_index=invocation.invocation_index,
            answers=tuple(answers),
            event_sequence=event_sequence,
            event_json=event_json,
            size_bytes=event_size,
            event_kind=invocation.status,
            duration_ms=(
                round((invocation.ended_at - invocation.started_at) * 1000)
                if invocation.ended_at is not None
                else None
            ),
            error=invocation.status in {"failed", "cancelled"},
        )
        self._last_classifier_event_sequences[key] = event_sequence
        self._classifier_invocations.setdefault(run.run_id, {})[invocation.invocation_id] = (
            _ClassifierInvocationLifecycle(
                node_id=node_id,
                invocation_index=invocation.invocation_index,
                started_at=invocation.started_at,
                declaration_digest=declaration_digest,
                terminal=invocation.status != "running",
            )
        )
        self._node_detail_bytes[key] = self._node_detail_bytes.get(key, 0) + event_size
        self._run_detail_bytes[run.run_id] = (
            self._run_detail_bytes.get(run.run_id, 0) + event_size
        )
        return item

    def _ensure_detail_capacity_locked(
        self,
        run_id: str,
        node_id: str,
        *,
        log_bytes: int = 0,
        log_entries: int = 0,
        node_bytes: int = 0,
    ) -> None:
        if self._last_log_sequences.get(run_id, 0) + log_entries > self._max_run_log_entries:
            raise _CoordinatorProtocolError(
                f"run logs exceed {self._max_run_log_entries} entry limit"
            )
        if self._run_log_bytes.get(run_id, 0) + log_bytes > self._max_run_log_bytes:
            raise _CoordinatorProtocolError(
                f"run logs exceed {self._max_run_log_bytes} byte limit"
            )
        key = (run_id, node_id)
        if self._node_detail_bytes.get(key, 0) + node_bytes > self._max_node_detail_bytes:
            raise _CoordinatorProtocolError(
                f"node detail exceeds {self._max_node_detail_bytes} byte limit"
            )
        if (
            self._run_detail_bytes.get(run_id, 0) + log_bytes + node_bytes
            > self._max_run_detail_bytes
        ):
            raise _CoordinatorProtocolError(
                f"run detail exceeds {self._max_run_detail_bytes} byte limit"
            )

    def _append_log_unchecked_locked(
        self,
        run: RunState,
        entry: LogEntry,
        size_bytes: int,
    ) -> None:
        # The publication that announces the entry stores it, numbered by this count.
        self._last_log_sequences[run.run_id] = self._last_log_sequences.get(run.run_id, 0) + 1
        self._run_log_bytes[run.run_id] = self._run_log_bytes.get(run.run_id, 0) + size_bytes
        self._run_detail_bytes[run.run_id] = (
            self._run_detail_bytes.get(run.run_id, 0) + size_bytes
        )

    def _append_log_locked(self, run: RunState, entry: LogEntry) -> None:
        size_bytes = len(entry.message.encode())
        self._ensure_detail_capacity_locked(
            run.run_id,
            entry.node_id,
            log_bytes=size_bytes,
            log_entries=1,
        )
        self._append_log_unchecked_locked(run, entry, size_bytes)

    def _finish_protocol_fault(
        self,
        run_id: str,
        handle: _RunHandle,
        event: object,
        exc: _CoordinatorProtocolError,
    ) -> None:
        entry = LogEntry(
            timestamp=datetime.now(),
            level=LogLevel.ERROR,
            node_id="operator",
            message=_protocol_fault_message(event, exc),
        )
        with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.status in TERMINAL_RUN_STATUSES:
                notifications = None
            else:
                run.status = (
                    RunStatus.CANCELLED if handle.cancel_event.is_set() else RunStatus.FAILED
                )
                run.ended_at = time.time()
                if run.status == RunStatus.FAILED:
                    run.error_code = "coordinator_protocol"
                    run.error_step = None
                    run.error_message = error_message(run.error_code)
                log_entry = None
                try:
                    self._append_log_locked(run, entry)
                    log_entry = entry
                except _CoordinatorProtocolError:
                    # A full detail budget must not prevent the terminal failure seal.
                    logger.error("%s", entry.message)
                changed_node_ids = self._skip_unfinished_nodes_locked(run)
                notifications = self._publish_run_locked(
                    run,
                    changed_node_ids=changed_node_ids,
                    status_node_ids=changed_node_ids,
                    log_entry=log_entry,
                    terminal_reason=entry.message,
                )
        self._result_store.discard(handle.result_bundle)
        if notifications is not None:
            self._wait_for_notifications(notifications)

    def _finish_exited_run(self, run_id: str, handle: _RunHandle) -> None:
        if isinstance(handle, _MachineRunHandle):
            self._result_store.discard(handle.result_bundle)
            handle.state_entry_finished = handle.finished("failed")
            return
        cancelled = handle.cancel_event.is_set()
        entry = LogEntry(
            timestamp=datetime.now(),
            level=LogLevel.ERROR,
            node_id="operator",
            message=(
                "Run coordinator was terminated after cancellation"
                if cancelled
                else "Run coordinator exited without a terminal event "
                f"(exit code {handle.process.exitcode})"
            ),
        )
        self._result_store.discard(handle.result_bundle)
        with self._lock:
            run = self._runs.get(run_id)
            if run is None or self._closed:
                return
            run.status = RunStatus.CANCELLED if cancelled else RunStatus.FAILED
            if not cancelled:
                run.error_code = "coordinator_exited"
                run.error_step = None
                run.error_message = error_message(run.error_code)
            run.ended_at = time.time()
            log_entry = None
            if not cancelled:
                try:
                    self._append_log_locked(run, entry)
                    log_entry = entry
                except _CoordinatorProtocolError:
                    logger.error("%s", entry.message)
            changed_node_ids = self._skip_unfinished_nodes_locked(run)
            notifications = self._publish_run_locked(
                run,
                changed_node_ids=changed_node_ids,
                status_node_ids=changed_node_ids,
                log_entry=log_entry,
                terminal_reason=entry.message,
            )
        self._wait_for_notifications(notifications)

    def _force_cancel_after_grace(self, run_id: str, handle: _RunHandle) -> None:
        handle.process.join(timeout=self._cancel_grace)
        with self._lock:
            if self._active_runs.get(run_id) is not handle:
                return
        _teardown_process_group(handle.process, handle.windows_job)

    @staticmethod
    def _skip_unfinished_nodes_locked(run: RunState) -> tuple[str, ...]:
        changed = []
        for node in run.nodes.values():
            if node.status in (NodeStatus.PENDING, NodeStatus.RUNNING):
                run.stop_step_clock(node, time.time())
                node.status = NodeStatus.SKIPPED
                changed.append(node.node_id)
        return tuple(changed)

    def _publish_run_locked(
        self,
        run: RunState,
        *,
        summary_changed: bool = True,
        nodes_expanded: bool = False,
        changed_node_ids: tuple[str, ...] = (),
        status_node_ids: tuple[str, ...] | None = None,
        trace_node_ids: tuple[str, ...] = (),
        finalized_traces: Mapping[str, bytes] | None = None,
        agent_events: Mapping[str, AgentEvent] | None = None,
        classifier_events: Mapping[str, ClassifierEvent] | None = None,
        log_entry: LogEntry | None = None,
        saved_output: SavedOutputRecord | None = None,
        reused_output: ReusedOutputRecord | None = None,
        start: _RunStart | None = None,
        terminal_reason: str | None = None,
        machine_write: Callable[[sqlite3.Connection], None] | None = None,
    ) -> _RunNotifications:
        """Atomically publish one mutation to structural, detail, and update state.

        The run, the nodes it changed and the sequence counters are stored in the
        same step. A run's first publication also stores ``start``, its request and
        process group; without one the run is stored as started with no input and
        no process group to stop after a restart.
        """
        if self._notification_stop_enqueued:
            raise RuntimeError("Operator notification dispatcher is closed")

        if run.status in TERMINAL_RUN_STATUSES:
            run.open_waits = EMPTY_WAITING_ON
            run.running_outside_wait = 0
            if run.status != RunStatus.FAILED:
                run.error_code = run.error_step = run.error_message = None
            elif run.error_code is None:
                run.error_code = "unknown"
                run.error_message = error_message("unknown")

        is_new = run.run_id not in self._run_created_sequences
        status_node_ids = changed_node_ids if status_node_ids is None else status_node_ids
        status_node_ids = tuple(dict.fromkeys(status_node_ids))
        trace_node_ids = tuple(dict.fromkeys(trace_node_ids))
        agent_events = agent_events or {}
        classifier_events = classifier_events or {}
        finalized_traces = finalized_traces or {}
        activity_count = (
            int(log_entry is not None)
            + len(agent_events)
            + len(classifier_events)
            + len(trace_node_ids)
        )
        # Everything below changes memory before the write; a failure undoes it, so
        # memory keeps matching the database and a retry starts from the same state.
        rollback = _PublicationRollback.capture(self, run, changed_node_ids, trace_node_ids)
        try:
            terminal_seal_appended = False
            if run.status in TERMINAL_RUN_STATUSES and run.terminal_seal is None:
                terminal_sequence = self._run_activity_sequences.get(run.run_id, 0)
                terminal_sequence += activity_count + 1
                run.terminal_seal = TerminalSealDescriptor(
                    activity_id=f"terminal_seal:{run.run_id}:{terminal_sequence}",
                    run_sequence=terminal_sequence,
                    timestamp=datetime.now(),
                    terminal_status=run.status,
                    reason=terminal_reason,
                )
                terminal_seal_appended = True
            activity_count += int(terminal_seal_appended)
            self._run_activity_sequences[run.run_id] = (
                self._run_activity_sequences.get(run.run_id, 0) + activity_count
            )

            if is_new:
                update_count = 1 + int(terminal_seal_appended)
            else:
                update_count = (
                    int(summary_changed)
                    + int(nodes_expanded)
                    + len(status_node_ids)
                    + int(log_entry is not None)
                    + len(agent_events)
                    + len(classifier_events)
                    + len(trace_node_ids)
                    + int(terminal_seal_appended)
                )
                if update_count == 0:
                    summary_changed = True
                    update_count = 1

            first_sequence = self._sequence + 1
            publication_sequence = self._sequence + update_count
            self._run_created_sequences.setdefault(run.run_id, first_sequence)
            if summary_changed or is_new:
                self._run_revisions[run.run_id] = publication_sequence
            if is_new:
                for node_id in run.nodes:
                    self._node_revisions[(run.run_id, node_id)] = publication_sequence
            for node_id in changed_node_ids:
                self._node_revisions[(run.run_id, node_id)] = publication_sequence
            # Nodes a prepared run adds without a change keep the revision snapshots
            # report for them: the run's created sequence.
            for node_id in run.nodes:
                self._node_revisions.setdefault(
                    (run.run_id, node_id), self._run_created_sequences[run.run_id]
                )

            trace_writes = []
            for node_id in trace_node_ids:
                key = (run.run_id, node_id)
                descriptor = self._trace_descriptors[key]
                finalized_trace = finalized_traces.get(node_id)
                published = replace(descriptor, revision=publication_sequence)
                self._trace_descriptors[key] = published
                trace_writes.append(
                    _TraceWrite(
                        node_id=node_id,
                        descriptor=published,
                        error=self._trace_errors.get(key),
                        body=finalized_trace,
                        # The new revision keeps serving the body it already had.
                        carried_from=(
                            descriptor.revision
                            if finalized_trace is None and descriptor.available
                            else None
                        ),
                    )
                )
            log_item = (
                None
                if log_entry is None
                else SequencedLogEntry(
                    sequence=self._last_log_sequences[run.run_id],
                    entry=log_entry,
                    size_bytes=len(log_entry.message.encode()),
                )
            )

            changes: list[Any] = []
            if nodes_expanded:
                snapshot = self._run_snapshot_locked(
                    run,
                    summary=self._run_summary_locked(run),
                    as_of_sequence=publication_sequence,
                )
                changes.append(
                    RunNodesExpanded(
                        run_id=run.run_id,
                        nodes=tuple(
                            node for node in snapshot.nodes if node.node_id in changed_node_ids
                        ),
                        topology=run.topology,
                        expansions=dict(run.expansions),
                    )
                )
            if is_new:
                summary = self._run_summary_locked(run)
                snapshot = self._run_snapshot_locked(
                    run,
                    summary=summary,
                    as_of_sequence=publication_sequence,
                )
                changes.append(
                    RunCreated(
                        summary=summary, nodes=snapshot.nodes, topology=snapshot.topology
                    )
                )
            else:
                if summary_changed:
                    changes.append(
                        RunStatusChanged(
                            run_id=run.run_id,
                            status=run.status,
                            summary=self._run_summary_locked(run),
                            started_at=run.started_at,
                            ended_at=run.ended_at,
                            revision=publication_sequence,
                        )
                    )
                for node_id in status_node_ids:
                    node = run.nodes[node_id]
                    changes.append(
                        NodeStatusChanged(
                            run_id=run.run_id,
                            node_id=node_id,
                            status=node.status,
                            started_at=node.started_at,
                            ended_at=node.ended_at,
                            running_elapsed_seconds=(
                                node.elapsed if node.status is NodeStatus.RUNNING else None
                            ),
                            revision=publication_sequence,
                            error=node.error,
                            step_io=node.step_io,
                            reused_from_run_id=node.reused_from_run_id,
                            skip_reason=node.skip_reason,
                            error_code=node.error_code,
                            retry=node.retry,
                        )
                    )
                if log_item is not None:
                    changes.append(
                        LogAppended(
                            run_id=run.run_id,
                            log=self._log_descriptor_locked(
                                run.run_id,
                                log_item,
                                as_of_sequence=publication_sequence,
                            ),
                        )
                    )
                for node_id, event in agent_events.items():
                    changes.append(
                        AgentEventAppended(
                            run_id=run.run_id,
                            node_id=node_id,
                            event=self._agent_event_descriptor_locked(
                                run.run_id,
                                node_id,
                                event,
                                as_of_sequence=publication_sequence,
                            ),
                        )
                    )
                for node_id, event in classifier_events.items():
                    changes.append(
                        ClassifierEventAppended(
                            run_id=run.run_id,
                            node_id=node_id,
                            event=self._classifier_event_descriptor_locked(
                                run.run_id,
                                node_id,
                                event,
                                as_of_sequence=publication_sequence,
                            ),
                        )
                    )
                for node_id in trace_node_ids:
                    changes.append(
                        TraceFinalized(
                            run_id=run.run_id,
                            node_id=node_id,
                            trace=self._trace_descriptors[(run.run_id, node_id)],
                        )
                    )
            if terminal_seal_appended:
                if run.terminal_seal is None:
                    raise RuntimeError("terminal seal was not retained before publication")
                changes.append(
                    TerminalSealAppended(
                        run_id=run.run_id,
                        seal=run.terminal_seal,
                    )
                )

            updates = [
                OperatorUpdate(sequence=self._sequence + offset, change=change)
                for offset, change in enumerate(changes, start=1)
            ]
            if updates[-1].sequence != publication_sequence:
                raise RuntimeError("Run publication produced an inconsistent update batch")
            # Stored before the sequence advances, so a failed write publishes nothing.
            self._store_run_locked(
                run,
                is_new=is_new,
                # Preparation installs the topology once. Later summary-only wait
                # changes must not rewrite the run's entire node table.
                node_ids=run.nodes.keys()
                if is_new
                or (summary_changed and run.status in {RunStatus.REQUESTING, RunStatus.PENDING})
                else changed_node_ids,
                start=start,
                update_sequence=publication_sequence,
                machine_write=machine_write,
                details=_DetailWrites(
                    log=log_item,
                    saved_output=saved_output,
                    reused_output=reused_output,
                    agent_events=agent_events,
                    classifier_events=classifier_events,
                    traces=tuple(trace_writes),
                ),
            )
        except BaseException:
            rollback.restore(self, run)
            raise
        self._sequence = publication_sequence
        if is_new:
            self._run_positions.append((first_sequence, run.run_id))
        if run.status in TERMINAL_RUN_STATUSES:
            self._summary_reducers.pop(run.run_id, None)
        self._stream_history.extend(updates)

        envelopes = tuple(
            OperatorUpdateEnvelope(
                operator_instance_id=self._operator_instance_id,
                update=update,
            )
            for update in updates
        )
        # One copy per consumer, made below; the run was copied here first and
        # then copied again for each callback.
        structural_run = replace(run, logs=[], details_hydrated=False)

        def structural_copy() -> RunState:
            copied = deepcopy(structural_run)
            for node in copied.nodes.values():
                node.agent_trace_json = None
            return copied

        detail_updates: list[DetailUpdate] = []
        for update in updates:
            change = update.change
            if isinstance(change, LogAppended) and log_entry is not None:
                detail_updates.append(
                    LogDetailAppended(
                        operator_instance_id=self._operator_instance_id,
                        run_id=run.run_id,
                        created_sequence=self._run_created_sequences[run.run_id],
                        sequence=update.sequence,
                        log_sequence=change.log.sequence,
                        log=deepcopy(log_entry),
                    )
                )
            elif isinstance(change, AgentEventAppended):
                detail_updates.append(
                    AgentEventDetailAppended(
                        operator_instance_id=self._operator_instance_id,
                        run_id=run.run_id,
                        created_sequence=self._run_created_sequences[run.run_id],
                        sequence=update.sequence,
                        node_id=change.node_id,
                        event=deepcopy(agent_events[change.node_id]),
                    )
                )
            elif isinstance(change, ClassifierEventAppended):
                detail_updates.append(
                    ClassifierEventDetailAppended(
                        operator_instance_id=self._operator_instance_id,
                        run_id=run.run_id,
                        created_sequence=self._run_created_sequences[run.run_id],
                        sequence=update.sequence,
                        node_id=change.node_id,
                        event=classifier_events[change.node_id],
                    )
                )
        notifications = _RunNotifications(
            sequence=publication_sequence,
            run_callbacks=tuple(
                (callback, structural_copy()) for callback in self._run_callbacks
            ),
            detail_callbacks=tuple(
                (callback, deepcopy(detail))
                for detail in detail_updates
                for callback in self._detail_callbacks
            ),
            log_callbacks=(
                tuple((callback, deepcopy(log_entry)) for callback in self._log_callbacks)
                if log_entry is not None
                else ()
            ),
            update_subscribers=tuple(
                (subscription, envelopes) for subscription in self._update_subscribers
            ),
            ready=threading.Event(),
            delivered=threading.Event(),
        )
        self._notification_queue.put_nowait(notifications)
        return notifications

    def _store_run_locked(
        self,
        run: RunState,
        *,
        is_new: bool,
        node_ids: Collection[str],
        start: _RunStart | None,
        update_sequence: int,
        details: _DetailWrites,
        machine_write: Callable[[sqlite3.Connection], None] | None = None,
    ) -> None:
        if start is not None and not is_new:
            raise RuntimeError(f"Run {run.run_id} was already stored")
        stored = StoredRun(
            run=run,
            created_sequence=self._run_created_sequences[run.run_id],
            revision=self._run_revisions[run.run_id],
            activity_sequence=self._run_activity_sequences[run.run_id],
            node_revisions={
                node_id: self._node_revisions[(run.run_id, node_id)] for node_id in run.nodes
            },
        )
        with self._state_store.transaction() as connection:
            if is_new:
                start = start or _RunStart(request=RunRequest(), process=None)
                RunsTable.create(connection, stored, start.request, start.process)
            else:
                if machine_write is not None:
                    machine_write(connection)
                RunsTable.update(connection, stored, node_ids)
            if is_new and machine_write is not None:
                machine_write(connection)
            if details.log is not None:
                RunLogsTable.insert(connection, run.run_id, details.log)
            if details.saved_output is not None:
                StepOutputsTable.insert(connection, run.run_id, details.saved_output)
            if details.reused_output is not None:
                ReusedOutputsTable.insert(connection, run.run_id, details.reused_output)
            for node_id, agent_event in details.agent_events.items():
                RunAgentEventsTable.insert(connection, run.run_id, node_id, agent_event)
            for node_id, classifier_event in details.classifier_events.items():
                RunClassifierEventsTable.insert(
                    connection, run.run_id, node_id, classifier_event
                )
            for trace in details.traces:
                revision = trace.descriptor.revision
                if trace.body is not None:
                    RunTracesTable.insert_body(
                        connection, run.run_id, trace.node_id, revision, trace.body
                    )
                elif trace.carried_from is not None:
                    RunTracesTable.carry_body(
                        connection, run.run_id, trace.node_id, revision, trace.carried_from
                    )
                RunTracesTable.write_descriptor(
                    connection, run.run_id, trace.node_id, trace.descriptor, trace.error
                )
            OperatorMetadataTable.write_sequences(
                connection,
                update_sequence=update_sequence,
                catalog_sequence=self._catalog_sequence,
            )

    def _store_sequences_locked(self, *, update_sequence: int, catalog_sequence: int) -> None:
        # Stored before the counters advance, so a failed write publishes nothing.
        with self._state_store.transaction() as connection:
            OperatorMetadataTable.write_sequences(
                connection,
                update_sequence=update_sequence,
                catalog_sequence=catalog_sequence,
            )

    def _notify_run(self, run: RunState, *, summary_changed: bool = True) -> None:
        with self._lock:
            notifications = self._publish_run_locked(
                run,
                summary_changed=summary_changed,
            )
        self._wait_for_notifications(notifications)

    def _publish_catalog(self, view: CatalogView) -> CatalogSnapshot:
        with self._lock:
            sequence = self._sequence + 1
            self._store_sequences_locked(update_sequence=sequence, catalog_sequence=sequence)
            self._sequence = sequence
            self._catalog_sequence = sequence
            catalog = self._catalog_snapshot(view, self._catalog_sequence)
            update = OperatorUpdate(
                sequence=self._sequence,
                change=CatalogReplaced(catalog=catalog),
            )
            self._stream_history.append(update)
            envelope = OperatorUpdateEnvelope(
                operator_instance_id=self._operator_instance_id,
                update=update,
            )
            notifications = _RunNotifications(
                sequence=self._sequence,
                run_callbacks=(),
                detail_callbacks=(),
                log_callbacks=(),
                update_subscribers=tuple(
                    (subscription, (envelope,)) for subscription in self._update_subscribers
                ),
                ready=threading.Event(),
                delivered=threading.Event(),
            )
            self._notification_queue.put_nowait(notifications)
        self._wait_for_notifications(notifications)
        return catalog

    def publish_update(self, change: OperatorUpdateChange) -> None:
        """Publish one caller-owned typed lifecycle update."""
        with self._lock:
            sequence = self._sequence + 1
            # A reload notice fences the existing catalog graph at this event.
            # DiscoverFlows can therefore return a baseline that covers the notice
            # without publishing a replacement catalog or changing its contents.
            catalog_sequence = (
                sequence
                if isinstance(change, CatalogReloadRequired)
                else self._catalog_sequence
            )
            self._store_sequences_locked(
                update_sequence=sequence, catalog_sequence=catalog_sequence
            )
            self._sequence = sequence
            self._catalog_sequence = catalog_sequence
            update = OperatorUpdate(
                sequence=self._sequence,
                change=change,
            )
            self._stream_history.append(update)
            envelope = OperatorUpdateEnvelope(
                operator_instance_id=self._operator_instance_id,
                update=update,
            )
            notifications = _RunNotifications(
                sequence=self._sequence,
                run_callbacks=(),
                detail_callbacks=(),
                log_callbacks=(),
                update_subscribers=tuple(
                    (subscription, (envelope,)) for subscription in self._update_subscribers
                ),
                ready=threading.Event(),
                delivered=threading.Event(),
            )
            self._notification_queue.put_nowait(notifications)
        self._wait_for_notifications(notifications)

    def _publish_workflow_reload_status(self, *, reloading: bool) -> None:
        self.publish_update(WorkflowReloadStatus(reloading=reloading))

    def _wait_for_notifications(self, notifications: _RunNotifications) -> None:
        notifications.ready.set()
        if threading.current_thread() is self._notification_thread:
            return
        notifications.delivered.wait()

    def _notification_loop(self) -> None:
        while True:
            notifications = self._notification_queue.get()
            if notifications is None:
                return
            notifications.ready.wait()
            try:
                self._deliver_notifications(notifications)
            finally:
                notifications.delivered.set()

    def _deliver_notifications(self, notifications: _RunNotifications) -> None:
        for callback, entry in notifications.log_callbacks:
            try:
                callback(entry)
            except Exception:
                pass
        for callback, snapshot in notifications.run_callbacks:
            try:
                callback(deepcopy(snapshot))
            except Exception:
                pass
        for callback, detail in notifications.detail_callbacks:
            try:
                callback(detail)
            except Exception:
                pass
        for subscription, envelopes in notifications.update_subscribers:
            self._deliver_update_batch(subscription, envelopes)

    def _deliver_update_batch(
        self,
        subscription: queue.Queue,
        envelopes: tuple[OperatorUpdateEnvelope, ...],
    ) -> None:
        with self._lock:
            if subscription not in self._update_subscribers:
                return
            for envelope in envelopes:
                try:
                    subscription.put_nowait(envelope)
                except queue.Full:
                    _replace_queue_contents(subscription, self._update_reset_locked())
                    self._update_subscribers = [
                        item for item in self._update_subscribers if item is not subscription
                    ]
                    return


def _bounded_page_size(page_size: int) -> int:
    if page_size < 0:
        raise ValueError("Page size must be non-negative")
    return min(page_size or DETAIL_PAGE_SIZE, MAX_DETAIL_PAGE_SIZE)


def _validated_descriptor_page_order(order: int) -> int:
    if type(order) is not int or order not in {
        _DESCRIPTOR_PAGE_ORDER_FORWARD,
        _DESCRIPTOR_PAGE_ORDER_NEWEST_FIRST,
    }:
        raise ValueError("Invalid descriptor page order")
    return order


def _validated_descriptor_cursor(cursor: int, field_name: str) -> int:
    if type(cursor) is not int or cursor < 0:
        raise ValueError(f"{field_name} must be a non-negative integer")
    return cursor


def _validate_human_status(status: str | None) -> None:
    if status is not None and status not in HUMAN_STATUSES:
        raise ValueError(
            f"Unknown run status {status!r}; use one of {', '.join(HUMAN_STATUSES)}"
        )


class _RunPositionToken(BaseModel):
    """The last run of a page and the filters it was read with."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    kind: Literal["run-position-1"] = "run-position-1"
    # Positions mean something only within the database that issued them.
    state_db_created_at: float
    workflow_selector: str
    workflow_id: str
    project: str
    status: str | None
    created_sequence: PositiveInt
    run_id: str

    def encode(self) -> str:
        return base64.urlsafe_b64encode(self.model_dump_json().encode()).decode().rstrip("=")

    @classmethod
    def decode(cls, token: str) -> _RunPositionToken:
        try:
            return cls.model_validate_json(
                base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
            )
        except ValueError:
            raise ValueError("Invalid page token") from None


def _encode_page_token(
    *,
    operator_instance_id: str,
    as_of_sequence: int,
    project: str,
    status: str,
    workflow_selector: str,
    resolved_workflow_id: str,
    created_sequence: int,
    run_id: str,
) -> str:
    payload = json.dumps(
        {
            "v": 4,
            "operator_instance_id": operator_instance_id,
            "as_of_sequence": as_of_sequence,
            "project": project,
            "status": status,
            "workflow_selector": workflow_selector,
            "resolved_workflow_id": resolved_workflow_id,
            "created_sequence": created_sequence,
            "run_id": run_id,
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def _decode_page_token(page_token: str) -> dict[str, Any]:
    try:
        padding = "=" * (-len(page_token) % 4)
        value = json.loads(base64.urlsafe_b64decode(page_token + padding))
    except (ValueError, TypeError):
        raise ValueError("Invalid page token") from None
    if not isinstance(value, dict) or value.get("v") != 4:
        raise ValueError("Invalid page token")
    expected_types = {
        "operator_instance_id": str,
        "as_of_sequence": int,
        "project": str,
        "status": str,
        "workflow_selector": str,
        "resolved_workflow_id": str,
        "created_sequence": int,
        "run_id": str,
    }
    if any(
        type(value.get(field)) is not expected for field, expected in expected_types.items()
    ):
        raise ValueError("Invalid page token")
    return value


def _encode_transport_token(**fields: Any) -> str:
    payload = json.dumps(
        {"v": 1, **{key: value for key, value in fields.items() if key != "v"}},
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def _decode_transport_token(
    token: str,
    expected_kind: str | set[str],
) -> dict[str, Any]:
    try:
        padding = "=" * (-len(token) % 4)
        value = json.loads(base64.urlsafe_b64decode(token + padding))
    except (ValueError, TypeError):
        raise ValueError("Invalid detail token") from None
    kinds = {expected_kind} if isinstance(expected_kind, str) else expected_kind
    if (
        not isinstance(value, dict)
        or value.get("v") != 1
        or value.get("kind") not in kinds
        or type(value.get("operator_instance_id")) is not str
        or type(value.get("as_of_sequence")) is not int
        or type(value.get("run_id")) is not str
    ):
        raise ValueError("Invalid detail token")
    if value["as_of_sequence"] < 0:
        raise ValueError("Invalid detail token")
    if value["kind"] in {"logs", "events", "classifier-events"}:
        if type(value.get("through_sequence")) is not int or value["through_sequence"] < 0:
            raise ValueError("Invalid detail token")
        if "cursor" in value:
            if (
                type(value["cursor"]) is not int
                or value["cursor"] < 0
                or type(value.get("order")) is not int
                or value["order"]
                not in {
                    _DESCRIPTOR_PAGE_ORDER_FORWARD,
                    _DESCRIPTOR_PAGE_ORDER_NEWEST_FIRST,
                }
            ):
                raise ValueError("Invalid detail token")
            if value["kind"] == "logs" and type(value.get("node_id")) is not str:
                raise ValueError("Invalid detail token")
    else:
        if type(value.get("sequence")) is not int or value["sequence"] < 1:
            raise ValueError("Invalid detail token")
    if (
        value["kind"] in {"events", "event-body", "classifier-events", "classifier-event-body"}
        and type(value.get("node_id")) is not str
    ):
        raise ValueError("Invalid detail token")
    if value["kind"] in {"classifier-events", "classifier-event-body"}:
        if type(value.get("created_sequence")) is not int or value["created_sequence"] < 1:
            raise ValueError("Invalid classifier detail identity")
        if value["kind"] == "classifier-event-body" and (
            type(value.get("invocation_id")) is not str or not value["invocation_id"]
        ):
            raise ValueError("Invalid classifier invocation identity")
    return value


def _descriptor_wire_size(
    item: LogRecordDescriptor | AgentEventDescriptor | ClassifierEventDescriptor,
) -> int:
    size = len(item.body_token.encode()) + 64
    if isinstance(item, LogRecordDescriptor):
        size += len(item.node_id.encode()) + len(item.level.value)
    elif isinstance(item, ClassifierEventDescriptor):
        size += len(item.invocation_id.encode()) + len(item.event_kind.encode())
        size += 16
        for answer in item.answers:
            size += len(answer.question_id.encode()) + 32
            if isinstance(answer, ClassifierChoiceSummary):
                size += len(answer.choice.encode())
    return size


_Descriptor = TypeVar(
    "_Descriptor", LogRecordDescriptor, AgentEventDescriptor, ClassifierEventDescriptor
)


def _take_bounded_descriptors(
    candidates: list[_Descriptor],
    page_size: int,
) -> list[_Descriptor]:
    selected = []
    serialized_bytes = 128
    for item in candidates[:page_size]:
        item_bytes = _descriptor_wire_size(item)
        if serialized_bytes + item_bytes > MAX_TRANSPORT_PAGE_BYTES:
            break
        selected.append(item)
        serialized_bytes += item_bytes
    if candidates and not selected:
        raise ValueError("Detail metadata exceeds the transport page byte budget")
    return selected


def _summary_wire_size(summary: RunSummary) -> int:
    return (
        len(summary.run_id.encode())
        + len(summary.flow_name.encode())
        + len(summary.triggered_by.value.encode())
        + len(summary.workflow_id.encode())
        + len(summary.workflow_display_name.encode())
        + len(summary.status.value.encode())
        + len(summary.human_status.encode())
        + len((summary.error_code or "").encode())
        + len((summary.error_step or "").encode())
        + len((summary.error_message or "").encode())
        + (40 if summary.waiting_on is not None else 0)
        + 112
    )


def _take_bounded_summaries(
    candidates: tuple[RunSummary, ...],
    page_size: int,
) -> list[RunSummary]:
    selected = []
    serialized_bytes = 128
    for item in candidates[:page_size]:
        item_bytes = _summary_wire_size(item)
        if serialized_bytes + item_bytes > MAX_TRANSPORT_PAGE_BYTES:
            break
        selected.append(item)
        serialized_bytes += item_bytes
    if candidates and not selected:
        raise ValueError("Run summary exceeds the transport page byte budget")
    return selected


def _materialize_run_detail(capture: _RunDetailCapture) -> RunState:
    run = capture.run
    run.logs = [deepcopy(item.entry) for item in capture.logs]
    for node_id, node in run.nodes.items():
        descriptor = node.trace
        retained_events = capture.events.get(node_id, ())
        if descriptor is None and not retained_events:
            continue
        from avalanche._agent_trace import AgentTraceEnvelope
        from avalanche.agent.live import AGENT_TRACE_TERMINAL, AgentLiveEvent

        body = capture.trace_bodies.get(node_id)
        terminal = (
            AGENT_TRACE_TERMINAL.validate_json(body, strict=True) if body is not None else None
        )
        trace_invocation_id = terminal.invocation_id if terminal is not None else None
        envelope = AgentTraceEnvelope(
            invocation_id=trace_invocation_id,
            status=descriptor.status if descriptor is not None else "in_progress",
            # Turns travel as live events; viewers read them from here.
            events=tuple(
                AgentLiveEvent.model_validate_json(event.event_json, strict=True)
                for event in retained_events
                if trace_invocation_id is None or event.invocation_id == trace_invocation_id
            ),
            terminal=terminal,
            error=capture.trace_errors.get(node_id),
        )
        node.agent_trace_json = envelope.model_dump_json()
    return run


def _replace_queue_contents(subscription: queue.Queue, item: Any) -> None:
    while True:
        try:
            subscription.get_nowait()
        except queue.Empty:
            break
    subscription.put_nowait(item)


_RUN_EVENT_TYPES = {
    "machine_step",
    "nodes_expanded",
    "running",
    "node_reused",
    "node_started",
    "node_succeeded",
    "node_failed",
    "node_skipped",
    "node_retrying",
    "agent_evidence",
    "classifier_evidence",
    "evaluation_submitted",
    "step_inputs",
    "step_output",
    "step_result",
    "log",
    "terminal",
    "wait_snapshot",
    "wait_armed",
    "wait_resolved",
}
_NODE_EVENT_TYPES = {"node_started", "node_succeeded", "node_failed", "node_skipped"}
_TERMINAL_STATUSES = {"success", "failed", "cancelled"}
_MAX_EVENT_NODES = 10_000
_MAX_EVENT_EDGES = 100_000
_MAX_EVENT_FIELD_LENGTH = 4096
_MAX_EVENT_MESSAGE_LENGTH = 65_536
_MAX_EVENT_AGENT_FIELD_SCHEMA_BYTES = 1024 * 1024
_MAX_EVENT_AGENT_FIELD_SCHEMAS_TOTAL_BYTES = 16 * 1024 * 1024
_MAX_EVENT_CLASSIFIER_METADATA_BYTES = 1024 * 1024
_MAX_EVENT_CLASSIFIER_METADATA_TOTAL_BYTES = 16 * 1024 * 1024
_MAX_EVENT_EVALUATION_METADATA_BYTES = 1024 * 1024
_MAX_EVENT_EVALUATION_METADATA_TOTAL_BYTES = 16 * 1024 * 1024
_MAX_EVENT_STEP_INTERFACE_BYTES = 1024 * 1024
_MAX_EVENT_STEP_INTERFACES_TOTAL_BYTES = 16 * 1024 * 1024
_MAX_EVENT_TRACEBACK_LENGTH = 262_144
_MAX_EVENT_INPUT_DECLARATION_LENGTH = 1024 * 1024
_MAX_EVENT_TIMESTAMP_MAGNITUDE = 10**12
_MAX_EVENT_RERUN_REFUSAL_LENGTH = 16 * 1024 * 1024
_MAX_RERUN_START_ERROR_LENGTH = 2048
# Starts whose caller waits for the answer, so invalid input is refused, not run.
_CALLER_STARTS = frozenset({TriggerKind.MANUAL, TriggerKind.API, TriggerKind.WEBHOOK})


def _validate_agent_detail_depth(value: object, *, detail_kind: str = "agent") -> None:
    """Reject cyclic or pathologically nested evidence bodies."""
    active: set[int] = set()

    def walk(item: object, depth: int) -> None:
        if depth > MAX_AGENT_DETAIL_DEPTH:
            raise _CoordinatorProtocolError(
                f"{detail_kind} detail exceeds maximum depth {MAX_AGENT_DETAIL_DEPTH}"
            )
        if detail_kind == "classifier" and type(item) not in {
            dict,
            list,
            str,
            int,
            float,
            bool,
            type(None),
        }:
            raise _CoordinatorProtocolError("classifier detail must contain only JSON values")
        if isinstance(item, dict):
            if detail_kind == "classifier" and any(type(key) is not str for key in item):
                raise _CoordinatorProtocolError("classifier detail keys must be strings")
            identity = id(item)
            if identity in active:
                raise _CoordinatorProtocolError(
                    f"{detail_kind} detail contains a reference cycle"
                )
            active.add(identity)
            try:
                for child in item.values():
                    walk(child, depth + 1)
            finally:
                active.remove(identity)
        elif isinstance(item, (list, tuple)):
            identity = id(item)
            if identity in active:
                raise _CoordinatorProtocolError(
                    f"{detail_kind} detail contains a reference cycle"
                )
            active.add(identity)
            try:
                for child in item:
                    walk(child, depth + 1)
            finally:
                active.remove(identity)

    walk(value, 0)


def _saved_output_from_event(event: dict[str, Any]) -> SavedOutputRecord:
    """Validate a worker's report once; it must be about the node the event names."""
    try:
        record = SavedOutputRecord.model_validate_json(event["saved_output"])
    except ValueError as exc:
        raise _CoordinatorProtocolError("invalid saved output report") from exc
    if record.node_id != event["node_id"]:
        raise _CoordinatorProtocolError("saved output report names another node")
    return record


def _step_io_from_event(
    event_type: str,
    event: dict[str, Any],
    current: StepIo | None,
) -> StepIo:
    """Validate one worker preview payload once and merge it into the node's values."""
    try:
        if event_type == "step_inputs":
            # A new call (such as a retry) starts with no output.
            return StepIo(inputs=StepInputs.model_validate_json(event["inputs"]).parameters)
        output = StepValuePreview.model_validate_json(event["output"])
    except ValueError as exc:
        # Validation errors can contain previewed values; never retain those in a log.
        raise _CoordinatorProtocolError(f"invalid {event_type} payload") from exc
    if current is None:
        raise _CoordinatorProtocolError("step output arrived before its inputs")
    return StepIo(inputs=current.inputs, output=output)


def _classifier_invocation_from_payload(value: object) -> ClassifierInvocation:
    """Validate a worker-owned snapshot once before any retained state changes."""
    _validate_agent_detail_depth(value, detail_kind="classifier")
    try:
        invocation = ClassifierInvocation.model_validate(value, strict=True)
    except (ValueError, TypeError, RecursionError) as exc:
        # Validation errors can contain input values; never retain those in a log.
        raise _CoordinatorProtocolError("invalid classifier invocation payload") from exc
    if len(invocation.invocation_id) > _MAX_EVENT_FIELD_LENGTH:
        raise _CoordinatorProtocolError("classifier invocation ID exceeds its length limit")
    if abs(invocation.started_at) > _MAX_EVENT_TIMESTAMP_MAGNITUDE or (
        invocation.ended_at is not None
        and abs(invocation.ended_at) > _MAX_EVENT_TIMESTAMP_MAGNITUDE
    ):
        raise _CoordinatorProtocolError("classifier invocation timestamps exceed their bounds")
    if invocation.error is not None and len(invocation.error) > _MAX_EVENT_MESSAGE_LENGTH:
        raise _CoordinatorProtocolError("classifier invocation error exceeds its length limit")
    return invocation


def _classifier_metadata_mapping(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or len(value) > _MAX_EVENT_NODES:
        raise _CoordinatorProtocolError("classifier metadata must be a bounded node mapping")
    metadata: dict[str, str] = {}
    total_bytes = 0
    for node_id, declaration_json in value.items():
        if (
            not isinstance(node_id, str)
            or len(node_id) > _MAX_EVENT_FIELD_LENGTH
            or not isinstance(declaration_json, str)
        ):
            raise _CoordinatorProtocolError(
                "classifier metadata must map node IDs to JSON strings"
            )
        try:
            size = len(declaration_json.encode())
            if size > _MAX_EVENT_CLASSIFIER_METADATA_BYTES:
                raise _CoordinatorProtocolError("classifier declaration exceeds its byte limit")
            declaration = ClassifierDeclaration.model_validate_json(
                declaration_json, strict=True
            )
            canonical = declaration.model_dump_json()
            canonical_size = len(canonical.encode())
            if canonical_size > _MAX_EVENT_CLASSIFIER_METADATA_BYTES:
                raise _CoordinatorProtocolError("classifier declaration exceeds its byte limit")
            total_bytes += canonical_size
            if total_bytes > _MAX_EVENT_CLASSIFIER_METADATA_TOTAL_BYTES:
                raise _CoordinatorProtocolError(
                    "classifier metadata exceeds its total byte limit"
                )
        except (ValueError, TypeError, RecursionError) as exc:
            raise _CoordinatorProtocolError("invalid classifier declaration metadata") from exc
        metadata[node_id] = canonical
    return metadata


def _evaluation_metadata_mapping(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or len(value) > _MAX_EVENT_NODES:
        raise _CoordinatorProtocolError("evaluation metadata must be a bounded node mapping")
    metadata: dict[str, str] = {}
    total_bytes = 0
    for node_id, declaration_json in value.items():
        if (
            not isinstance(node_id, str)
            or len(node_id) > _MAX_EVENT_FIELD_LENGTH
            or not isinstance(declaration_json, str)
        ):
            raise _CoordinatorProtocolError(
                "evaluation metadata must map node IDs to JSON strings"
            )
        try:
            if len(declaration_json.encode()) > _MAX_EVENT_EVALUATION_METADATA_BYTES:
                raise _CoordinatorProtocolError("evaluation declaration exceeds its byte limit")
            declaration = EvaluationDeclaration.model_validate_json(
                declaration_json, strict=True
            )
            canonical = declaration.model_dump_json()
            canonical_size = len(canonical.encode())
            if canonical_size > _MAX_EVENT_EVALUATION_METADATA_BYTES:
                raise _CoordinatorProtocolError("evaluation declaration exceeds its byte limit")
            total_bytes += canonical_size
            if total_bytes > _MAX_EVENT_EVALUATION_METADATA_TOTAL_BYTES:
                raise _CoordinatorProtocolError(
                    "evaluation metadata exceeds its total byte limit"
                )
        except (ValueError, TypeError, RecursionError):
            # Validation errors can include credential-like extra fields from the payload.
            raise _CoordinatorProtocolError("invalid evaluation declaration metadata") from None
        metadata[node_id] = canonical
    return metadata


def _trace_header(header: AgentTraceHeader) -> TraceHeader:
    """The header the run snapshot carries, its runtime-specific part included."""
    return TraceHeader(
        status=header.status,
        model=header.model,
        duration_ms=header.duration_ms,
        usage=header.usage,
        turn_count=header.turn_count,
        tool_call_count=header.tool_call_count,
        external_run_id=header.external_run_id,
        stop_reason=header.stop_reason,
        native=header.native,
    )


def _validate_preparation_event(event: object) -> str:
    event_type = _event_type(event)
    if event_type == "prepared":
        _require_exact_event_keys(
            event,
            {
                "type",
                "node_ids",
                "graph",
                "node_types",
                "display_names",
                "display_name",
                "agent_field_schemas_json",
                "agent_instruction_lines",
                "agent_runtime_kinds",
                "agent_models",
                "standard_step_docstring_lines",
                "classifier_metadata_json",
                "evaluation_metadata_json",
                "step_interface_json",
                "input_declaration_json",
                "input",
                "run_name",
            }
            | ({"map_specs"} if "map_specs" in event else set()),
        )
        node_ids = _required_field(event, "node_ids")
        if not isinstance(node_ids, list) or any(
            type(node_id) is not str or len(node_id) > _MAX_EVENT_FIELD_LENGTH
            for node_id in node_ids
        ):
            raise _CoordinatorProtocolError(
                "field 'node_ids' must be a bounded list of bounded strings"
            )
        if len(node_ids) > _MAX_EVENT_NODES:
            raise _CoordinatorProtocolError("field 'node_ids' contains too many nodes")
        if len(node_ids) != len(set(node_ids)):
            raise _CoordinatorProtocolError("field 'node_ids' contains duplicates")
        _graph_mapping(event, "graph")
        run_name = _required_field(event, "run_name")
        if run_name is not None and (
            type(run_name) is not str or not 0 < len(run_name) <= MAX_RUN_NAME_LENGTH
        ):
            raise _CoordinatorProtocolError("field 'run_name' must be a bounded string or null")
        node_types = _string_mapping(event, "node_types")
        display_names = _string_mapping(event, "display_names")
        agent_field_schemas_json = _agent_field_schema_mapping(
            event, "agent_field_schemas_json"
        )
        agent_instruction_lines = _string_mapping(event, "agent_instruction_lines")
        agent_runtime_kinds = _string_mapping(event, "agent_runtime_kinds")
        agent_models = _string_mapping(event, "agent_models")
        standard_step_docstring_lines = _string_mapping(event, "standard_step_docstring_lines")
        classifier_metadata_json = _classifier_metadata_mapping(
            event["classifier_metadata_json"]
        )
        evaluation_metadata_json = _evaluation_metadata_mapping(
            event["evaluation_metadata_json"]
        )
        step_interface_json = _step_interface_mapping(event)
        unknown_interface_nodes = set(step_interface_json).difference(node_ids)
        if unknown_interface_nodes:
            raise _CoordinatorProtocolError(
                "field 'step_interface_json' references unknown node "
                f"{_bounded_ascii(min(unknown_interface_nodes))}"
            )
        unknown_classifier_nodes = set(classifier_metadata_json).difference(node_ids)
        if unknown_classifier_nodes:
            raise _CoordinatorProtocolError(
                "field 'classifier_metadata_json' references unknown node "
                f"{_bounded_ascii(min(unknown_classifier_nodes))}"
            )
        unknown_evaluation_nodes = set(evaluation_metadata_json).difference(node_ids)
        if unknown_evaluation_nodes:
            raise _CoordinatorProtocolError(
                "field 'evaluation_metadata_json' references unknown node "
                f"{_bounded_ascii(min(unknown_evaluation_nodes))}"
            )
        for node_id in node_ids:
            if node_id not in node_types:
                raise _CoordinatorProtocolError(
                    f"field 'node_types' is missing node {_bounded_ascii(node_id)}"
                )
            if node_id not in display_names:
                raise _CoordinatorProtocolError(
                    f"field 'display_names' is missing node {_bounded_ascii(node_id)}"
                )
            if node_id not in step_interface_json:
                raise _CoordinatorProtocolError(
                    f"field 'step_interface_json' is missing node {_bounded_ascii(node_id)}"
                )
        unknown_agent_nodes = set(agent_field_schemas_json).difference(node_ids)
        if unknown_agent_nodes:
            unknown = min(unknown_agent_nodes)
            raise _CoordinatorProtocolError(
                f"field 'agent_field_schemas_json' references unknown node "
                f"{_bounded_ascii(unknown)}"
            )
        if set(agent_runtime_kinds) != set(agent_field_schemas_json):
            raise _CoordinatorProtocolError(
                "field 'agent_runtime_kinds' must name exactly the agent nodes"
            )
        if not set(agent_models) <= set(agent_runtime_kinds):
            raise _CoordinatorProtocolError("field 'agent_models' must name only agent nodes")
        unknown_instruction_nodes = set(agent_instruction_lines).difference(node_ids)
        if unknown_instruction_nodes:
            unknown = min(unknown_instruction_nodes)
            raise _CoordinatorProtocolError(
                f"field 'agent_instruction_lines' references unknown node "
                f"{_bounded_ascii(unknown)}"
            )
        unknown_standard_step_docstring_nodes = set(standard_step_docstring_lines).difference(
            node_ids
        )
        if unknown_standard_step_docstring_nodes:
            unknown = min(unknown_standard_step_docstring_nodes)
            raise _CoordinatorProtocolError(
                f"field 'standard_step_docstring_lines' references unknown node "
                f"{_bounded_ascii(unknown)}"
            )
        display_name = event.get("display_name")
        if display_name is not None and (
            type(display_name) is not str or len(display_name) > _MAX_EVENT_FIELD_LENGTH
        ):
            raise _CoordinatorProtocolError("field 'display_name' must be a bounded string")
        if "map_specs" in event:
            specs = event["map_specs"]
            if not isinstance(specs, dict) or not set(specs) <= set(node_ids):
                raise _CoordinatorProtocolError("invalid map declaration nodes")
        _validate_prepared_input(event, node_ids)
        return event_type
    if event_type == "prepare_failed":
        _require_exact_event_keys(event, {"type", "code", "error", "traceback"})
        if event["code"] not in ("", INPUT_INVALID):
            raise _CoordinatorProtocolError("unknown preparation failure code")
        _string_field(event, "error", maximum_length=_MAX_EVENT_MESSAGE_LENGTH)
        _string_field(event, "traceback", maximum_length=_MAX_EVENT_TRACEBACK_LENGTH)
        return event_type
    if event_type == "rerun_accepted":
        _require_exact_event_keys(event, {"type"})
        return event_type
    if event_type == "rerun_refused":
        _require_exact_event_keys(event, {"type", "refusal"})
        _string_field(event, "refusal", maximum_length=_MAX_EVENT_RERUN_REFUSAL_LENGTH)
        return event_type
    if event_type == "log":
        return _validate_run_event(event)
    if event_type in _RUN_EVENT_TYPES:
        raise _CoordinatorProtocolError(
            f"unexpected preparation event type {_bounded_ascii(event_type)}"
        )
    raise _CoordinatorProtocolError(
        f"unknown preparation event type {_bounded_ascii(event_type)}"
    )


def _validate_prepared_input(event: dict[str, Any], node_ids: list[str]) -> None:
    declaration_json = _string_field(
        event, "input_declaration_json", maximum_length=_MAX_EVENT_INPUT_DECLARATION_LENGTH
    )
    run_input = _required_field(event, "input")
    if declaration_json == "":
        if run_input is not None:
            raise _CoordinatorProtocolError(
                "field 'input' is present but the workflow declares no input"
            )
        return
    try:
        declaration = WorkflowInputDeclaration.model_validate_json(declaration_json)
        # Absent values mean they exceeded the display bound; the run still executes.
        prepared = (
            None
            if run_input is None
            else PreparedRunInput.model_validate(run_input, strict=True)
        )
    except (ValueError, TypeError, RecursionError) as exc:
        # Validation errors may echo user values; keep those out of protocol diagnostics.
        raise _CoordinatorProtocolError("invalid run input metadata") from exc
    if prepared is not None and len(prepared.values_json) > MAX_PREPARED_INPUT_LENGTH:
        raise _CoordinatorProtocolError("field 'input' exceeds the maximum length")
    unknown_consumers = set(declaration.consumer_node_ids).difference(node_ids)
    if unknown_consumers:
        raise _CoordinatorProtocolError(
            "field 'input_declaration_json' references unknown node "
            f"{_bounded_ascii(min(unknown_consumers))}"
        )


def _validate_run_event(event: object, *, validate_result: bool = True) -> str:
    event_type = _event_type(event)
    if event_type not in _RUN_EVENT_TYPES:
        raise _CoordinatorProtocolError(f"unknown run event type {_bounded_ascii(event_type)}")
    if event_type == "machine_step":
        _require_exact_event_keys(event, {"type", "request_json"})
        _string_field(event, "request_json", maximum_length=_MAX_EVENT_MESSAGE_LENGTH)
    elif event_type in {"wait_armed", "wait_resolved"}:
        keys = {"type", "node_id"}
        if event_type == "wait_armed":
            keys.add("kind")
        _require_exact_event_keys(event, keys)
        _string_field(event, "node_id", maximum_length=_MAX_EVENT_FIELD_LENGTH)
        if event_type == "wait_armed":
            kind = _string_field(event, "kind", maximum_length=32)
            if kind not in WAIT_KIND_SLOT:
                raise _CoordinatorProtocolError("invalid wait kind")
    elif event_type == "wait_snapshot":
        _require_exact_event_keys(event, {"type", "snapshot"})
        try:
            FinalWaitSnapshot.model_validate_json(_required_field(event, "snapshot"))
        except (ValueError, TypeError) as exc:
            raise _CoordinatorProtocolError("invalid final wait snapshot") from exc
    elif event_type == "running":
        _require_exact_event_keys(event, {"type", "timestamp"})
        _timestamp_field(event, "timestamp")
    elif event_type == "nodes_expanded":
        _require_exact_event_keys(event, {"type", "expansion"})
        _string_field(event, "expansion", maximum_length=_MAX_EVENT_MESSAGE_LENGTH)
    elif event_type == "node_reused":
        _require_exact_event_keys(event, {"type", "reused_output"})
        try:
            ReusedOutputRecord.model_validate_json(_required_field(event, "reused_output"))
        except (ValueError, TypeError) as exc:
            raise _CoordinatorProtocolError("invalid reused output") from exc
    elif event_type == "node_retrying":
        _require_exact_event_keys(
            event, {"type", "node_id", "timestamp", "attempt", "max_attempts", "error"}
        )
        _string_field(event, "node_id", maximum_length=_MAX_EVENT_FIELD_LENGTH)
        _timestamp_field(event, "timestamp")
        _string_field(event, "error", maximum_length=_MAX_EVENT_FIELD_LENGTH)
        attempt, max_attempts = event["attempt"], event["max_attempts"]
        if (
            type(attempt) is not int
            or type(max_attempts) is not int
            or not 2 <= attempt <= max_attempts <= MAX_GENERATION
        ):
            raise _CoordinatorProtocolError("invalid retry attempt")
    elif event_type in _NODE_EVENT_TYPES:
        expected = {"type", "node_id", "timestamp"}
        if event_type == "node_failed":
            expected.update({"error", "error_type"})
            if "error_code" in event:
                expected.add("error_code")
        if event_type == "node_skipped":
            expected.add("reason")
        if event_type == "node_succeeded" and "saved_output" in event:
            expected.add("saved_output")
        _require_exact_event_keys(event, expected)
        _string_field(event, "node_id", maximum_length=_MAX_EVENT_FIELD_LENGTH)
        _timestamp_field(event, "timestamp")
        if event_type == "node_failed":
            _string_field(event, "error", maximum_length=_MAX_EVENT_MESSAGE_LENGTH)
            _string_field(event, "error_type", maximum_length=256)
            if "error_code" in event and not is_failure_code(event["error_code"]):
                raise _CoordinatorProtocolError("invalid node failure code")
        if event_type == "node_skipped":
            _string_field(event, "reason", maximum_length=_MAX_EVENT_FIELD_LENGTH)
    elif event_type == "agent_evidence":
        _require_exact_event_keys(event, {"type", "node_id", "event"})
        _string_field(event, "node_id", maximum_length=_MAX_EVENT_FIELD_LENGTH)
        if type(_required_field(event, "event")) is not str:
            raise _CoordinatorProtocolError("field 'event' must be a JSON string")
    elif event_type == "classifier_evidence":
        _require_exact_event_keys(event, {"type", "node_id", "event"})
        _string_field(event, "node_id", maximum_length=_MAX_EVENT_FIELD_LENGTH)
        agent_event = _required_field(event, "event")
        if type(agent_event) is not dict:
            raise _CoordinatorProtocolError("field 'event' must be a dict")
    elif event_type == "step_result":
        _require_exact_event_keys(event, {"type", "node_id", "value_json"})
        _string_field(event, "node_id", maximum_length=_MAX_EVENT_FIELD_LENGTH)
        validate_workflow_result_document(_required_field(event, "value_json"), set())
    elif event_type in {"step_inputs", "step_output"}:
        payload_key = "inputs" if event_type == "step_inputs" else "output"
        _require_exact_event_keys(event, {"type", "node_id", payload_key})
        _string_field(event, "node_id", maximum_length=_MAX_EVENT_FIELD_LENGTH)
        if type(_required_field(event, payload_key)) is not str:
            raise _CoordinatorProtocolError(f"field '{payload_key}' must be a JSON string")
    elif event_type == "evaluation_submitted":
        _require_exact_event_keys(event, {"type", "node_id", "submission"})
        _string_field(event, "node_id", maximum_length=_MAX_EVENT_FIELD_LENGTH)
        try:
            EvaluationRequest.model_validate(_required_field(event, "submission"))
        except (TypeError, ValueError) as error:
            raise _CoordinatorProtocolError("Invalid evaluation submission") from error
    elif event_type == "log":
        _require_exact_event_keys(
            event,
            {"type", "timestamp", "level", "node_id", "message"}
            | ({"channel", "attempt"} if "channel" in event else set()),
        )
        timestamp = _timestamp_field(event, "timestamp")
        try:
            datetime.fromtimestamp(timestamp)
        except (OSError, OverflowError, ValueError) as exc:
            raise _CoordinatorProtocolError(
                "field 'timestamp' is outside the supported datetime range"
            ) from exc
        level = _required_field(event, "level")
        if type(level) is not int or not -(2**31) <= level < 2**31:
            raise _CoordinatorProtocolError("field 'level' must be a bounded integer")
        _string_field(event, "node_id", maximum_length=_MAX_EVENT_FIELD_LENGTH)
        _string_field(event, "message", maximum_length=_MAX_EVENT_MESSAGE_LENGTH)
        if "channel" in event:
            if event["channel"] not in {"stdout", "stderr", "log"}:
                raise _CoordinatorProtocolError("invalid activity channel")
            _string_field(event, "attempt", maximum_length=_MAX_EVENT_FIELD_LENGTH)
    else:
        status = _string_field(
            event,
            "status",
            maximum_length=_MAX_EVENT_FIELD_LENGTH,
        )
        if status not in _TERMINAL_STATUSES:
            raise _CoordinatorProtocolError(f"invalid terminal status {_bounded_ascii(status)}")
        if status == "success":
            _require_exact_event_keys(
                event,
                {"type", "status", "result_manifest_sha256"}
                | ({"machine_outcome_json"} if "machine_outcome_json" in event else set()),
            )
            if validate_result:
                _result_manifest_digest_from_event(event)
        elif status == "failed":
            coded = {"error_code"} if "error_code" in event else set()
            _require_exact_event_keys(event, {"type", "status", "error"} | coded)
            _string_field(event, "error", maximum_length=_MAX_EVENT_MESSAGE_LENGTH)
            if "error_code" in event and event["error_code"] != OUTPUT_INVALID:
                raise _CoordinatorProtocolError("invalid run failure code")
        else:
            _require_exact_event_keys(event, {"type", "status"})
    return event_type


def _is_provisional_success_event(event: object) -> bool:
    return (
        type(event) is dict
        and event.get("type") == "terminal"
        and event.get("status") == "success"
    )


def _event_after_provisional_success(event_queue: Any) -> object | None:
    """Return the first post-success event after a quiesced writer, if any."""
    for _ in range(3):
        try:
            return event_queue.get(timeout=0.02)
        except queue.Empty:
            continue
    return None


def _close_run_controls(handle: _RunHandle) -> None:
    if handle.controls is not None:
        handle.controls.close()
    if handle.cancel_writer is not None:
        handle.cancel_writer.close()


def _close_event_queue(event_queue: Any) -> None:
    event_queue.close()
    join_thread = getattr(event_queue, "join_thread", None)
    if callable(join_thread):
        join_thread()


def _result_manifest_digest_from_event(event: dict[str, Any]) -> str:
    digest = _string_field(event, "result_manifest_sha256")
    if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
        raise _CoordinatorProtocolError(
            "field 'result_manifest_sha256' must be a lowercase hexadecimal SHA-256"
        )
    return digest


def _event_type(event: object) -> str:
    if type(event) is not dict:
        raise _CoordinatorProtocolError(f"event must be a dict, got {type(event).__name__}")
    event_type = _required_field(event, "type")
    if type(event_type) is not str:
        raise _CoordinatorProtocolError("field 'type' must be a string")
    if len(event_type) > _MAX_EVENT_FIELD_LENGTH:
        raise _CoordinatorProtocolError("field 'type' exceeds the maximum length")
    return event_type


def _required_field(event: dict[str, Any], field: str) -> Any:
    if field not in event:
        raise _CoordinatorProtocolError(f"missing required field {field!r}")
    return event[field]


def _string_field(
    event: dict[str, Any],
    field: str,
    *,
    maximum_length: int = _MAX_EVENT_FIELD_LENGTH,
) -> str:
    value = _required_field(event, field)
    if type(value) is not str:
        raise _CoordinatorProtocolError(f"field {field!r} must be a string")
    if len(value) > maximum_length:
        raise _CoordinatorProtocolError(f"field {field!r} exceeds the maximum length")
    return value


def _timestamp_field(event: dict[str, Any], field: str) -> float | int:
    value = _required_field(event, field)
    if type(value) is int and abs(value) <= _MAX_EVENT_TIMESTAMP_MAGNITUDE:
        return value
    if (
        type(value) is float
        and math.isfinite(value)
        and abs(value) <= _MAX_EVENT_TIMESTAMP_MAGNITUDE
    ):
        return value
    raise _CoordinatorProtocolError(f"field {field!r} must be a bounded finite number")


def _string_mapping(
    event: dict[str, Any],
    field: str,
    *,
    maximum_value_length: int | None = _MAX_EVENT_FIELD_LENGTH,
) -> Mapping[str, str]:
    value = _required_field(event, field)
    if (
        type(value) is not dict
        or len(value) > _MAX_EVENT_NODES
        or any(
            type(key) is not str
            or type(item) is not str
            or len(key) > _MAX_EVENT_FIELD_LENGTH
            or (maximum_value_length is not None and len(item) > maximum_value_length)
            for key, item in value.items()
        )
    ):
        raise _CoordinatorProtocolError(f"field {field!r} must map bounded strings to strings")
    return value


def _step_interface_mapping(event: dict[str, Any]) -> Mapping[str, str]:
    value = _string_mapping(event, "step_interface_json", maximum_value_length=None)
    total_bytes = 0
    for interface_json in value.values():
        try:
            encoded_size = len(interface_json.encode("utf-8"))
            if encoded_size > _MAX_EVENT_STEP_INTERFACE_BYTES:
                raise _CoordinatorProtocolError("step interface exceeds its byte limit")
            total_bytes += encoded_size
            if total_bytes > _MAX_EVENT_STEP_INTERFACES_TOTAL_BYTES:
                raise _CoordinatorProtocolError("step interfaces exceed their total byte limit")
            StepInterface.model_validate_json(interface_json, strict=True)
        except (ValueError, TypeError, RecursionError) as exc:
            # Schema errors may echo user values; keep those out of protocol diagnostics.
            raise _CoordinatorProtocolError("invalid step interface metadata") from exc
    return value


def _agent_field_schema_mapping(event: dict[str, Any], field: str) -> Mapping[str, str]:
    value = _string_mapping(event, field, maximum_value_length=None)
    total_bytes = 0
    for schema_json in value.values():
        try:
            encoded_size = len(schema_json.encode("utf-8"))
            schema = json.loads(schema_json)
        except (UnicodeEncodeError, json.JSONDecodeError) as exc:
            raise _CoordinatorProtocolError(
                f"field {field!r} values must be UTF-8 JSON objects"
            ) from exc
        if encoded_size > _MAX_EVENT_AGENT_FIELD_SCHEMA_BYTES:
            raise _CoordinatorProtocolError(
                f"field {field!r} values must not exceed "
                f"{_MAX_EVENT_AGENT_FIELD_SCHEMA_BYTES} UTF-8 bytes"
            )
        total_bytes += encoded_size
        if type(schema) is not dict or set(schema) != {"inputs", "outputs"}:
            raise _CoordinatorProtocolError(
                f"field {field!r} values must contain only input and output schemas"
            )
        for schemas in schema.values():
            if type(schemas) is not list or len(schemas) > _MAX_EVENT_NODES:
                raise _CoordinatorProtocolError(
                    f"field {field!r} inputs and outputs must be bounded lists"
                )
            if any(
                type(item) is not dict
                or set(item) != {"name", "type", "description"}
                or type(item["name"]) is not str
                or not item["name"]
                or len(item["name"]) > _MAX_EVENT_FIELD_LENGTH
                or type(item["type"]) is not str
                or len(item["type"]) > _MAX_EVENT_FIELD_LENGTH
                or type(item["description"]) is not str
                or len(item["description"]) > _MAX_EVENT_MESSAGE_LENGTH
                for item in schemas
            ):
                raise _CoordinatorProtocolError(
                    f"field {field!r} contains an invalid invocation field schema"
                )
    if total_bytes > _MAX_EVENT_AGENT_FIELD_SCHEMAS_TOTAL_BYTES:
        raise _CoordinatorProtocolError(
            f"field {field!r} must not exceed "
            f"{_MAX_EVENT_AGENT_FIELD_SCHEMAS_TOTAL_BYTES} total UTF-8 bytes"
        )
    return value


def _graph_mapping(event: dict[str, Any], field: str) -> Mapping[str, list[str]]:
    value = _required_field(event, field)
    if (
        type(value) is not dict
        or len(value) > _MAX_EVENT_NODES
        or any(
            type(key) is not str
            or len(key) > _MAX_EVENT_FIELD_LENGTH
            or not isinstance(children, list)
            or len(children) > _MAX_EVENT_NODES
            or any(type(child) is not str for child in children)
            for key, children in value.items()
        )
    ):
        raise _CoordinatorProtocolError(f"field {field!r} must map strings to lists of strings")
    if any(
        len(child) > _MAX_EVENT_FIELD_LENGTH
        for children in value.values()
        for child in children
    ):
        raise _CoordinatorProtocolError(f"field {field!r} contains an oversized node ID")
    if sum(len(children) for children in value.values()) > _MAX_EVENT_EDGES:
        raise _CoordinatorProtocolError(f"field {field!r} contains too many edges")
    return value


def _require_exact_event_keys(
    event: dict[str, Any],
    expected: set[str],
) -> None:
    actual = set(event)
    if actual != expected:
        extra = sorted(actual - expected)
        missing = sorted(expected - actual)
        if extra:
            raise _CoordinatorProtocolError(
                f"unexpected event field {_bounded_ascii(extra[0])}"
            )
        raise _CoordinatorProtocolError(f"missing required field {_bounded_ascii(missing[0])}")


def _bounded_ascii(value: object, limit: int = 80) -> str:
    if type(value) is str:
        rendered = str.__repr__(value)
    elif type(value) is int:
        # Avoid both unbounded work and Python's configurable integer-to-string
        # digit limit when describing hostile protocol values.
        rendered = "<int>" if value.bit_length() > 256 else str(value)
    elif type(value) is float:
        rendered = repr(value)
    elif type(value) is bool:
        rendered = "True" if value else "False"
    elif value is None:
        rendered = "None"
    else:
        rendered = f"<{type(value).__name__}>"
    if len(rendered) <= limit:
        return rendered
    return rendered[: limit - 3] + "..."


def _protocol_fault_message(
    event: object, exc: _CoordinatorProtocolError, limit: int = 400
) -> str:
    if type(event) is dict:
        raw_type = dict.get(event, "type", "<missing>")
        event_label = _bounded_ascii(raw_type)
    else:
        event_label = type(event).__name__
    message = f"Malformed coordinator event {event_label}: {exc}"
    return message if len(message) <= limit else message[: limit - 3] + "..."


def _teardown_process_group(
    process: multiprocessing.Process,
    windows_job: WindowsJob | None,
    *,
    wait_before_term: float = 0.0,
    term_grace: float = 1.0,
    kill_grace: float = 1.0,
) -> _ProcessGroupTeardown:
    """Boundedly stop a coordinator session and all of its descendants."""
    if process.pid is None:
        close_job(windows_job)
        return _ProcessGroupTeardown(True, process.exitcode)
    if wait_before_term:
        process.join(timeout=wait_before_term)
    natural_exitcode = process.exitcode if not process.is_alive() else None
    if os.name != "nt":
        group_signalled = _signal_coordinator_group(process.pid, signal.SIGTERM)
        if not group_signalled and process.is_alive():
            process.terminate()
    elif process.is_alive():
        process.terminate()
    quiesced = _wait_for_coordinator_group_quiescence(process, term_grace)
    if not quiesced:
        if os.name != "nt":
            group_signalled = _signal_coordinator_group(process.pid, signal.SIGKILL)
            if not group_signalled and process.is_alive():
                process.kill()
        elif hasattr(process, "kill"):
            process.kill()
        quiesced = _wait_for_coordinator_group_quiescence(process, kill_grace)
    close_job(windows_job)
    return _ProcessGroupTeardown(quiesced, natural_exitcode)


def _wait_for_coordinator_group_quiescence(
    process: multiprocessing.Process,
    timeout: float,
) -> bool:
    """Wait boundedly for both the coordinator and its descendants to stop."""
    process_group = process.pid
    if process_group is None:
        return not process.is_alive()
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        process_alive = process.is_alive()
        group_alive = os.name != "nt" and _coordinator_group_has_live_members(process_group)
        if not process_alive and not group_alive:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        poll_interval = min(_PROCESS_GROUP_POLL_INTERVAL_SECONDS, remaining)
        if process_alive:
            process.join(timeout=poll_interval)
        else:
            time.sleep(poll_interval)


def _signal_coordinator_group(process_group: int, signal_number: int) -> bool:
    try:
        os.killpg(process_group, signal_number)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _coordinator_group_exists(process_group: int) -> bool | None:
    try:
        os.killpg(process_group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return None
    return True


def _coordinator_group_has_live_members(process_group: int) -> bool:
    """Treat dead or irreversibly exiting groups as quiesced."""
    group_exists = _coordinator_group_exists(process_group)
    if group_exists is False:
        return False
    if group_exists is None:
        return True
    if sys.platform == "linux":
        # Minimal Linux installations need no ps executable: use the same
        # /proc reader as restart cleanup, including its zombie classification.
        try:
            return process_group_has_live_members(process_group)
        except RunProcessLookupError:
            return True
    try:
        completed = subprocess.run(
            ["/bin/ps", "-axo", "pgid=,stat="],
            check=True,
            capture_output=True,
            text=True,
            timeout=1.0,
        )
    except (OSError, subprocess.SubprocessError):
        return True
    for line in completed.stdout.splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        try:
            pgid = int(fields[0])
        except ValueError:
            continue
        state = fields[1]
        dead = state.startswith(("Z", "X"))
        irreversibly_exiting = state.startswith("?") and "E" in state[1:]
        if pgid == process_group and not (dead or irreversibly_exiting):
            return True
    return False
