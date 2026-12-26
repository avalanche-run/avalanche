"""Runs, their nodes and sequences survive operator restarts; unfinished runs are failed."""

from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

import grpc
import pytest

import avalanche as ava
from runtime.operator import operator as operator_module
from runtime.operator import run_processes
from runtime.operator.client import GrpcStateProvider
from runtime.operator.input_files import InputFileStaging, StagedInputFile
from runtime.operator.machine_control import machine_head
from runtime.operator.models import (
    NodeState,
    NodeStatus,
    NodeStatusChanged,
    RunInput,
    RunState,
    RunStatus,
    TerminalSealDescriptor,
    TriggerKind,
    WorkflowTopology,
)
from runtime.operator.operator import OPERATOR_RESTARTED_REASON, Operator, RunAlreadyExistsError
from runtime.operator.proto import operator_pb2 as pb
from runtime.operator.proto import operator_pb2_grpc as pb_grpc
from runtime.operator.run_processes import (
    RunProcess,
    RunProcessLookupError,
    RunProcessStopError,
    identify_run_process,
    stop_run_process,
)
from runtime.operator.server import serve as serve_operator
from runtime.operator.state import OperatorStateStore, StateRowError, StateStoreError
from runtime.operator.state.metadata import OperatorMetadataTable
from runtime.operator.state.runs import RunRequest, RunsTable, StoredRun
from runtime.operator.step_io import StepIo, StepValuePreview, StepValuePreviewKind

_FLOWS = """import time

import avalanche as ava


class Greeting(ava.BaseInput):
    name: str = "world"


class Tenant(ava.RunContext):
    tenant: str = "none"


@ava.source
def greet(payload: Greeting, ctx: Tenant) -> str:
    return f"hello {payload.name} from {ctx.tenant}"


@ava.step
def shout(text: str) -> str:
    return text.upper()


@ava.workflow(input=Greeting, context=Tenant, run_name="Greet {name}")
def quick():
    return shout(greet())


class Document(ava.BaseInput):
    document: ava.File


@ava.source
def read_document(payload: Document) -> str:
    return payload.document.read_bytes().decode()


@ava.workflow(input=Document)
def documents():
    return read_document()


@ava.source
def wait_long() -> int:
    time.sleep(300)
    return 1


@ava.step
def after_wait(value: int) -> int:
    return value


@ava.workflow
def sleepy():
    return after_wait(wait_long())
"""

# Runs an operator in its own process, starts the sleepy workflow and reports the run
# once its first step is running, then waits to be killed.
_KILLED_OPERATOR = """
import json, sys, time
from runtime.operator.models import NodeStatus
from runtime.operator.operator import Operator

operator = Operator(
    [sys.argv[1]], watch=False, schedule=False, state_db=sys.argv[2], prepare_timeout=120
)
run_id = operator.start_run("sleepy")
deadline = time.monotonic() + 120
while operator.get_run(run_id).nodes.get("wait_long_1") is None or (
    operator.get_run(run_id).nodes["wait_long_1"].status is not NodeStatus.RUNNING
):
    assert time.monotonic() < deadline, "sleepy run did not start"
    time.sleep(0.05)
print(json.dumps({
    "run_id": run_id,
    "coordinator": operator._active_runs[run_id].process.pid,
    "sequence": operator.current_sequence,
}), flush=True)
sys.stdin.read()
"""

_MAP_FLOW = """import avalanche as ava
@ava.source
def items():
    return [2, 3, 5]
@ava.step
def scale(item):
    return item * 10
@ava.step
def edit(item):
    return item + 1
@ava.workflow
def mapped():
    return edit.map(scale.map(items()))
@ava.step
def slow(item):
    import time
    time.sleep(0.15)
    return item
@ava.workflow
def limited():
    future = slow.map(
        [f"in/{v}" for v in range(20)], max_items=20,
        max_parallel=4, labels=[f"tbl/{v}" for v in range(20)],
    )
    return future
"""


@pytest.mark.parametrize("stop_signal", [signal.SIGKILL, signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("child_kind", ["executing", "parked"])
def test_native_call_restart_reattaches_one_child(tmp_path, stop_signal, child_kind):
    fixture = Path(__file__).parents[1] / "fixtures" / "local_machine.py"
    db = tmp_path / "calls.sqlite"
    journal = tmp_path / "delivery"
    script = """
import json, select, signal, sys, time
from runtime.operator.operator import Operator
op = Operator([sys.argv[1]], watch=False, schedule=False, state_db=sys.argv[2],
              webhook_port=0)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
parked = sys.argv[3] == 'parked'
try:
    parent = op.start_run('gated_parent' if parked else 'call_parent',
                          input={'id': 101, 'target': 'slow_child', 'journal': sys.argv[4]})
    until = time.monotonic() + 60
    while time.monotonic() < until:
        with op._state_store.transaction() as connection:
            row = connection.execute('SELECT child_run_id FROM run_waits WHERE parent_run_id=?',
                                     (parent,)).fetchone()
        if row is not None and op.get_run(row[0]).status.value == (
                'waiting' if parked else 'running'):
            print(json.dumps({'parent': parent, 'child': row[0]}), flush=True)
            break
        time.sleep(.02)
    else:
        raise RuntimeError('parent did not park')
    # Python runs signal handlers only on the main thread, between bytecodes.
    # When the kernel delivers the stop signal to an operator thread, a main
    # thread blocked in read() never wakes; a short wait lets it run.
    # The test holds stdin open: it closes when the test process is gone.
    while not select.select([sys.stdin], [], [], .05)[0]:
        pass
finally:
    op.close()
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(fixture), str(db), child_kind, str(journal)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env={**os.environ, "GRPC_VERBOSITY": "ERROR"},
    )
    try:
        import select
        ready, _, _ = select.select([process.stdout], [], [], 90)
        assert ready, "operator did not report a parked call"
        ids = json.loads(process.stdout.readline())
        process.send_signal(stop_signal)
        process.wait(timeout=20)
        op = Operator([str(fixture)], watch=False, schedule=False, state_db=db, webhook_port=0)
        try:
            parent = op.get_run(ids["parent"])
            assert parent.status != RunStatus.CANCELLED, parent
            if child_kind == "parked":
                assert op.get_run(ids["child"]).status == RunStatus.WAITING
                op._machine_host.send(
                    ids["child"], "approved", {}, "approve-once"
                )
            until = time.monotonic() + 60
            while op.get_run(ids["parent"]).status not in _TERMINAL:
                assert time.monotonic() < until
                assert op.fatal_error is None, op.fatal_error
                time.sleep(.02)
            parent = op.get_run(ids["parent"])
            if child_kind == "executing":
                assert op.get_run(ids["child"]).status == RunStatus.FAILED
                assert parent.status == RunStatus.FAILED, parent
                assert sum("child_run_failed" in (node.error or "")
                           for node in parent.nodes.values()) == 1
            else:
                assert op.get_run(ids["child"]).status == RunStatus.SUCCESS
                assert parent.status == RunStatus.SUCCESS, parent
                assert Path(str(journal) + ".dependent").read_text() == "delivered\n"
            links = op.run_links(ids["parent"])["children"]
            assert len(links) == 1 and links[0].child_run_id == ids["child"]
            with op._state_store.transaction() as connection:
                rows = connection.execute("SELECT response_json FROM run_waits").fetchall()
            assert len(rows) == 1 and ids["child"] in rows[0][0]
            if child_kind == "executing":
                assert "child_run_failed" in rows[0][0]
        finally:
            op.close()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        process.communicate(timeout=10)


def test_mapped_run_topology_and_item_metadata_survive_restart(tmp_path):
    path = tmp_path / "mapped.py"
    path.write_text(_MAP_FLOW)
    db = tmp_path / "operator.sqlite"
    operator = _operator(path, db)
    try:
        run_id = operator.start_run("mapped")
        run = _wait_terminal(operator, run_id)
        assert run.status is RunStatus.SUCCESS
        assert run.expansions == {"scale_1": 3, "edit_1": 3}
        assert run.nodes["edit_1[2]"].map_index == 2
        # A limited, labelled map: replay node events in order and count the
        # children running at once.
        updates = operator.subscribe_operator_updates()
        limited_id = operator.start_run("limited")
        running: set[str] = set()
        peak = 0
        deadline = time.monotonic() + 120
        while operator.get_run(limited_id).status not in _TERMINAL or not updates.empty():
            assert time.monotonic() < deadline
            try:
                envelope = updates.get(timeout=0.1)
            except queue.Empty:
                continue
            change = envelope.update.change
            if isinstance(change, NodeStatusChanged) and change.node_id.startswith("slow_1["):
                if change.status is NodeStatus.RUNNING:
                    running.add(change.node_id)
                else:
                    running.discard(change.node_id)
                peak = max(peak, len(running))
        assert peak == 4
        limited = operator.get_run(limited_id)
        assert limited.status is RunStatus.SUCCESS
        labels = [f"tbl/{i}" for i in range(20)]
        assert [limited.nodes[f"slow_1[{i}]"].label for i in range(20)] == labels
    finally:
        operator.close()
    restarted = _operator(path, db)
    try:
        restored = restarted.get_run(run_id)
        assert restored.status is RunStatus.SUCCESS
        assert restored.expansions == {"scale_1": 3, "edit_1": 3}
        assert restored.nodes["edit_1[2]"].map_parent == "edit_1"
        assert restored.nodes["edit_1[2]"].map_index == 2
        assert set(restored.nodes) == set(run.nodes)
        limited = restarted.get_run(limited_id)
        assert [limited.nodes[f"slow_1[{i}]"].label for i in range(20)] == labels
        assert limited.nodes["slow_1[7]"].name.endswith("[tbl/7]")
    finally:
        restarted.close()


_TERMINAL = {RunStatus.SUCCESS, RunStatus.FAILED, RunStatus.CANCELLED}


@pytest.fixture
def flows(tmp_path) -> Path:
    path = tmp_path / "flows.py"
    path.write_text(_FLOWS)
    return path


def _operator(flows: Path, state_db: Path) -> Operator:
    # A generous preparation timeout keeps these tests steady on a busy machine.
    return Operator(
        [str(flows)],
        watch=False,
        schedule=False,
        webhook_port=0,
        state_db=state_db,
        prepare_timeout=120,
    )


def _wait_terminal(operator: Operator, run_id: str) -> RunState:
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        run = operator.get_run(run_id)
        if run is not None and run.status in _TERMINAL:
            return run
        time.sleep(0.03)
    pytest.fail(f"Run {run_id} did not finish")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _process_alive(pid: int) -> bool:
    state = subprocess.run(
        ["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def _wait_until(predicate, seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.05)


def _node_view(run: RunState) -> list[tuple]:
    return [
        (node.node_id, node.status, node.started_at, node.ended_at, node.error, node.step_io)
        for node in run.nodes.values()
    ]


# ── Adapter ──────────────────────────────────────────────


def _stored_run() -> StoredRun:
    run = RunState(
        run_id="run-1",
        flow_name="Quick",
        status=RunStatus.RUNNING,
        triggered_at=1_700_000_000.5,
        started_at=12.25,
        triggered_by=TriggerKind.API,
        workflow_id="flows.py::quick",
        workflow_display_name="Quick",
        topology=WorkflowTopology(
            node_ids=("a", "b"),
            graph=(("a", ()), ("b", ("a",))),
            node_types=(("a", "source"), ("b", "step")),
            display_names=(("a", "A"), ("b", "B")),
            input_declaration_json='{"fields": []}',
        ),
        input=RunInput(values_json='{"name": "x"}', supplied_fields=("name",)),
    )
    run.nodes["a"] = NodeState(
        "a",
        "A",
        "source",
        status=NodeStatus.SUCCESS,
        started_at=12.5,
        ended_at=13.0,
        step_io=StepIo(
            inputs=(),
            output=StepValuePreview(
                kind=StepValuePreviewKind.JSON,
                type_name="str",
                preview_json='"x"',
                truncated=False,
            ),
        ),
    )
    run.nodes["b"] = NodeState("b", "B", "step", status=NodeStatus.RUNNING, started_at=13.0)
    return StoredRun(
        run=run,
        created_sequence=4,
        revision=9,
        activity_sequence=2,
        node_revisions={"a": 8, "b": 9},
    )


def test_runs_table_round_trips_runs_nodes_requests_and_processes():
    stored = _stored_run()
    request = RunRequest(
        input={"name": "x", "file": {"kind": "file", "size": 3}},
        context={"tenant": "local"},
        input_files=(StagedInputFile("a" * 32 + "/notes.txt", "notes.txt", "", "b" * 64, 3),),
    )
    process = RunProcess(
        process_group=4321,
        started="Mon Nov  2 10:00:00 2026",
        booted="Thu Oct  8 03:04:29 2026",
    )
    store = OperatorStateStore.open(":memory:")
    try:
        with store.transaction() as connection:
            RunsTable.create(connection, stored, request, process)
        run = stored.run
        run.status = RunStatus.FAILED
        run.ended_at = 14.0
        run.nodes["b"].status = NodeStatus.FAILED
        run.nodes["b"].error = "boom"
        run.terminal_seal = TerminalSealDescriptor(
            activity_id="terminal_seal:run-1:3",
            run_sequence=3,
            timestamp=datetime(2026, 11, 2, 10, 0, 1),
            terminal_status=RunStatus.FAILED,
            reason="why",
        )
        updated = StoredRun(
            run=run,
            created_sequence=4,
            revision=11,
            activity_sequence=3,
            node_revisions={"a": 8, "b": 11},
        )
        with store.transaction() as connection:
            RunsTable.update(connection, updated, ("b",))
        with store.transaction() as connection:
            (loaded,) = RunsTable.load_all(connection)
            stored_request = RunsTable.read_request(connection, "run-1")
    finally:
        store.close()

    assert loaded.stored.run == run
    assert list(loaded.stored.run.nodes) == ["a", "b"]
    assert (loaded.stored.created_sequence, loaded.stored.revision) == (4, 11)
    assert loaded.stored.activity_sequence == 3
    assert dict(loaded.stored.node_revisions) == {"a": 8, "b": 11}
    assert loaded.process == process
    assert stored_request == request


def test_a_stored_run_that_does_not_match_its_model_is_an_error_not_skipped():
    store = OperatorStateStore.open(":memory:")
    try:
        with store.transaction() as connection:
            RunsTable.create(connection, _stored_run(), RunRequest(), None)
            connection.execute("UPDATE runs SET topology_json = '{\"graph\": 3}'")
        with pytest.raises(StateRowError), store.transaction() as connection:
            RunsTable.load_all(connection)
    finally:
        store.close()


# ── Restart ──────────────────────────────────────────────


def test_finished_runs_survive_a_restart_with_their_state_revisions_and_sequences(
    flows, tmp_path
):
    state_db = tmp_path / "state" / "state.db"
    first = _operator(flows, state_db)
    try:
        run_id = first.start_run("quick", input={"name": "ada"}, context={"tenant": "t"})
        before = _wait_terminal(first, run_id)
        summaries = first.list_run_summaries().runs
        snapshot = first.get_latest_run_snapshot(
            run_id, operator_instance_id=first.operator_instance_id
        )
        sequence = first.current_sequence
        old_instance = first.operator_instance_id
        project = first.list_workflows()[0].project
        assert project and {run.project for run in summaries} == {project}
        # As left by a version whose rows had no project: the next start finds it again.
        with first._state_store.transaction() as connection:
            connection.execute("UPDATE runs SET project = ''")
    finally:
        first.close()

    second = _operator(flows, state_db)
    try:
        assert second.operator_instance_id != old_instance
        assert second.current_sequence >= sequence
        assert second.list_run_summaries(project=project).runs == summaries
        assert second.list_run_summaries(project="another").runs == ()
        after = second.get_run(run_id)
        assert after.status is RunStatus.SUCCESS
        assert _node_view(after) == _node_view(before)
        assert after.input == before.input
        # The run name was filled once from the validated input and stored.
        assert before.run_name == after.run_name == "Greet ada"
        assert after.topology == before.topology
        assert after.terminal_seal == before.terminal_seal
        assert second.list_run_summaries().runs == summaries
        restored = second.get_latest_run_snapshot(
            run_id, operator_instance_id=second.operator_instance_id
        )
        assert restored.summary == snapshot.summary
        assert [
            (node.node_id, node.status, node.revision, node.step_io) for node in restored.nodes
        ] == [
            (node.node_id, node.status, node.revision, node.step_io) for node in snapshot.nodes
        ]
        assert restored.as_of_sequence >= snapshot.as_of_sequence

        # New publications continue after every sequence the first operator used.
        next_id = second.start_run("quick")
        # A field the caller left out fills the name with its declared default.
        assert _wait_terminal(second, next_id).run_name == "Greet world"
        assert second.list_run_summaries().runs[0].created_sequence > sequence
        with pytest.raises(RunAlreadyExistsError):
            second.start_run("quick", run_id=run_id)
        with second._state_store.transaction() as connection:
            request = RunsTable.read_request(connection, run_id)
        assert request == RunRequest(input={"name": "ada"}, context={"tenant": "t"})
    finally:
        second.close()


def test_keyed_flow_start_restart_and_expired_history(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    fixture = Path(__file__).parents[1] / "fixtures" / "local_machine.py"
    state_db = tmp_path / "state.db"
    journal = tmp_path / "flow.txt"
    address = f"127.0.0.1:{(port := _free_port())}"
    command = [
        sys.executable,
        "-m",
        "ava_cli",
        "operator",
        str(fixture),
        "--port",
        str(port),
        "--webhook-port",
        "0",
        "--no-web",
        "--state-db",
        str(state_db),
    ]

    def start(stub, proposed_id, values, attachments=()):
        return stub.StartRun(
            pb.StartRunRequestV2(
                workflow_selector="ordinary_child",
                run_id=proposed_id,
                input_json=json.dumps(values),
                input_files=attachments,
            ),
            timeout=60,
        )

    def stop(process):
        process.terminate()
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)

    def finished(stub, run_id):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            snapshot = stub.GetRunSnapshot(pb.GetRunSnapshotRequestV2(run_id=run_id))
            if snapshot.summary.status in {"succeeded", "failed", "cancelled"}:
                return snapshot
            time.sleep(0.05)
        raise AssertionError(f"run {run_id} did not finish")

    def listed(stub):
        """Every run of the list, read two at a time, as (run ID, status)."""
        request = pb.ListRunSummariesRequestV2(page_size=2)
        rows = []
        while True:
            page = stub.ListRunSummaries(request)
            assert len(page.runs) <= 2
            rows.extend((run.run_id, run.status) for run in page.runs)
            if not page.HasField("next_page"):
                return rows
            request.continuation.CopyFrom(page.next_page)

    # Separate operator process, real spawned workflow work, real gRPC and CLI.
    with (tmp_path / "operator.log").open("w") as log:
        process = subprocess.Popen(command, stdout=log, stderr=log)
        try:
            with grpc.insecure_channel(address) as channel:
                grpc.channel_ready_future(channel).result(timeout=30)
                stub = pb_grpc.OperatorServiceV2Stub(channel)
                values = {"ticket": "123", "journal": str(journal)}
                with ThreadPoolExecutor(max_workers=2) as callers:
                    responses = list(
                        callers.map(lambda i: start(stub, f"flow-key-{i}", values), range(2))
                    )
                run_id = responses[0].run_id
                assert {value.run_id for value in responses} == {run_id}
                assert all(value.key_json == "[123]" for value in responses)
                snapshot = finished(stub, run_id)
                assert snapshot.summary.status == "succeeded", snapshot
                assert listed(stub) == [(run_id, "succeeded")]
                assert journal.read_text().splitlines() == [f"{run_id}:observe_1"]
                # Replay validates only the typed key, not new input or stale uploads.
                replay = start(
                    stub,
                    "unused",
                    {"ticket": 123, "pause": "invalid"},
                    [pb.FileAttachmentV2(field_name="unknown", object_key="expired")],
                )
                assert replay.run_id == run_id
                with pytest.raises(grpc.RpcError) as invalid:
                    start(stub, "invalid", {"ticket": {"invalid": True}})
                assert invalid.value.code() == grpc.StatusCode.INVALID_ARGUMENT
                # More runs than one page, every second one failed: its journal's
                # folder does not exist.
                history = [(run_id, "succeeded")]
                for ticket in range(1, 5):
                    status = "succeeded" if ticket % 2 else "failed"
                    folder = tmp_path if ticket % 2 else tmp_path / "missing"
                    other_id = start(
                        stub,
                        f"flow-other-{ticket}",
                        {"ticket": ticket, "journal": str(folder / "other.txt")},
                    ).run_id
                    assert finished(stub, other_id).summary.status == status
                    history.insert(0, (other_id, status))
                assert listed(stub) == history
        finally:
            stop(process)

        for expired in (False, True):
            if expired:
                deleted = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "ava_cli",
                        "state",
                        "delete",
                        run_id,
                        "--state-db",
                        str(state_db),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                assert deleted.returncode == 0, deleted.stderr
            process = subprocess.Popen(command, stdout=log, stderr=log)
            try:
                with grpc.insecure_channel(address) as channel:
                    grpc.channel_ready_future(channel).result(timeout=30)
                    stub = pb_grpc.OperatorServiceV2Stub(channel)
                    replay = start(stub, "after-restart", {"ticket": 123})
                    assert replay.run_id == run_id
                    assert replay.read_state == ("expired" if expired else "retained")
                    resolved = stub.ResolveRun(
                        pb.ResolveRunRequestV2(
                            workflow_selector="ordinary_child", key_fields_json='{"ticket":123}'
                        ),
                        timeout=30,
                    )
                    assert resolved == replay
                    shown = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "ava_cli",
                            "run",
                            "show",
                            "--flow",
                            "ordinary_child",
                            "--key",
                            "ticket=123",
                            "--connect",
                            address,
                            "--json",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    assert shown.returncode == 0, shown.stderr
                    summary = json.loads(shown.stdout)["summary"]
                    assert summary["run_id"] == run_id
                    assert summary["read_state"] == replay.read_state
                    # The list still holds every run once, newest first.
                    assert listed(stub) == history
                    assert journal.read_text().splitlines() == [f"{run_id}:observe_1"]
            finally:
                stop(process)


def test_machine_file_and_directory_inputs_belong_to_the_run_after_restart(tmp_path):
    source = Path(__file__).parents[1] / "fixtures" / "local_machine.py"
    fixture = tmp_path / "local_machine.py"
    fixture.write_text(source.read_text())
    state_db = tmp_path / "state.db"
    journal = tmp_path / "artifacts.txt"
    document = tmp_path / "document.txt"
    document.write_text("document")
    directory = tmp_path / "directory"
    directory.mkdir()
    (directory / "data.txt").write_text("captured")
    (directory / "identity.txt").write_text(str(tmp_path))
    op = Operator(
        [str(fixture)], watch=False, schedule=False, webhook_port=0, state_db=state_db
    )
    server = serve_operator(op, port=(port := _free_port()), block=False)
    try:
        created = subprocess.run(
            [
                sys.executable,
                "-m",
                "ava_cli",
                "run",
                "artifact_approval",
                "--connect",
                f"127.0.0.1:{port}",
                "--input",
                json.dumps({"ticket": 11, "journal": str(journal)}),
                "--file",
                f"document={document}",
                "--dir",
                f"directory={directory}",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert created.returncode == 0, created.stderr
        run_id = created.stdout.strip()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and op.get_run(run_id).status != RunStatus.WAITING:
            time.sleep(0.03)
        assert op.get_run(run_id).status == RunStatus.WAITING
        from runtime.operator.state.runs import RunsTable

        with op._state_store.transaction() as connection:
            captured = RunsTable.read_request(connection, run_id).input
        delivery = {name: captured[name] for name in ("document", "directory")}
        file_ref = delivery["document"]["ref"]["directory"]
        tree_ref = delivery["directory"]["reference"]
        assert file_ref.startswith("local-ws:v1:") and tree_ref.startswith("local-ws:v1:")
        from avalanche.references import LocalReferenceBinder

        binder = LocalReferenceBinder()
        original_object = binder.bind_file(ava.File.model_validate(delivery["document"]))
        tree_path = binder.bind_directory(ava.Directory.model_validate(delivery["directory"]))
        object_identity = original_object.stat().st_ino
        tree_identity = tree_path.stat().st_ino
        # Deferred events validate their declared model and references, just as
        # current-edge events do. Rejection writes no receipt.
        with pytest.raises(ValueError):
            op._machine_host.send(
                run_id, "artifacts", {"document": delivery["document"]}, "bad"
            )
        broken = {**delivery["document"], "sha256": "0" * 64}
        with pytest.raises(ValueError, match="sha256"):
            op._machine_host.send(
                run_id, "artifacts", {**delivery, "document": broken}, "bad-digest"
            )
        deferred = op._machine_host.send(run_id, "artifacts", delivery, "artifact-delivery")
        replay = op._machine_host.send(run_id, "artifacts", delivery, "artifact-delivery")
        assert deferred.status == "accepted" and replay.duplicate
        assert replay.receipt_id == deferred.receipt_id
        with op._state_store.transaction() as connection:
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM wait_receipts WHERE run_id=? AND address='artifacts'",
                    (run_id,),
                ).fetchone()[0]
                == 1
            )
        assert original_object.stat().st_ino == object_identity
        with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
            stub = pb_grpc.OperatorServiceV2Stub(channel)
            existing = stub.StartRun(
                pb.StartRunRequestV2(
                    run_id="unused-id",
                    workflow_selector=op._registry.resolve("artifact_approval").workflow_id,
                    input_json='{"ticket":11}',
                    context_json="{}",
                    input_files=[
                        pb.FileAttachmentV2(field_name="document", object_key="expired")
                    ],
                )
            )
            assert existing.run_id == run_id
        from avalanche.results import RunResult

        state_entry_value = op.get_run_result(run_id, entry=1)
        step_value = op.get_run_result(run_id, entry=1, node_id="inspect_artifacts_1")
        expected = {"text": "document:captured", "counts": [1, 2, 3]}
        assert state_entry_value == step_value == expected
        readback = subprocess.run(
            [
                sys.executable,
                "-m",
                "ava_cli",
                "run",
                "result",
                run_id,
                "--wait",
                "--entry",
                "1",
                "--node",
                "inspect_artifacts_1",
                "--json",
                "--connect",
                f"127.0.0.1:{port}",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert readback.returncode == 0, readback.stderr
        assert RunResult.model_validate_json(readback.stdout).decode() == step_value
        import urllib.error
        import urllib.request

        from runtime.operator.web import start_browser_server

        browser = start_browser_server(f"127.0.0.1:{port}", port=0)
        base = f"http://{browser.host}:{browser.port}/api/v1/runs/{run_id}/result"
        try:
            with urllib.request.urlopen(
                base + "?entry=1&node_id=inspect_artifacts_1", timeout=30
            ) as response:
                assert response.status == 200
                assert json.loads(response.read()) == json.loads(readback.stdout)
            try:
                urllib.request.urlopen(base, timeout=30)
            except urllib.error.HTTPError as pending:
                assert pending.code == 409
            else:
                raise AssertionError("pending machine result must be 409")
        finally:
            browser.close()
        equivalent = subprocess.run(
            [
                sys.executable,
                "-m",
                "ava_cli",
                "run",
                "artifact_flow",
                "--connect",
                f"127.0.0.1:{port}",
                "--input",
                json.dumps({"ticket": 12, "journal": str(tmp_path / "flow.txt")}),
                "--file",
                f"document={document}",
                "--dir",
                f"directory={directory}",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert equivalent.returncode == 0, equivalent.stderr
        flow_id = equivalent.stdout.strip()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and op.get_run(flow_id).status != RunStatus.SUCCESS:
            time.sleep(0.03)
        assert op.get_run_result(flow_id) == state_entry_value
        assert op.get_run_result(flow_id, node_id="inspect_artifacts_1") == step_value
        # A local File is a reference to its existing host path, as in flows.
        # Only the portable directory ingress has been materialized once.
        assert original_object == document.resolve()
        (directory / "data.txt").unlink()
        (directory / "identity.txt").unlink()
        directory.rmdir()
        server.stop(grace=0).wait()
        op.close()
        op = Operator(
            [str(fixture)], watch=False, schedule=False, webhook_port=0, state_db=state_db
        )
        assert op.get_run_result(run_id, entry=1) == state_entry_value
        assert op.get_run_result(run_id, entry=1, node_id="inspect_artifacts_1") == step_value
        # An earlier entry's stored snapshot was taken by the previous operator
        # process; its log and event continuations must still page here, over
        # gRPC as the UI reads them and through the shared machine control.
        from google.protobuf.json_format import ParseDict

        from runtime.operator.machine_control import MachineControlRequest, control_machine

        read = MachineControlRequest(op="entry", run_id=run_id, entry=1)
        stored = control_machine(op, read)["snapshot"]
        assert stored["operator_instance_id"] == op.operator_instance_id
        op.list_logs(page_token=stored["log_page_token"])
        for node in stored["nodes"]:
            op.list_agent_events(page_token=node["event_page_token"])
        server = serve_operator(op, port=port, block=False)
        with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
            stub = pb_grpc.OperatorServiceV2Stub(channel)
            entry = json.loads(
                stub.ControlMachine(
                    pb.ControlMachineRequestV2(request_json=read.model_dump_json())
                ).result_json
            )["snapshot"]
            stub.ListRunActivity(
                pb.ListRunActivityRequestV2(
                    run_id=run_id,
                    continuation=ParseDict(entry["log_continuation"], pb.ContinuationRefV2()),
                )
            )
            (node,) = [n for n in entry["nodes"] if n["node_id"] == "e1.inspect_artifacts_1"]
            stub.ListRunActivity(
                pb.ListRunActivityRequestV2(
                    run_id=run_id,
                    node_id=node["node_id"],
                    continuation=ParseDict(
                        node["activity_continuation"], pb.ContinuationRefV2()
                    ),
                )
            )
        server.stop(grace=0).wait()
        op._machine_host.send(run_id, "approved", {}, "late-state-entry")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and op.get_run(run_id).status != RunStatus.SUCCESS:
            time.sleep(0.03)
        assert op.get_run(run_id).status == RunStatus.SUCCESS
        assert op.get_run_result(run_id) == op.get_run_result(run_id, entry=3)
        assert op.get_run_result(run_id, entry=3, node_id="inspect_artifacts_1") == {
            "text": "document:capturedxx",
            "counts": [1, 2, 3],
        }
        with op._state_store.transaction() as connection:
            children = list(
                connection.execute(
                    "SELECT run_id FROM runs WHERE run_id NOT IN (?, ?)", (run_id, flow_id)
                )
            )
        assert len(children) == 1
        child_id = children[0][0]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and op.get_run(child_id).status != RunStatus.SUCCESS:
            time.sleep(0.03)
        assert op.get_run(child_id).status == RunStatus.SUCCESS
        with op._state_store.transaction() as connection:
            child_input = RunsTable.read_request(connection, child_id).input
            assert child_input["document"] == captured["document"]
            assert child_input["directory"] == captured["directory"]
        assert original_object.stat().st_ino == object_identity
        assert (
            binder.bind_file(ava.File.model_validate(child_input["document"]))
            == original_object
        )
        assert tree_path.stat().st_ino == tree_identity
        assert (tree_path / "data.txt").read_text() == "capturedxxxx"
        assert len(list(state_db.parent.rglob("document.txt"))) == 1
        assert journal.read_text().splitlines() == [
            "e1.inspect_artifacts_1:document:captured",
            "e2.inspect_artifacts_1:document:capturedx",
            "e3.inspect_artifacts_1:document:capturedxx",
            "inspect_artifacts_1:document:capturedxxx",
        ]
        op.close()
        expired = subprocess.run(
            [
                sys.executable,
                "-m",
                "ava_cli",
                "state",
                "delete",
                run_id,
                "--state-db",
                str(state_db),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert expired.returncode == 0, expired.stderr
        op = Operator(
            [str(fixture)], watch=False, schedule=False, webhook_port=0, state_db=state_db
        )
        assert op.start_run("artifact_approval", input={"ticket": 11}) == run_id
        from runtime.operator.machine_control import MachineControlRequest, control_machine

        history = control_machine(op, MachineControlRequest(op="history", run_id=run_id))
        assert history["read_state"] == "expired"
        with op._state_store.transaction() as connection:
            assert (
                connection.execute(
                    "SELECT key, read_state FROM runs WHERE run_id=?", (run_id,)
                ).fetchone()["read_state"]
                == "expired"
            )
            names = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        assert not names.intersection({"machine_instances", "machine_timers"})
        assert journal.read_text().splitlines() == [
            "e1.inspect_artifacts_1:document:captured",
            "e2.inspect_artifacts_1:document:capturedx",
            "e3.inspect_artifacts_1:document:capturedxx",
            "inspect_artifacts_1:document:capturedxxx",
        ]
        # Kind belongs to the retained run, even after expiry, restart and a
        # same-name catalog replacement with an ordinary flow.
        op.close()
        fixture.write_text(
            "import avalanche as ava\n"
            "@ava.step\ndef value():\n    return 1\n"
            "@ava.workflow\ndef artifact_approval():\n    return value()\n"
        )
        op = Operator(
            [str(fixture)], watch=False, schedule=False, webhook_port=0, state_db=state_db
        )
        server = serve_operator(op, port=port, block=False)
        with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
            stub = pb_grpc.OperatorServiceV2Stub(channel)
            (definition,) = stub.DiscoverFlows(pb.DiscoverFlowsRequestV2()).flows
            assert not definition.machine_spec_json
            summaries = stub.ListRunSummaries(pb.ListRunSummariesRequestV2()).runs
            assert {row.run_id for row in summaries} == {run_id, flow_id, child_id}
            summary = next(row for row in summaries if row.run_id == run_id)
            assert summary.kind == "machine"
            assert summary.read_state == "expired"
            snapshot = stub.GetRunSnapshot(pb.GetRunSnapshotRequestV2(run_id=run_id))
            assert snapshot.summary.kind == "machine" and snapshot.read_state == "expired"
    finally:
        server.stop(grace=0).wait()
        op.close()


def test_declared_artifact_start_and_send_keep_the_producers_local_references(tmp_path):
    source = Path(__file__).parents[1] / "fixtures" / "local_machine.py"
    fixture = tmp_path / "local_machine.py"
    fixture.write_text(source.read_text())
    from avalanche.references import LocalReferenceBinder, local_directory

    content = tmp_path / "document.txt"
    content.write_text("declared document")
    document = ava.File.from_path(content)
    document_wire = document.model_dump(mode="json")
    original = LocalReferenceBinder().bind_file(document)
    assert original == content
    inode = original.stat().st_ino
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "data.txt").write_text("captured")
    directory_wire = local_directory(tree).manifest()
    op = Operator(
        [str(fixture)],
        watch=False,
        schedule=False,
        webhook_port=0,
        state_db=tmp_path / "state.db",
    )
    try:
        router = op.start_run(
            "artifact_router",
            input={
                "ticket": 72,
                "journal": str(tmp_path / "journal"),
                "document": document_wire,
                "directory": directory_wire,
            },
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            with op._state_store.transaction() as connection:
                runs = list(connection.execute("SELECT run_id, status FROM runs"))
            if len(runs) == 3 and all(row["status"] == "success" for row in runs):
                break
            time.sleep(0.03)
        assert len(runs) == 3 and all(row["status"] == "success" for row in runs), runs
        with op._state_store.transaction() as connection:
            machine = next(
                row["run_id"]
                for row in runs
                if row["run_id"] != router
                and connection.execute(
                    "SELECT machine_json FROM runs WHERE run_id=?", (row["run_id"],)
                ).fetchone()[0]
                is not None
            )
            payload = json.loads(
                connection.execute(
                    "SELECT request_json FROM wait_receipts "
                    "WHERE run_id=? AND address='artifacts'",
                    (machine,),
                ).fetchone()[0]
            )
            assert payload["document"] == document_wire
            for row in runs:
                assert (
                    RunsTable.read_request(connection, row["run_id"]).input["document"]
                    == document_wire
                )
                assert RunsTable.read_request(connection, row["run_id"]).input["directory"] == (
                    directory_wire
                )
            assert payload["directory"] == directory_wire
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM wait_receipts WHERE run_id=? AND address='artifacts'",
                    (machine,),
                ).fetchone()[0]
                == 1
            )
        assert original.stat().st_ino == inode
        assert original.read_text() == "declared document"
        assert (tree / "data.txt").read_text() == "capturedxxxx"
        assert list(tmp_path.rglob("document.txt")) == [content]
    finally:
        op.close()


_UNFINISHED_FLOWS = """
import subprocess, time
from datetime import timedelta
import avalanche as ava

@ava.step
def begin() -> str:
    return "begun"

@ava.step
def spin(begun: str) -> str:
    while True:
        pass

@ava.step
def wait_for_helper(begun: str) -> str:
    # Its own child ignores SIGTERM.
    subprocess.run(["/bin/sh", "-c", "trap '' TERM; while :; do sleep 1; done"])
    return begun

@ava.workflow
def busy():
    return spin(begin())

@ava.workflow
def helped():
    return wait_for_helper(begin())

@ava.workflow
def due_soon():
    # Due only after the operator is gone: nobody is left to resolve it.
    waiting = ava.sleep(timedelta(seconds=4))
    done = begin()
    waiting >> done
    return done

@ava.workflow
def due_tomorrow():
    waiting = ava.sleep(timedelta(days=1))
    done = begin()
    waiting >> done
    return done
"""


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_run_processes_end_soon_after_the_operator_is_killed(tmp_path):
    """No new operator starts here, so only the run processes can end themselves."""
    from runtime.operator.run_processes import process_group_has_live_members

    fixture = tmp_path / "unfinished.py"
    fixture.write_text(_UNFINISHED_FLOWS)
    script = """
import json, sys, time
from runtime.operator.operator import Operator
op = Operator([sys.argv[1]], watch=False, schedule=False, state_db=sys.argv[2], webhook_port=0)
runs = {name: op.start_run(name) for name in sys.argv[3:]}
def begun(run):
    return any(node.status.value == "running" for node in op.get_run(run).nodes.values())
deadline = time.monotonic() + 60
while not all(begun(run) for run in runs.values()):
    assert time.monotonic() < deadline
    time.sleep(.02)
print(json.dumps({n: op._active_runs[r].process.pid for n, r in runs.items()}), flush=True)
sys.stdin.read()
"""
    names = ["busy", "helped", "due_soon", "due_tomorrow"]
    operator = subprocess.Popen(
        [sys.executable, "-c", script, str(fixture), str(tmp_path / "state.db"), *names],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    groups = {}
    try:
        groups = json.loads(operator.stdout.readline())
        operator.kill()
        operator.wait(timeout=10)
        left = dict(groups)
        deadline = time.monotonic() + 15
        while left and time.monotonic() < deadline:
            left = {n: g for n, g in left.items() if process_group_has_live_members(g)}
            time.sleep(0.1)
        assert left == {}
    finally:
        operator.kill()
        operator.wait(timeout=10)
        operator.stdin.close()
        operator.stdout.close()
        for group in groups.values():
            if process_group_has_live_members(group):
                os.killpg(group, signal.SIGKILL)


_DAEMON_FLOWS = """
import multiprocessing, os, subprocess, time
import avalanche as ava

def linger(path):
    os.setsid()
    with open(path, "a") as out:
        out.write(f"{os.getpid()}\\n")
    time.sleep(120)

@ava.step
def leave_daemons() -> str:
    path = os.environ["DAEMONS"]
    # Both outlive the step, the run and the operator, in groups of their own.
    subprocess.Popen(["/bin/sh", "-c", 'echo $$ >> "$0"; exec sleep 120', path],
                     start_new_session=True, close_fds=False)
    multiprocessing.get_context("fork").Process(target=linger, args=(path,)).start()
    while len(open(path).read().split()) < 2:
        time.sleep(.02)
    return "left"

@ava.step
def spin(left: str) -> str:
    while True:
        time.sleep(.01)

@ava.workflow
def daemons():
    return spin(leave_daemons())
"""


def _stored_rows(state_db, folder):
    """Every row, read from a copy: opening the database itself would touch it."""
    folder.mkdir()
    for path in state_db.parent.glob("state.db*"):
        if path.is_file():
            shutil.copy(path, folder)
    with contextlib.closing(sqlite3.connect(folder / state_db.name)) as connection:
        return list(connection.iterdump())


@pytest.mark.skipif(os.name == "nt", reason="POSIX locks")
def test_a_new_operator_waits_for_run_processes_but_not_for_what_a_step_started(
    tmp_path, monkeypatch
):
    from runtime.operator import run_lock
    from runtime.operator.run_lock import RunsStillWorkingError

    fixture, state_db = tmp_path / "daemons.py", tmp_path / "state.db"
    fixture.write_text(_DAEMON_FLOWS)
    listed = tmp_path / "daemons.txt"
    listed.touch()
    script = """
import json, sys, time
from runtime.operator.operator import Operator
op = Operator([sys.argv[1]], watch=False, schedule=False, state_db=sys.argv[2], webhook_port=0)
run = op.start_run("daemons")
deadline = time.monotonic() + 60
while sum(node.status.value == "success" for node in op.get_run(run).nodes.values()) < 1:
    assert time.monotonic() < deadline
    time.sleep(.02)
print(json.dumps({"run": run, "group": op._active_runs[run].process.pid}), flush=True)
sys.stdin.read()
"""
    operator = subprocess.Popen(
        [sys.executable, "-c", script, str(fixture), str(state_db)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "DAEMONS": str(listed)},
    )
    group = None
    try:
        report = json.loads(operator.stdout.readline())
        group = report["group"]
        os.kill(group, signal.SIGSTOP)  # Its own watch cannot end it now.
        operator.kill()
        operator.wait(timeout=10)

        # As from another container: the holder is not one this operator can see.
        lock_file = state_db.with_name("state.db-runs.lock")
        lines = lock_file.read_text()
        monkeypatch.setattr(run_lock, "current_boot", lambda: "another container")
        monkeypatch.setattr(run_lock, "WAIT_SECONDS", 1.0)
        before = _stored_rows(state_db, tmp_path / "before")
        with pytest.raises(RunsStillWorkingError, match="probably in another container"):
            Operator([str(fixture)], watch=False, state_db=state_db, webhook_port=0)
        assert _stored_rows(state_db, tmp_path / "after") == before
        assert lock_file.read_text() == lines
        assert _process_alive(group)

        # Seen here: stopped, as before. The programs it left do not hold the lock.
        monkeypatch.undo()
        op = Operator([str(fixture)], watch=False, state_db=state_db, webhook_port=0)
        try:
            assert not _process_alive(group)
            assert op.get_run(report["run"]).status == RunStatus.FAILED
            daemons = [int(pid) for pid in listed.read_text().split()]
            assert len(daemons) == 2 and all(map(_process_alive, daemons))
        finally:
            op.close()
    finally:
        operator.kill()
        operator.wait(timeout=10)
        operator.stdin.close()
        operator.stdout.close()
        for pid in [group, *map(int, listed.read_text().split())]:
            if pid is not None and _process_alive(pid):
                os.kill(pid, signal.SIGKILL)


_KILLED_MACHINE_OPERATOR = """
import json, sys, time
from pathlib import Path
from runtime.operator.operator import Operator
from runtime.operator.state.machines import MachinesTable
op = Operator([sys.argv[1]], watch=False, schedule=False, webhook_port=0, state_db=sys.argv[2])
mode, journal = sys.argv[4], sys.argv[3]
decision = mode == "decision"
run_id = op.start_run("order_approval" if decision else "approval", input={
    "ticket": 9, "journal": journal, "pause": mode == "active"})
receipt = None if decision else op._machine_host.send(run_id, "approved", {}, "before-crash")
deadline = time.monotonic() + 30
while time.monotonic() < deadline:
    with op._state_store.transaction() as c:
        record = MachinesTable.load(c, run_id)
    active = mode == "active" and Path(journal).exists()
    waiting = mode == "waiting" and record.entry == 2 and record.phase == "waiting"
    asked = decision and record.state == "approve_plan" and record.phase == "waiting"
    if active or waiting or asked:
        break
    time.sleep(0.03)
else:
    raise AssertionError("machine did not reach crash point")
handle = op._active_runs.get(run_id)
with op._state_store.transaction() as c:
    timers = MachinesTable.timers(c, run_id, record.entry)
print(json.dumps({"run_id": run_id, "coordinator": handle.process.pid if handle else None,
                  "due": timers[0].due if timers else None,
                  "receipt": receipt and receipt.model_dump(mode="json")}), flush=True)
sys.stdin.read()
"""


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_machine_timer_and_interrupted_state_entry_survive_sigkill(tmp_path):
    from runtime.operator.state.machines import MachinesTable

    fixture = tmp_path / "machine.py"
    fixture.write_text(
        (Path(__file__).parents[1] / "fixtures" / "local_machine.py")
        .read_text()
        .replace("seconds=2", "seconds=10")
    )
    for mode in ("waiting", "active"):
        root = tmp_path / mode
        root.mkdir()
        state_db, journal = root / "state.db", root / "entries.txt"
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                _KILLED_MACHINE_OPERATOR,
                str(fixture),
                str(state_db),
                str(journal),
                mode,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        report = None
        op = None
        try:
            report = json.loads(child.stdout.readline())
            child.send_signal(signal.SIGKILL)
            child.wait(timeout=10)
            before = journal.read_text()
            if mode == "waiting":
                # Restart past the actual persisted entry deadline, not a guessed sleep.
                time.sleep(max(0, report["due"] - time.time()) + 0.1)
            op = Operator(
                [str(fixture)], watch=False, schedule=False, webhook_port=0, state_db=state_db
            )
            run_id = report["run_id"]
            replay = op._machine_host.send(run_id, "approved", {}, "before-crash")
            assert replay.duplicate and replay.receipt_id == report["receipt"]["receipt_id"]
            if mode == "active":
                assert not _process_alive(report["coordinator"])
                assert journal.read_text() == before  # No automatic side-effect replay.
                with op._state_store.transaction() as c:
                    instance = MachinesTable.load(c, run_id)
                    entry = MachinesTable.entry(c, run_id, 1)
                assert (
                    instance.run_status == RunStatus.WAITING
                    and instance.reason == "outcome_unknown"
                )
                assert entry.disposition == "indeterminate" and entry.snapshot is not None
                Path(str(journal) + ".release").touch()
                op._machine_host.retry(run_id)
            deadline = time.monotonic() + 30
            while (
                time.monotonic() < deadline and op.get_run(run_id).status != RunStatus.SUCCESS
            ):
                time.sleep(0.03)
            assert op.get_run(run_id).status == RunStatus.SUCCESS
            with op._state_store.transaction() as c:
                assert (
                    sum(
                        timer.fired_at is not None
                        for timer in MachinesTable.all_timers(c, run_id)
                    )
                    == 1
                )
                instance = MachinesTable.load(c, run_id)
            assert instance.entry == (3 if mode == "waiting" else 4)
            final_journal = journal.read_text()
            op.close()
            op = Operator(
                [str(fixture)], watch=False, schedule=False, webhook_port=0, state_db=state_db
            )
            assert op.get_run(run_id).status == RunStatus.SUCCESS
            assert journal.read_text() == final_journal
            assert op._machine_host.send(run_id, "approved", {}, "before-crash").duplicate
        finally:
            if op is not None:
                op.close()
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
            child.stdout.close()
            child.stdin.close()
            if report and report["coordinator"] and _process_alive(report["coordinator"]):
                os.killpg(report["coordinator"], signal.SIGKILL)

    # A decision state waits with no process of its own: its card, its answers and
    # its timeout are the operator's records, so they outlive the operator.
    from avalanche.local_waits import WaitRefusalError
    from runtime.operator.wait_control import WaitControlRequest

    root = tmp_path / "decision"
    root.mkdir()
    state_db, journal = root / "state.db", root / "orders.txt"
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _KILLED_MACHINE_OPERATOR,
            str(fixture),
            str(state_db),
            str(journal),
            "decision",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    op = None
    try:
        run_id = json.loads(child.stdout.readline())["run_id"]
        child.send_signal(signal.SIGKILL)
        child.wait(timeout=10)

        def restart() -> Operator:
            return Operator(
                [str(fixture)], watch=False, schedule=False, webhook_port=0, state_db=state_db
            )

        def cards(run: str = run_id) -> dict[str, dict]:
            waits = op.wait_control(run, WaitControlRequest(kind="list")).waits
            return {card["node_id"]: card for card in waits}

        def decide(address: str, answer: dict, key: str, run: str = run_id):
            return op.wait_control(
                run,
                WaitControlRequest(
                    kind="decision",
                    address=address,
                    payload=answer,
                    idempotency_key=key,
                ),
            ).receipt

        def asked(entry: int, run: str = run_id) -> None:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                with op._state_store.transaction() as c:
                    instance = MachinesTable.load(c, run)
                if (instance.state, instance.entry, instance.phase) == (
                    "approve_plan",
                    entry,
                    "waiting",
                ):
                    return
                time.sleep(0.03)
            raise AssertionError(f"not asked at entry {entry}: {instance}")

        def refused(address: str, answer: dict, key: str) -> str:
            with pytest.raises(WaitRefusalError) as refusal:
                decide(address, answer, key)
            return refusal.value.code

        def planned() -> list:
            return [json.loads(line) for line in journal.read_text().splitlines()]

        op = restart()
        asked(2)
        assert op.get_run(run_id).waiting_on == (0, 1, 1, 0, 0)
        (card,) = cards().values()
        assert (card["node_id"], card["kind"], card["state"]) == (
            "e2.approve_plan",
            "decision",
            "waiting",
        )
        # With no show=, the card shows the data the state carries.
        assert (card["prompt"], card["show"]) == ("Approve this plan?", {"round": 1})
        assert 0 < card["remaining_seconds"] <= 3 * 86400
        # An answer is given only by deciding: an event named like one is not taken.
        assert op._machine_host.send(run_id, "approve", {}, "not-an-answer").status == "ignored"
        with pytest.raises(ValueError, match="Invalid answer: verdict"):
            decide("approve_plan", {"verdict": "maybe"}, "invalid")
        assert cards()["e2.approve_plan"]["state"] == "waiting"
        smaller = {"verdict": "request changes", "feedback": "smaller"}
        sent_back = decide("approve_plan", smaller, "round-1")
        assert (sent_back.address, sent_back.principal, sent_back.reason) == (
            "decision:e2.approve_plan",
            op._principal_name,
            None,
        )
        # Back through plan, which got the order and the answer, to a new card.
        asked(4)
        assert planned() == [[None, None], [{"round": 1}, smaller]]
        answered = cards()
        assert answered["e2.approve_plan"]["state"] == "resolved"
        assert answered["e2.approve_plan"]["audit"]["receipt_id"] == sent_back.receipt_id
        assert answered["e2.approve_plan"]["machine_decision"]["answer"] == smaller
        assert answered["e4.approve_plan"]["state"] == "waiting"
        assert answered["e4.approve_plan"]["show"] == {"round": 2}
        # The same answer sent again is the same receipt and moves nothing; the key
        # cannot carry another answer, and the entry it left takes none.
        assert decide("approve_plan", smaller, "round-1") == sent_back
        approve = {"verdict": "approve", "feedback": "ship it"}
        assert refused("approve_plan", {**approve, "feedback": "x"}, "round-1") == (
            "idempotency_conflict"
        )
        assert refused("e2.approve_plan", approve, "late") == "already_resolved_or_withdrawn"
        op.close()
        op = restart()
        asked(4)
        assert cards()["e4.approve_plan"]["state"] == "waiting"
        assert decide("approve_plan", smaller, "round-1") == sent_back
        # The timeout answers as the system, routed like a person's answer.
        op._machine_host.fire_next(run_id)
        asked(6)
        late = {"verdict": "request changes", "feedback": "No answer in 3 days."}
        assert planned()[2] == [{"round": 2}, late]
        timed_out = cards()["e4.approve_plan"]
        assert (timed_out["state"], timed_out["machine_decision"]["timed_out"]) == (
            "resolved",
            True,
        )
        assert (timed_out["audit"]["principal"], timed_out["audit"].get("reason")) == (
            "system",
            None,
        )
        # The next state gets the order and the answer that let it through.
        decide("e6.approve_plan", approve, "round-3")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and op.get_run(run_id).status != RunStatus.SUCCESS:
            time.sleep(0.03)
        assert op.get_run(run_id).status == RunStatus.SUCCESS
        assert op.get_run_result(run_id) == "3:approve:ship it"
        assert refused("approve_plan", approve, "closed") == "run_closed"
        with op._state_store.transaction() as c:
            facts = [
                json.loads(row[0])
                for row in c.execute(
                    "SELECT record_json FROM machine_facts WHERE run_id=? ORDER BY tseq",
                    (run_id,),
                )
            ]
        assert [(fact["status"], fact["event"], fact.get("principal")) for fact in facts] == [
            ("decision_requested", None, None),
            ("ignored", "approve", None),
            ("decided", "request changes", op._principal_name),
            ("decision_requested", None, None),
            ("decision_timed_out", "request changes", "system"),
            ("decision_requested", None, None),
            ("decided", "approve", op._principal_name),
        ]
        # Cancelling a run withdraws the card it waits at. A retry from an entry an
        # answer led to hands that entry the answer again.
        other = op.start_run("order_approval", input={"ticket": 10, "journal": str(journal)})
        asked(2, other)
        decide("approve_plan", smaller, "other-1", run=other)
        asked(4, other)
        op._machine_host.cancel(other)
        assert op.get_run(other).status == RunStatus.CANCELLED
        assert cards(other)["e4.approve_plan"]["state"] == "withdrawn"
        retried = op._machine_host.retry_from(other, 3)
        asked(2, retried)
        assert planned()[-1] == [{"round": 1}, smaller]
        assert cards(retried)["e2.approve_plan"]["show"] == {"round": 2}
        # An outside event the decision state has a transition for still leaves it,
        # and its card is withdrawn.
        assert op._machine_host.send(retried, "withdrawn", {}, "gone").status == "accepted"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and op.get_run(retried).status != RunStatus.SUCCESS:
            time.sleep(0.03)
        assert op.get_run(retried).status == RunStatus.SUCCESS
        with op._state_store.transaction() as c:
            assert MachinesTable.load(c, retried).state == "dropped"
        assert cards(retried)["e2.approve_plan"]["state"] == "withdrawn"
    finally:
        if op is not None:
            op.close()
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)
        child.stdout.close()
        child.stdin.close()


@pytest.mark.parametrize("loss", ["deleted", "renamed", "syntax", "symbol", "build"])
@pytest.mark.parametrize("boundary", ["restart", "timer"])
def test_missing_machine_definition_parks_without_stopping_operator(tmp_path, loss, boundary):
    from runtime.operator.state.machines import MachinesTable

    root = tmp_path / "source"
    root.mkdir()
    fixture = root / "machine.py"
    source = (Path(__file__).parents[1] / "fixtures" / "local_machine.py").read_text()
    source = source.replace(
        "import avalanche as ava",
        "import avalanche as ava\n\nclass Approval(ava.BaseInput):\n    by: str",
    ).replace('pending.on("approved")', 'pending.on("approved", payload=Approval)')
    fixture.write_text(source.replace("seconds=2", "seconds=4"))
    db = tmp_path / "state.db"
    op = _operator(root, db)
    try:
        run_id = op.start_run(
            "approval", input={"ticket": 17, "journal": str(tmp_path / "entries")}
        )
        _wait_until(lambda: op.get_run(run_id).status is RunStatus.WAITING)
        if boundary == "timer":
            op._machine_host.send(run_id, "approved", {"by": "Ada"}, "advance")
            _wait_until(
                lambda: (
                    _machine_record(op, run_id).entry == 2
                    and _machine_record(op, run_id).phase == "waiting"
                )
            )
            with op._state_store.transaction() as c:
                due = MachinesTable.timers(c, run_id, 2)[0].due
        else:
            op.close()
            op = None
        if loss == "deleted":
            fixture.unlink()
        elif loss == "renamed":
            fixture.rename(root / "renamed.py")
        elif loss == "symbol":
            fixture.write_text(source.replace("def approval():", "def renamed_approval():"))
        elif loss == "build":
            fixture.write_text(
                source.replace(
                    "pending = ava.state(observe, initial=True)",
                    "raise ValueError('temporary build failure')",
                )
            )
        else:
            fixture.write_text("def invalid syntax:\n")
        if boundary == "restart":
            op = _operator(root, db)
        else:
            op._registry.scan([str(root)])
            time.sleep(max(0, due - time.time()) + 0.3)
        _wait_until(
            lambda: _machine_record(op, run_id).reason == "definition_unavailable", seconds=5
        )
        record = _machine_record(op, run_id)
        assert record.phase == "waiting" and record.run_status is RunStatus.WAITING
        assert op.fatal_error is None
        assert op.list_run_summaries().runs[0].run_id == run_id
        with op._state_store.transaction() as c:
            errors = c.execute(
                "SELECT record_json FROM machine_facts WHERE run_id=?", (run_id,)
            ).fetchall()
            assert any(
                (fact := json.loads(row[0]))["status"] == "definition_unavailable"
                and fact["reason"]
                for row in errors
            )
            if boundary == "timer":
                assert MachinesTable.timers(c, run_id, 2)[0].due == due
        if boundary == "restart":
            invalid = op._machine_host.send(run_id, "approved", {"by": 42}, "bad-payload")
            unknown = op._machine_host.send(run_id, "unknown", {}, "unknown-event")
            receipt = op._machine_host.send(
                run_id, "approved", {"by": "Ada"}, "while-unavailable"
            )
            assert invalid.status == unknown.status == receipt.status == "accepted"
            assert op._machine_host.send(
                run_id, "approved", {"by": "Ada"}, "while-unavailable"
            ).duplicate
            with op._state_store.transaction() as c:
                assert [row.receipt_id for row in MachinesTable.inbox(c, run_id)] == [
                    invalid.receipt_id,
                    unknown.receipt_id,
                    receipt.receipt_id,
                ]
            op.close()
            op = None
        if loss == "renamed":
            (root / "renamed.py").unlink()
        fixture.write_text(source.replace("seconds=2", "seconds=4"))
        if boundary == "restart":
            op = _operator(root, db)
            _wait_until(lambda: _machine_record(op, run_id).entry == 2)
        # Timer recovery deliberately does not rescan or restart the operator.
        _wait_until(lambda: _machine_record(op, run_id).reason is None)
        assert (
            op.start_run("approval", input={"ticket": 17, "journal": str(tmp_path / "entries")})
            == run_id
        )
        assert _wait_terminal(op, run_id).status is RunStatus.SUCCESS
        record = _machine_record(op, run_id)
        assert record.reason is None and record.entry == 3 and record.key == [17]
        with op._state_store.transaction() as c:
            fired = [
                timer
                for timer in MachinesTable.all_timers(c, run_id)
                if timer.fired_at is not None
            ]
            assert len(fired) == 1
            if boundary == "timer":
                assert fired[0].due == due
            else:
                facts = [
                    json.loads(row[0])
                    for row in c.execute(
                        "SELECT record_json FROM machine_facts WHERE run_id=?", (run_id,)
                    )
                ]
                assert any(
                    fact["status"] == "rejected"
                    and fact["reason"]
                    and fact["receipt_id"] == invalid.receipt_id
                    for fact in facts
                )
                assert any(
                    fact["status"] == "ignored" and fact["receipt_id"] == unknown.receipt_id
                    for fact in facts
                )
                assert (
                    sum(
                        fact["status"] == "consumed"
                        and fact["receipt_id"] == receipt.receipt_id
                        for fact in facts
                    )
                    == 1
                )
                assert not MachinesTable.inbox(c, run_id)
        assert op.fatal_error is None
    finally:
        if op is not None:
            op.close()


def test_stale_definition_retry_stalls_new_healthy_run(tmp_path):
    """Reviewer M1: repairing a cancelled run must not strand the next keyed run."""
    root = tmp_path / "source"
    root.mkdir()
    fixture = root / "machine.py"
    source = (Path(__file__).parents[1] / "fixtures" / "local_machine.py").read_text()
    fixture.write_text(source)
    op = Operator(
        [str(root)], watch=True, schedule=False, webhook_port=0, state_db=tmp_path / "state.db"
    )
    try:
        values = {"ticket": 1, "journal": str(tmp_path / "j")}
        first = op.start_run("approval", input=values)
        _wait_until(lambda: _machine_record(op, first).phase == "waiting")
        fixture.write_text("def invalid syntax:\n")
        _wait_until(lambda: _machine_record(op, first).reason == "definition_unavailable")
        op._machine_host.cancel(first)
        fixture.write_text(source)
        _wait_until(
            lambda: (
                not any(
                    d.kind in {"import_error", "build_error"}
                    for d in op._registry.view.diagnostics
                )
            )
        )
        time.sleep(2)
        print("retries after restore:", dict(op._machine_host._definition_retries))
        second = op.start_run("approval", input={**values, "ticket": 2})
        _wait_until(lambda: _machine_record(op, second).phase == "waiting")
        time.sleep(5)
        record = _machine_record(op, second)
        print("new healthy run:", record.phase, record.state, record.reason)
        assert record.reason is None
        assert op.fatal_error is None
    finally:
        op.close()


def test_send_storm_owner_latency(tmp_path):
    """Reviewer M2: eight concurrent sends must not sleep on the shared owner."""
    from concurrent.futures import ThreadPoolExecutor

    from runtime.operator.discovery import WorkflowDiscoveryError

    root = tmp_path / "source"
    root.mkdir()
    fixture = root / "machine.py"
    fixture.write_text(
        (Path(__file__).parents[1] / "fixtures" / "local_machine.py").read_text()
    )
    op = _operator(root, tmp_path / "state.db")
    try:
        values = {"ticket": 1, "journal": str(tmp_path / "j")}
        broken = op.start_run("approval", input=values)
        other = op.start_run("approval", input={**values, "ticket": 2})
        _wait_until(lambda: _machine_record(op, broken).phase == "waiting")
        _wait_until(lambda: _machine_record(op, other).phase == "waiting")
        fixture.write_text("def invalid syntax:\n")
        with pytest.raises(WorkflowDiscoveryError):
            op._refresh_workflows()
        op._machine_host.send(broken, "approved", {}, "prime")
        assert _machine_record(op, broken).reason == "definition_unavailable"
        calls = _count_machine_reloads(op)
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=8) as pool:
            sends = [
                pool.submit(op._machine_host.send, broken, "approved", {}, f"storm-{i}")
                for i in range(8)
            ]
            time.sleep(0.3)
            before_cancel = time.monotonic()
            op._machine_host.cancel(other)
            latency = time.monotonic() - before_cancel
            receipts = [send.result(timeout=30) for send in sends]
        elapsed = time.monotonic() - started
        print(
            "send storm:",
            {
                "sends": len(receipts),
                "total_s": elapsed,
                "refreshes": len(calls),
                "refresh_busy_s": sum(cost for _, cost in calls),
                "unrelated_cancel_latency_s": latency,
            },
        )
        assert all(receipt.status == "accepted" for receipt in receipts)
        assert op.fatal_error is None
        assert latency < 1.5
        assert len(calls) <= int(elapsed) + 1
        assert all(b[0] - a[0] >= 1.0 for a, b in zip(calls, calls[1:]))
    finally:
        op.close()


@pytest.mark.parametrize(
    "failure",
    # timeout misses its deadline under parallel load; the gate runs it alone.
    [pytest.param("timeout", marks=pytest.mark.serial), "unknown", "exit", "signal"],
)
def test_timer_inbox_validation_failure_is_bounded(tmp_path, monkeypatch, failure):
    """Real timer delivery, SQLite inbox and validation children, including crashes."""
    from runtime.operator import machine_validation
    from runtime.operator.discovery import WorkflowDiscoveryError
    from runtime.operator.state.machines import MachinesTable

    root = tmp_path / "source"
    root.mkdir()
    fixture = root / "machine.py"
    source = (Path(__file__).parents[1] / "fixtures" / "local_machine.py").read_text()
    source = source.replace(
        "import avalanche as ava",
        """import avalanche as ava
import os
import signal
from pydantic import model_validator

class Approval(ava.BaseInput):
    gate: str
    attempts: str
    failure: str

    @model_validator(mode="after")
    def check_process(self):
        with Path(self.attempts).open("a") as output:
            output.write(f"{time.time()}\\n")
        if Path(self.gate).exists():
            if self.failure == "exit":
                os._exit(23)
            if self.failure == "signal":
                os.kill(os.getpid(), signal.SIGKILL)
            if self.failure == "timeout":
                time.sleep(65)
        return self
""",
    ).replace('pending.on("approved")', 'pending.on("approved", payload=Approval)')
    source = source.replace(
        "    reviewed.after(",
        "    pending.after(timedelta(seconds=4)) >> pending\n    reviewed.after(",
    )
    fixture.write_text(source)
    gate = tmp_path / "fail-validation"
    gate.touch()
    attempts = tmp_path / "attempts"
    db = tmp_path / "state.db"
    op = _operator(root, db)
    try:
        run_id = op.start_run("approval", input={"ticket": 1, "journal": str(tmp_path / "j")})
        _wait_until(lambda: _machine_record(op, run_id).phase == "waiting")
        fixture.write_text("def invalid syntax:\n")
        with pytest.raises(WorkflowDiscoveryError):
            op._refresh_workflows()
        receipt = op._machine_host.send(
            run_id,
            "approved",
            {
                "gate": str(gate),
                "attempts": str(attempts),
                "failure": failure,
            },
            "queued-before-repair",
        )
        assert receipt.status == "accepted"
        fixture.write_text(source)
        op._registry.scan([str(root)])  # No wake: the persisted timer must deliver recovery.
        if failure == "timeout":
            run = machine_validation.subprocess.run

            def bounded_child(args, **kwargs):
                if args[1:] == ["-m", "runtime.operator.machine_validation"]:
                    kwargs["timeout"] = 1  # Real child timeout, not a synthetic exception.
                return run(args, **kwargs)

            monkeypatch.setattr(machine_validation.subprocess, "run", bounded_child)
        if failure == "unknown":
            validate = op._machine_host._validate_event

            def remove_during_lookup(record, name, payload):
                # Force the real registry race after _current_spec succeeded.
                monkeypatch.setattr(op._machine_host, "_validate_event", validate)
                fixture.rename(root / "removed.txt")
                op._registry.scan([str(root)])
                attempts.write_text(f"{time.time()}\n")
                try:
                    return validate(record, name, payload)
                finally:
                    (root / "removed.txt").rename(fixture)
                    op._registry.scan([str(root)])

            monkeypatch.setattr(op._machine_host, "_validate_event", remove_during_lookup)
        _wait_until(lambda: attempts.exists() or op.fatal_error is not None)

        def recovery_observed():
            with op._state_store.transaction() as c:
                facts = _machine_facts(c, run_id)
            return op.fatal_error is not None or any(
                fact.status == "definition_unavailable"
                and (
                    "validation" in (fact.reason or "").lower()
                    or "UnknownWorkflow" in (fact.reason or "")
                    or "TimeoutExpired" in (fact.reason or "")
                )
                for fact in facts
            )

        _wait_until(recovery_observed)
        assert op.fatal_error is None
        with op._state_store.transaction() as c:
            assert [row.receipt_id for row in MachinesTable.inbox(c, run_id)] == [
                receipt.receipt_id
            ]
        if failure in {"exit", "signal"}:
            _wait_until(lambda: len(attempts.read_text().splitlines()) >= 3)
            time.sleep(4)
            times = [float(line) for line in attempts.read_text().splitlines()]
            print("validation crash attempts:", failure, times)
            assert len(times) == 3
            assert times[1] - times[0] >= 1 and times[2] - times[1] >= 2
            with op._state_store.transaction() as c:
                facts = _machine_facts(c, run_id)
            assert any("validation_retry_limit" in (fact.reason or "") for fact in facts)
            op.close()
            op = _operator(root, db)
            time.sleep(2)
            assert len(attempts.read_text().splitlines()) == 3  # Cap survives restart.
        else:
            print("transient validation recovery:", failure, attempts.read_text())
        gate.unlink()
        if failure in {"exit", "signal"}:
            op._machine_host.retry(run_id)  # Explicit repair resets the crash budget.
        assert _wait_terminal(op, run_id).status is RunStatus.SUCCESS
        with op._state_store.transaction() as c:
            facts = _machine_facts(c, run_id)
            assert (
                sum(
                    f.status == "consumed" and f.receipt_id == receipt.receipt_id for f in facts
                )
                == 1
            )
            assert not MachinesTable.inbox(c, run_id)
            fired = [t for t in MachinesTable.all_timers(c, run_id) if t.fired_at]
            assert len(fired) == 2  # Overdue pending self-transition, then reviewed -> done.
        assert op.fatal_error is None
    finally:
        op.close()


@pytest.mark.parametrize("failure", ["exit", "timeout"])
def test_send_accepts_and_queues_when_validator_fails(tmp_path, monkeypatch, failure):
    """A crashing or hanging validator during send is not a server error (#541).

    Real operator, real validation child: send returns the accepted receipt,
    the event stays durably queued, the run shows the validation failure, and
    the same event is delivered once after the validator is repaired.
    """
    from runtime.operator import machine_validation
    from runtime.operator.state.machines import MachinesTable

    root = tmp_path / "source"
    root.mkdir()
    fixture = root / "machine.py"
    source = (Path(__file__).parents[1] / "fixtures" / "local_machine.py").read_text()
    source = source.replace(
        "import avalanche as ava",
        """import avalanche as ava
import os
from pydantic import model_validator

class Approval(ava.BaseInput):
    gate: str
    failure: str

    @model_validator(mode="after")
    def check_process(self):
        if Path(self.gate).exists():
            if self.failure == "exit":
                os._exit(23)
            time.sleep(65)
        return self
""",
    ).replace('pending.on("approved")', 'pending.on("approved", payload=Approval)')
    fixture.write_text(source)
    gate = tmp_path / "fail-validation"
    gate.touch()
    op = _operator(root, tmp_path / "state.db")
    try:
        run_id = op.start_run("approval", input={"ticket": 1, "journal": str(tmp_path / "j")})
        _wait_until(lambda: _machine_record(op, run_id).phase == "waiting")
        if failure == "timeout":
            run = machine_validation.subprocess.run

            def bounded_child(args, **kwargs):
                if args[1:] == ["-m", "runtime.operator.machine_validation"]:
                    kwargs["timeout"] = 3  # Real child timeout, not a synthetic exception.
                return run(args, **kwargs)

            monkeypatch.setattr(machine_validation.subprocess, "run", bounded_child)
        payload = {"gate": str(gate), "failure": failure}
        receipt = op._machine_host.send(run_id, "approved", payload, "validator-down")
        assert receipt.status == "accepted" and not receipt.duplicate
        with op._state_store.transaction() as c:
            assert [row.receipt_id for row in MachinesTable.inbox(c, run_id)] == [
                receipt.receipt_id
            ]
            facts = _machine_facts(c, run_id)
        expected = "MachineValidationProcessError" if failure == "exit" else "TimeoutExpired"
        assert any(
            f.status == "validation_failed" and expected in (f.reason or "") for f in facts
        ), [(f.status, f.reason) for f in facts]
        assert any(f.status == "definition_unavailable" for f in facts)
        replay = op._machine_host.send(run_id, "approved", payload, "validator-down")
        assert replay.duplicate and replay.receipt_id == receipt.receipt_id
        gate.unlink()  # Repair the validator; backoff recovery delivers the event.
        assert _wait_terminal(op, run_id).status is RunStatus.SUCCESS
        with op._state_store.transaction() as c:
            facts = _machine_facts(c, run_id)
            assert (
                sum(
                    f.status == "consumed" and f.receipt_id == receipt.receipt_id for f in facts
                )
                == 1
            )
            assert not MachinesTable.inbox(c, run_id)
        assert op.fatal_error is None
    finally:
        op.close()


def _count_machine_reloads(op):
    calls = []
    refresh = op._refresh_workflows

    def measured(*args, **kwargs):
        started = time.monotonic()
        try:
            return refresh(*args, **kwargs)
        finally:
            calls.append((started, time.monotonic() - started))

    op._refresh_workflows = measured
    return calls


@pytest.mark.parametrize("run_count", [1, 5])
def test_unavailable_machine_reload_cost_is_bounded(tmp_path, run_count):
    """Reviewer probe: real discovery cost must not scale with waiting run count."""
    from runtime.operator.state.machines import MachinesTable

    root = tmp_path / "source"
    root.mkdir()
    fixture = root / "machine.py"
    source = (Path(__file__).parents[1] / "fixtures" / "local_machine.py").read_text()
    fixture.write_text(source.replace("seconds=2", "seconds=15"))
    op = _operator(root, tmp_path / "state.db")
    try:
        runs = [
            op.start_run("approval", input={"ticket": n, "journal": str(tmp_path / "j")})
            for n in range(run_count)
        ]
        for run_id in runs:
            _wait_until(lambda: _machine_record(op, run_id).phase == "waiting")
            op._machine_host.send(run_id, "approved", {}, "advance")
        _wait_until(
            lambda: all(
                _machine_record(op, r).entry == 2 and _machine_record(op, r).phase == "waiting"
                for r in runs
            )
        )
        with op._state_store.transaction() as c:
            deadlines = {r: MachinesTable.timers(c, r, 2)[0].due for r in runs}
        fixture.unlink()
        op._registry.scan([str(root)])
        calls = _count_machine_reloads(op)
        _wait_until(
            lambda: all(
                _machine_record(op, r).reason == "definition_unavailable" for r in runs
            ),
            seconds=25,
        )
        start = time.monotonic()
        time.sleep(30)
        window = [(at, elapsed) for at, elapsed in calls if at >= start]
        print(
            "unavailable reload cost:",
            {
                "runs": run_count,
                "window_s": 30,
                "refreshes": len(window),
                "busy_s": sum(elapsed for _, elapsed in window),
                "offsets_s": [round(at - start, 2) for at, _ in window],
            },
        )
        fixture.write_text(source)
        restored = time.monotonic()
        _wait_until(
            lambda: all(op.get_run(r).status is RunStatus.SUCCESS for r in runs), seconds=65
        )
        print("timer recovery seconds:", round(time.monotonic() - restored, 2))
        with op._state_store.transaction() as c:
            for run_id in runs:
                fired = [t for t in MachinesTable.all_timers(c, run_id) if t.fired_at]
                assert len(fired) == 1 and fired[0].due == deadlines[run_id]
        assert op.fatal_error is None
        # 1, 2, 4, 8, 16, 32, ... delays: at most five attempts in this window,
        # regardless of how many runs share the unavailable machine definition.
        assert len(window) <= 5
    finally:
        op.close()


def test_unrelated_broken_source_does_not_reload_healthy_machine(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    (root / "machine.py").write_text(
        (Path(__file__).parents[1] / "fixtures" / "local_machine.py").read_text()
    )
    op = _operator(root, tmp_path / "state.db")
    try:
        (root / "other.py").write_text("import avalanche as ava\ndef broken(:\n")
        from runtime.operator.discovery import WorkflowDiscoveryError

        with pytest.raises(WorkflowDiscoveryError):
            op._refresh_workflows()
        assert any(d.kind == "import_error" for d in op._registry.view.diagnostics)
        calls = _count_machine_reloads(op)
        run_id = op.start_run("approval", input={"ticket": 9, "journal": str(tmp_path / "j")})
        _wait_until(lambda: op.get_run(run_id).status is RunStatus.WAITING)
        op._machine_host.send(run_id, "approved", {}, "advance")
        assert _wait_terminal(op, run_id).status is RunStatus.SUCCESS
        print("healthy machine with unrelated broken source refreshes:", len(calls))
        assert op.fatal_error is None
        assert not calls
    finally:
        op.close()


def test_watcher_reloads_wake_unavailable_machines_without_polling(tmp_path):
    """No timer or send is needed to recover queued work when watching source."""
    root = tmp_path / "source"
    root.mkdir()
    fixture = root / "machine.py"
    source = (Path(__file__).parents[1] / "fixtures" / "local_machine.py").read_text()
    fixture.write_text(source)
    op = Operator(
        [str(root)], watch=True, schedule=False, webhook_port=0, state_db=tmp_path / "state.db"
    )
    try:
        runs = [
            op.start_run("approval", input={"ticket": n, "journal": str(tmp_path / "j")})
            for n in range(3)
        ]
        _wait_until(lambda: all(_machine_record(op, r).phase == "waiting" for r in runs))
        calls = _count_machine_reloads(op)
        fixture.write_text("def invalid syntax:\n")
        _wait_until(
            lambda: all(_machine_record(op, r).reason == "definition_unavailable" for r in runs)
        )
        for run_id in runs:
            op._machine_host.send(run_id, "approved", {}, "queued")
        before = len(calls)
        time.sleep(3)
        assert len(calls) == before  # No owner polling while the watcher owns discovery.
        fixture.write_text(source)
        _wait_until(lambda: all(op.get_run(r).status is RunStatus.SUCCESS for r in runs))
        assert op.fatal_error is None
    finally:
        op.close()


@pytest.mark.parametrize("recovery", ["restart", "send", "retry"])
def test_transient_syntax_error_at_restart(tmp_path, recovery):
    """Reviewer reproduction: fix a typo, then recover the same keyed live run."""
    root = tmp_path / "source"
    root.mkdir()
    fixture = root / "machine.py"
    source = (Path(__file__).parents[1] / "fixtures" / "local_machine.py").read_text()
    fixture.write_text(source)
    db = tmp_path / "state.db"
    op = _operator(root, db)
    try:
        values = {"ticket": 31, "journal": str(tmp_path / "entries")}
        run_id = op.start_run("approval", input=values)
        _wait_until(lambda: op.get_run(run_id).status is RunStatus.WAITING)
        print("before:", _machine_record(op, run_id).phase)
        op.close()
        op = None
        fixture.write_text("def invalid syntax:\n")
        op = _operator(root, db)
        print("broken restart:", _machine_record(op, run_id).phase)
        if recovery == "restart":
            op.close()
            op = None
        fixture.write_text(source)
        if recovery == "restart":
            op = _operator(root, db)
        print("restored source:", _machine_record(op, run_id).phase)
        if recovery == "retry":
            op._machine_host.retry(run_id)
        receipt = op._machine_host.send(run_id, "approved", {}, "after-fix")
        _wait_until(lambda: _machine_record(op, run_id).entry == 2, seconds=10)
        record = _machine_record(op, run_id)
        same_key = op.start_run("approval", input=values)
        print(
            "outcomes:",
            {
                "recovery": recovery,
                "send": receipt.status,
                "after_send_phase": record.phase,
                "entry": record.entry,
                "same_key": same_key == run_id,
            },
        )
        assert receipt.status == "accepted" and same_key == run_id
        assert record.reason is None and record.phase != "needs_attention"
        assert _wait_terminal(op, run_id).status is RunStatus.SUCCESS
        assert op.fatal_error is None
    finally:
        if op is not None:
            op.close()


def _machine_facts(connection, run_id):
    from runtime.operator.state.machines import FactRecord

    return [
        FactRecord.model_validate({**json.loads(row["record_json"]), "tseq": row["tseq"]})
        for row in connection.execute(
            "SELECT tseq, record_json FROM machine_facts WHERE run_id=?", (run_id,)
        )
    ]


def _machine_record(op, run_id):
    from runtime.operator.state.machines import MachinesTable

    with op._state_store.transaction() as c:
        return MachinesTable.load(c, run_id)


def test_machine_state_entry_import_failure_is_interrupted_and_retryable(tmp_path):
    fixture = tmp_path / "machine.py"
    fixtures = Path(__file__).parents[1] / "fixtures"
    source = (fixtures / "local_machine.py").read_text()
    source += (fixtures / "agent_machine.py").read_text()
    fixture.write_text(source.replace("seconds=2", "seconds=4"))
    op = _operator(fixture, tmp_path / "state.db")
    try:
        run_id = op.start_run(
            "approval", input={"ticket": 18, "journal": str(tmp_path / "entries")}
        )
        _wait_until(lambda: op.get_run(run_id).status is RunStatus.WAITING)
        op._machine_host.send(run_id, "approved", {}, "advance")
        _wait_until(
            lambda: (
                _machine_record(op, run_id).entry == 2
                and _machine_record(op, run_id).phase == "waiting"
            )
        )
        fixture.write_text("def invalid syntax:\n")
        _wait_until(lambda: _machine_record(op, run_id).phase in {"interrupted", "closed"})
        assert _machine_record(op, run_id).phase == "interrupted"
        # The run waits for the retry and says why its entry did not start.
        held = op.get_run(run_id)
        assert held.status is RunStatus.WAITING
        assert (held.error_code, held.error_message) == (
            "flow_load_failed",
            "SyntaxError while loading machine.py; see run activity",
        )
        assert machine_head(op, run_id).error.startswith("SyntaxError: expected '('")
        interrupted_state_entry = _machine_record(op, run_id).entry

        def retry_refused(reason):
            import http.client

            from runtime.operator.web import start_browser_server

            # Behaviour fix: an unperformed retry must fail on every public path,
            # not acknowledge success while leaving the interrupted state entry alone.
            with pytest.raises(ValueError, match=reason):
                op._machine_host.retry(run_id)
            port = _free_port()
            address = f"127.0.0.1:{port}"
            server = serve_operator(op, port=port, block=False)
            browser = start_browser_server(address, port=0)
            try:
                with closing(grpc.insecure_channel(address)) as channel:
                    stub = pb_grpc.OperatorServiceV2Stub(channel)
                    with pytest.raises(grpc.RpcError) as error:
                        stub.ControlMachine(
                            pb.ControlMachineRequestV2(
                                request_json=json.dumps({"op": "retry", "run_id": run_id})
                            ),
                            timeout=10,
                        )
                    assert error.value.code() == grpc.StatusCode.FAILED_PRECONDITION
                    assert error.value.details() == reason
                http = http.client.HTTPConnection(browser.host, browser.port, timeout=10)
                try:
                    http.request(
                        "POST",
                        f"/api/v1/runs/{run_id}/machine/entries:retry",
                        body="{}",
                        headers={"Content-Type": "application/json"},
                    )
                    response = http.getresponse()
                    body = response.read().decode()
                    assert response.status == 409 and reason in body
                finally:
                    http.close()
                cli = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "ava_cli",
                        "run",
                        "retry",
                        run_id,
                        "--entry",
                        "--connect",
                        address,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                assert cli.returncode != 0 and reason in cli.stdout + cli.stderr
            finally:
                browser.close()
                server.stop(grace=0).wait()
            assert _machine_record(op, run_id).phase == "interrupted"
            assert _machine_record(op, run_id).entry == interrupted_state_entry

        retry_refused("definition_unavailable")
        with op._state_store.transaction() as c:
            from runtime.operator.state.machines import MachinesTable

            assert (
                MachinesTable.entry(c, run_id, interrupted_state_entry).disposition
                == "indeterminate"
            )
        state = _machine_record(op, run_id).state
        fixture.write_text(source.replace(state, "retired_" + state))
        op._refresh_workflows()
        receipt = op._machine_host.send(run_id, "approved", {}, "missing-state")
        with op._state_store.transaction() as c:
            facts = [
                json.loads(row[0])
                for row in c.execute(
                    "SELECT record_json FROM machine_facts WHERE run_id=?", (run_id,)
                )
            ]
        assert any(
            fact["receipt_id"] == receipt.receipt_id and fact["reason"] == "state_missing"
            for fact in facts
        )
        retry_refused("state_missing")
        fixture.write_text(source)
        op._machine_host.retry(run_id)
        assert _wait_terminal(op, run_id).status is RunStatus.SUCCESS
        assert _machine_record(op, run_id).entry == 4
        assert op.get_run(run_id).error_message is None
        assert machine_head(op, run_id).error is None
        # A state's agent step may run on a backend that cannot be copied.
        judged = op.start_run("agent_review", input={"ticket": 19})
        _wait_until(lambda: op.get_run(judged).status is RunStatus.WAITING)
        op._machine_host.send(judged, "approved", {}, "judge")
        assert _wait_terminal(op, judged).status is RunStatus.SUCCESS
        assert op.get_run_result(judged) == "close 19"
        assert op.fatal_error is None
    finally:
        op.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_a_run_left_running_by_a_killed_operator_is_stopped_and_failed(flows, tmp_path):
    state_db = tmp_path / "state.db"
    killed = subprocess.Popen(
        [sys.executable, "-c", _KILLED_OPERATOR, str(flows), str(state_db)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    coordinator = None
    try:
        report = json.loads(killed.stdout.readline())
        coordinator = report["coordinator"]
        assert _process_alive(coordinator)
        os.kill(coordinator, signal.SIGSTOP)  # A run process that cannot end itself.
        killed.send_signal(signal.SIGKILL)
        killed.wait(timeout=10)
        time.sleep(2)  # Longer than it would need to.
        assert _process_alive(coordinator)

        operator = _operator(flows, state_db)
        try:
            assert not _process_alive(coordinator)
            run = operator.get_run(report["run_id"])
            assert run.status is RunStatus.FAILED
            assert run.terminal_seal.reason == OPERATOR_RESTARTED_REASON
            assert {node.status for node in run.nodes.values()} == {NodeStatus.FAILED}
            assert {node.error for node in run.nodes.values()} == {OPERATOR_RESTARTED_REASON}
            summary = operator.list_run_summaries().runs[0]
            assert summary.status is RunStatus.FAILED
            assert summary.revision > report["sequence"]
            assert operator.current_sequence > report["sequence"]
        finally:
            operator.close()

        # The failure is stored, so the next restart neither stops nor fails it again.
        operator = _operator(flows, state_db)
        try:
            assert operator.get_run(report["run_id"]).terminal_seal == run.terminal_seal
        finally:
            operator.close()
    finally:
        if killed.poll() is None:
            killed.kill()
        if coordinator is not None and _process_alive(coordinator):
            os.killpg(coordinator, signal.SIGKILL)
        killed.stdout.close()
        killed.stdin.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_stopping_a_recorded_process_group_leaves_unrelated_processes_alone():
    sleeper = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        recorded = identify_run_process(sleeper.pid)
        assert recorded is not None
        reused = recorded.model_copy(update={"started": "Thu Jan  1 00:00:00 1970"})
        rebooted = recorded.model_copy(update={"booted": "Thu Jan  1 00:00:00 1970"})

        # Another process with the recorded ID, or any process after a restart of
        # the machine, is not the run's.
        assert stop_run_process(reused, grace=1.0) is False
        assert stop_run_process(rebooted, grace=1.0) is False
        assert sleeper.poll() is None

        assert stop_run_process(recorded, grace=1.0) is True
        assert sleeper.wait(timeout=5) == -signal.SIGTERM
        assert stop_run_process(recorded, grace=1.0) is False
    finally:
        if sleeper.poll() is None:
            sleeper.kill()


# ── Clients after a restart ──────────────────────────────


def test_v2_cursors_after_a_restart_start_at_the_stored_sequence(flows, tmp_path):
    state_db = tmp_path / "state.db"
    store = OperatorStateStore.open(state_db)
    try:
        with store.transaction() as connection:
            OperatorMetadataTable.write_sequences(
                connection, update_sequence=50_000_000, catalog_sequence=50_000_000
            )
    finally:
        store.close()
    operator = _operator(flows, state_db)
    port = _free_port()
    server = serve_operator(operator, port=port, block=False)
    try:
        with closing(grpc.insecure_channel(f"127.0.0.1:{port}")) as channel:
            stub = pb_grpc.OperatorServiceV2Stub(channel)
            # Naming fifty million earlier sequences would exceed this deadline.
            page = stub.ListRunSummaries(pb.ListRunSummariesRequestV2(), timeout=10)
            catalog = stub.DiscoverFlows(pb.DiscoverFlowsRequestV2(), timeout=10)
        assert page.cursor.event_ulid
        assert catalog.cursor.event_ulid
        assert operator.current_sequence >= 50_000_000
    finally:
        server.stop(grace=0).wait()
        operator.close()


def test_a_connected_client_reads_stored_runs_from_the_restarted_operator(flows, tmp_path):
    state_db = tmp_path / "state.db"
    port = _free_port()
    first = _operator(flows, state_db)
    server = serve_operator(first, port=port, block=False)
    provider = GrpcStateProvider(f"127.0.0.1:{port}", unary_timeout=5)
    try:
        run_id = provider.start_run("quick", input={"name": "ada"})
        _wait_terminal(first, run_id)
        before = provider.get_run(run_id)
        old_instance = before.operator_instance_id
        server.stop(grace=0).wait()
        first.close()

        second = _operator(flows, state_db)
        server = serve_operator(second, port=port, block=False)
        try:
            from runtime.operator.client import OperatorCallError

            after = None

            def read_restarted_run():
                nonlocal after
                try:
                    after = provider.get_run(run_id)
                except OperatorCallError as exc:
                    if exc.status != grpc.StatusCode.UNAVAILABLE:
                        raise
                    return False
                return after.operator_instance_id != old_instance

            # ping() can still report the old channel's recent success. Wait for
            # an actual snapshot from the new instance, not that cached health bit.
            _wait_until(read_restarted_run)
            assert after is not None
            assert after.operator_instance_id == second.operator_instance_id != old_instance
            assert after.status is RunStatus.SUCCESS
            assert _node_view(after) == _node_view(before)
            assert [run.run_id for run in provider.list_runs("quick")] == [run_id]
            assert before.run_name == after.run_name == "Greet ada"
            assert [run.run_name for run in provider.list_runs("quick")] == ["Greet ada"]
            # The result stored before the restart is served for the stored run.
            assert provider.get_run_result(run_id) == "HELLO ADA FROM NONE"
        finally:
            server.stop(grace=0).wait()
            second.close()
    finally:
        provider.close()


# ── Input files ──────────────────────────────────────────


def test_files_a_run_used_stay_next_to_the_database_and_unused_ones_go(flows, tmp_path):
    state_db = tmp_path / "state" / "state.db"
    port = _free_port()
    operator = _operator(flows, state_db)
    server = serve_operator(operator, port=port, block=False)
    try:
        with closing(grpc.insecure_channel(f"127.0.0.1:{port}")) as channel:
            stub = pb_grpc.OperatorServiceV2Stub(channel)

            def stage(name: str, content: bytes) -> pb.FileAttachmentV2:
                return stub.StageInputFile(
                    pb.StageInputFileRequestV2(
                        workflow_selector="documents",
                        field_name="document",
                        name=name,
                        media_type="text/plain",
                        content=content,
                    )
                )

            used = stage("used.txt", b"kept")
            unused = stage("unused.txt", b"dropped")
            stub.StartRun(
                pb.StartRunRequestV2(
                    run_id="run_files", workflow_selector="documents", input_files=[used]
                )
            )
        _wait_terminal(operator, "run_files")
    finally:
        server.stop(grace=0).wait()
        operator.close()

    folder = state_db.parent / "input-files"
    assert (folder / used.object_key).read_bytes() == b"kept"
    assert not (folder / unused.object_key).parent.exists()
    operator = _operator(flows, state_db)
    try:
        assert operator.get_run("run_files").status is RunStatus.SUCCESS
        with operator._state_store.transaction() as connection:
            request = RunsTable.read_request(connection, "run_files")
        assert request.input_files == (
            StagedInputFile(
                object_key=used.object_key,
                name="used.txt",
                media_type="text/plain",
                sha256=used.sha256,
                size_bytes=4,
            ),
        )
        assert request.input is not None and "document" in request.input
    finally:
        operator.close()


_DIRECTORY_FLOW = """
import os

import avalanche as ava
from pydantic import BaseModel


class Snapshot(BaseModel, frozen=True):
    files: int
    checkout: ava.Directory


@ava.source
def fill(checkout: ava.Directory) -> Snapshot:
    for index in range(6):
        (checkout.path / f"part-{index}.bin").write_bytes(os.urandom(1024 * 1024))
    return Snapshot(files=6, checkout=checkout)


@ava.step
def measure(snapshot: Snapshot) -> Snapshot:
    assert sum(path.stat().st_size for path in snapshot.checkout.path.iterdir()) == 6 << 20
    return snapshot


@ava.workflow
def checkout_flow():
    return (snapshot := fill(checkout=ava.Directory())) >> measure(snapshot)
"""


def test_a_run_directory_is_a_reference_kept_moved_and_removed_with_its_run(tmp_path):
    from runtime.operator.state.maintenance import StateMaintenance

    project = tmp_path / "project"
    project.mkdir()
    flow = project / "checkout_flow.py"
    flow.write_text(_DIRECTORY_FLOW)
    state_db = project / "state" / "state.db"
    operator = _operator(flow, state_db)
    try:
        run_id = operator.start_run("checkout_flow", TriggerKind.MANUAL)
        assert _wait_terminal(operator, run_id).status is RunStatus.SUCCESS
        result = operator.get_run_result(run_id)
        with operator._state_store.transaction() as connection:
            stored = [
                row["value_json"]
                for row in connection.execute(
                    "SELECT value_json FROM step_results WHERE run_id=?", (run_id,)
                )
            ]
    finally:
        operator.close()

    # A 6 MiB tree crossed two steps and the result as a reference only.
    assert len(stored) == 2 and all(len(value) < 1024 for value in stored)
    reference = result["checkout"].reference
    (folder,) = (state_db.parent / "workspaces" / "runs").iterdir()
    assert result["checkout"].path == folder
    names = [f"part-{index}.bin" for index in range(6)]
    assert sorted(path.name for path in folder.iterdir()) == names

    # The store is the only record of its folders: move the whole project, and an
    # operator started on the moved database serves the same reference and files.
    moved = tmp_path / "moved"
    project.rename(moved)
    state_db = moved / "state" / "state.db"
    flow = moved / "checkout_flow.py"
    operator = _operator(flow, state_db)
    try:
        restored = operator.get_run_result(run_id)["checkout"]
        assert restored.reference == reference
        assert restored.path == state_db.parent / "workspaces" / "runs" / folder.name
        assert sorted(path.name for path in restored.path.iterdir()) == names
        # A later run of the moved project gets its own folder beside the first.
        second = operator.start_run("checkout_flow", TriggerKind.MANUAL)
        assert _wait_terminal(operator, second).status is RunStatus.SUCCESS
        assert operator.get_run_result(second)["checkout"].path.parent == restored.path.parent
    finally:
        operator.close()

    with StateMaintenance.open(state_db) as maintenance:
        assert maintenance.info().directories.entries == 2
        (deleted,) = maintenance.delete([run_id], on_deleted=lambda run: None)
        assert deleted.directory_removed
        assert maintenance.info().directories.entries == 1
    assert not restored.path.exists()


_DIRECTORY_INPUT_FLOW = """
import avalanche as ava


class Request(ava.BaseInput):
    tree: ava.Directory


@ava.source
def edit(request: Request) -> ava.Directory:
    text = (request.tree.path / "nested" / "data.txt").read_text()
    (request.tree.path / "seen.txt").write_text(text)
    return request.tree


@ava.workflow(input=Request)
def tree_flow():
    return edit()
"""


def test_ava_run_directory_is_copied_into_the_operators_store(tmp_path):
    from runtime.operator.state.maintenance import StateMaintenance

    # The operator's project, its state and the client's directory are three
    # unrelated folders; the client never shares a working directory with it.
    project = tmp_path / "operator-project"
    project.mkdir()
    flow = project / "tree_flow.py"
    flow.write_text(_DIRECTORY_INPUT_FLOW)
    state_db = project / "state" / "state.db"
    source = tmp_path / "client" / "tree"
    (source / "nested").mkdir(parents=True)
    (source / "nested" / "data.txt").write_text("captured")
    (source / "large.bin").write_bytes(b"x" * (3 * 1024 * 1024 + 7))
    (source / "empty.txt").touch()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    operator = _operator(flow, state_db)
    server = serve_operator(operator, port=(port := _free_port()), block=False)
    try:
        started = subprocess.run(
            [
                sys.executable,
                "-m",
                "ava_cli",
                "run",
                "tree_flow",
                "--connect",
                f"127.0.0.1:{port}",
                "--dir",
                f"tree={source}",
            ],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=elsewhere,
        )
        assert started.returncode == 0, started.stderr
        run_id = started.stdout.strip()
        assert _wait_terminal(operator, run_id).status is RunStatus.SUCCESS
        returned = operator.get_run_result(run_id)
    finally:
        server.stop(grace=0).wait()
        operator.close()

    captures = state_db.parent / "workspaces" / "captures"
    (copy,) = captures.iterdir()
    assert returned.path == copy
    assert (copy / "seen.txt").read_text() == "captured"
    assert (copy / "large.bin").stat().st_size == 3 * 1024 * 1024 + 7
    assert (copy / "empty.txt").read_bytes() == b""
    # The run worked on the operator's copy; the client's directory is untouched.
    assert not (source / "seen.txt").exists()

    with StateMaintenance.open(state_db) as maintenance:
        maintenance.delete([run_id], on_deleted=lambda run: None)
    assert not copy.exists()


def test_closing_a_lasting_staging_folder_keeps_only_used_files(tmp_path):
    staging = InputFileStaging(tmp_path, keep_used_files=True)
    used = staging.stage("used.txt", "", b"u")
    unused = staging.stage("unused.txt", "", b"x")
    with staging.claims() as claims:
        claims.file(used.object_key, sha256=used.sha256, size_bytes=1)
        assert claims.files == (used,)

    staging.close()

    assert (tmp_path / used.object_key).read_bytes() == b"u"
    assert not (tmp_path / unused.object_key).parent.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_a_group_that_cannot_be_stopped_fails_startup_with_its_id(flows, tmp_path, monkeypatch):
    sleeper = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        recorded = identify_run_process(sleeper.pid)
        store = OperatorStateStore.open(tmp_path / "state.db")
        try:
            stored = _stored_run()
            with store.transaction() as connection:
                RunsTable.create(connection, stored, RunRequest(), recorded)
                OperatorMetadataTable.write_sequences(
                    connection, update_sequence=11, catalog_sequence=11
                )
        finally:
            store.close()

        def refuse(process_group, signal_number):
            raise PermissionError("operation not permitted")

        monkeypatch.setattr(run_processes.os, "killpg", refuse)
        with pytest.raises(RunProcessStopError, match=str(sleeper.pid)):
            _operator(flows, tmp_path / "state.db")
        assert sleeper.poll() is None
        # Nothing was marked failed: the run is still unfinished for the next start.
        store = OperatorStateStore.open(tmp_path / "state.db")
        try:
            with store.transaction() as connection:
                (loaded,) = RunsTable.load_all(connection)
        finally:
            store.close()
        assert loaded.stored.run.status is RunStatus.RUNNING
    finally:
        sleeper.kill()
        sleeper.wait(timeout=5)


def test_a_run_whose_first_write_fails_can_be_started_again_with_its_id(
    flows, tmp_path, monkeypatch
):
    operator = _operator(flows, tmp_path / "state.db")
    try:
        create = RunsTable.create
        calls = []

        def fail_once(*args, **kwargs):
            calls.append(None)
            if len(calls) == 1:
                raise StateStoreError("disk full")
            return create(*args, **kwargs)

        monkeypatch.setattr(RunsTable, "create", staticmethod(fail_once))
        sequence = operator.current_sequence
        with pytest.raises(StateStoreError):
            operator.start_run("quick", run_id="retried")
        assert operator.get_run("retried") is None
        assert operator.current_sequence == sequence

        run_id = operator.start_run("quick", run_id="retried")
        assert _wait_terminal(operator, run_id).status is RunStatus.SUCCESS
    finally:
        operator.close()


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_run_processes_are_identified_from_proc_without_ps(monkeypatch):
    monkeypatch.setenv("PATH", "")
    sleeper = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    try:
        recorded = identify_run_process(sleeper.pid)
        assert recorded is not None
        assert recorded.process_group == sleeper.pid
        assert operator_module._coordinator_group_has_live_members(sleeper.pid)
        assert stop_run_process(recorded, grace=1.0) is True
        # Do not reap yet: a container's PID 1 may retain exactly this zombie.
        # killpg still sees its group, but it can no longer execute workflow code.
        zombie = run_processes._proc_process(sleeper.pid)
        assert zombie is not None and zombie.state == "Z"
        assert operator_module._coordinator_group_exists(sleeper.pid) is True
        assert not operator_module._coordinator_group_has_live_members(sleeper.pid)
        assert sleeper.wait(timeout=5) == -signal.SIGTERM
    finally:
        if sleeper.poll() is None:
            sleeper.kill()
        sleeper.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_a_run_process_is_still_stopped_after_the_clock_steps(monkeypatch):
    sleeper = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    try:
        recorded = identify_run_process(sleeper.pid)
        assert recorded is not None
        # A wall-clock step (NTP, a VM time sync) moves the kernel's reported boot
        # time without a reboot.
        read_proc = run_processes._read_proc

        def stepped(path):
            text = read_proc(path)
            if path == run_processes._PROC / "stat":
                text = re.sub(
                    r"^btime (\d+)$",
                    lambda match: f"btime {int(match[1]) + 3600}",
                    text,
                    flags=re.MULTILINE,
                )
            return text

        monkeypatch.setattr(run_processes, "_read_proc", stepped)
        assert stop_run_process(recorded, grace=1.0) is True
        assert sleeper.wait(timeout=5) == -signal.SIGTERM
    finally:
        if sleeper.poll() is None:
            sleeper.kill()


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_a_run_process_recorded_in_another_boot_is_not_stopped(monkeypatch):
    sleeper = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    try:
        recorded = identify_run_process(sleeper.pid)
        assert recorded is not None
        # After a reboot the kernel reports a new boot ID, and a process with the
        # recorded ID and start time would be an unrelated one.
        read_proc = run_processes._read_proc
        boot_id = run_processes._PROC / "sys" / "kernel" / "random" / "boot_id"

        def rebooted(path):
            if path == boot_id:
                return "00000000-0000-4000-8000-000000000000\n"
            return read_proc(path)

        monkeypatch.setattr(run_processes, "_read_proc", rebooted)
        assert stop_run_process(recorded, grace=1.0) is False
        assert sleeper.poll() is None
    finally:
        sleeper.kill()
        sleeper.wait(timeout=5)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_a_missing_ps_command_is_a_lookup_error(monkeypatch):
    monkeypatch.setattr(run_processes.sys, "platform", "darwin")
    monkeypatch.setattr(run_processes.shutil, "which", lambda name: None)
    with pytest.raises(RunProcessLookupError, match="ps"):
        identify_run_process(os.getpid())


@pytest.mark.parametrize("failure", ["exit", "timeout"])
def test_capped_event_reason_on_every_surface_and_retry(tmp_path, monkeypatch, capsys, failure):
    """#539/#540 on a real operator, gRPC server, REST proxy and CLI.

    A crashing or hanging validator spends the receipt's three-failure budget; the run
    then shows `validation_retry_limit` on gRPC, REST and the CLI. After the source is
    repaired, `ava run retry --entry` validates it again and the run proceeds in order.
    """
    import socket

    import grpc
    from fastapi.testclient import TestClient

    from ava_cli.app import main as ava
    from runtime.operator import machine_validation
    from runtime.operator.proto import operator_pb2 as pb
    from runtime.operator.proto import operator_pb2_grpc as pb_grpc
    from runtime.operator.rest import create_rest_app
    from runtime.operator.server import serve
    from runtime.operator.state.machines import MachinesTable

    root = tmp_path / "source"
    root.mkdir()
    source = (Path(__file__).parents[1] / "fixtures" / "local_machine.py").read_text()
    source = source.replace(
        "import avalanche as ava",
        """import avalanche as ava
import os
from pydantic import model_validator

class Approval(ava.BaseInput):
    gate: str
    attempts: str
    failure: str

    @model_validator(mode="after")
    def check_process(self):
        with Path(self.attempts).open("a") as output:
            output.write(f"{time.time()}\\n")
        if Path(self.gate).exists():
            if self.failure == "exit":
                os._exit(23)
            time.sleep(65)
        return self
""",
    ).replace('pending.on("approved")', 'pending.on("approved", payload=Approval)')
    (root / "machine.py").write_text(source)
    if failure == "timeout":
        run = machine_validation.subprocess.run

        def bounded_child(args, **kwargs):
            if args[1:] == ["-m", "runtime.operator.machine_validation"]:
                # The failing child still hangs for 65 s. Leave room for process
                # startup and the repaired validator on a loaded host.
                kwargs["timeout"] = 5  # Real child timeout, not a synthetic exception.
            return run(args, **kwargs)

        monkeypatch.setattr(machine_validation.subprocess, "run", bounded_child)
    gate, attempts = tmp_path / "fail-validation", tmp_path / "attempts"
    gate.touch()
    op = _operator(root, tmp_path / "state.db")
    with socket.socket() as sock:
        sock.bind(("localhost", 0))
        port = sock.getsockname()[1]
    server = serve(op, port=port, block=False)
    channel = grpc.insecure_channel(f"localhost:{port}")
    try:
        grpc.channel_ready_future(channel).result(timeout=5)
        stub = pb_grpc.OperatorServiceV2Stub(channel)
        rest = TestClient(create_rest_app(channel))
        run_id = op.start_run("approval", input={"ticket": 1, "journal": str(tmp_path / "j")})
        _wait_until(lambda: _machine_record(op, run_id).phase == "waiting")
        payload = {"gate": str(gate), "attempts": str(attempts), "failure": failure}
        capped = op._machine_host.send(run_id, "approved", payload, "capped")
        behind = op._machine_host.send(
            run_id, "approved", {**payload, "gate": str(tmp_path / "absent")}, "behind"
        )
        assert capped.status == behind.status == "accepted"
        _wait_until(lambda: _machine_record(op, run_id).reason == "validation_retry_limit", 90)
        capped_at = len(attempts.read_text().splitlines())
        time.sleep(4)
        assert len(attempts.read_text().splitlines()) == capped_at  # no automatic retries

        def grpc_head():
            reply = stub.ControlMachine(pb.ControlMachineRequestV2(
                request_json=json.dumps({"op": "get", "run_id": run_id})), timeout=30)
            return json.loads(reply.result_json)

        assert grpc_head()["reason"] == "validation_retry_limit"
        snapshot = stub.GetRunSnapshot(pb.GetRunSnapshotRequestV2(run_id=run_id), timeout=30)
        assert json.loads(snapshot.machine_json)["reason"] == "validation_retry_limit"
        response = rest.get(f"/v1/runs/{run_id}/machine")
        assert response.status_code == 200
        assert response.json()["reason"] == "validation_retry_limit"
        capsys.readouterr()
        assert ava(["run", "show", run_id, "--json", "--connect", f"localhost:{port}"]) == 0
        shown = json.loads(capsys.readouterr().out)
        assert json.loads(shown["machine_json"])["reason"] == "validation_retry_limit"
        with op._state_store.transaction() as c:
            facts = _machine_facts(c, run_id)
        failed = [f for f in facts if f.status == "validation_failed"]
        assert len(failed) == 3 and all(f.receipt_id == capped.receipt_id for f in failed)
        expected = "MachineValidationProcessError" if failure == "exit" else "TimeoutExpired"
        assert all(expected in (f.reason or "") for f in failed)

        gate.unlink()  # repair: the validator no longer fails
        args = ["run", "retry", run_id, "--entry", "--connect", f"localhost:{port}"]
        assert ava(args) == 0
        assert _wait_terminal(op, run_id).status is RunStatus.SUCCESS
        with op._state_store.transaction() as c:
            facts = _machine_facts(c, run_id)
            assert not MachinesTable.inbox(c, run_id)
        consumed = [f.receipt_id for f in facts if f.status == "consumed"]
        assert consumed[:1] == [capped.receipt_id]  # receipt order kept
        assert _machine_record(op, run_id).reason is None
        assert op.fatal_error is None
    finally:
        channel.close()
        server.stop(grace=0).wait()
        op.close()
