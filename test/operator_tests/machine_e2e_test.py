"""Operator proofs: real capture/discovery and state work, no mocked scheduler."""

import asyncio
import importlib.util
import json
import sys
from datetime import timedelta
from pathlib import Path
from typing import Literal

import pytest
from pydantic import BaseModel, ValidationError

import avalanche as ava
from avalanche.machine_waits import MachineWaits
from runtime.operator.discovery import WorkflowDiscoveryError, raise_for_discovery_diagnostics
from runtime.operator.registry import WorkflowRegistry

SDK = Path(__file__).resolve().parents[2]
EXAMPLE = SDK / "examples" / "pr_lifecycle.py"
GOLDEN = SDK / "test" / "fixtures" / "pr_lifecycle.machine.json"


def load_example():
    spec = importlib.util.spec_from_file_location("machine_pr_example", EXAMPLE)
    module = importlib.util.module_from_spec(spec)
    # Register before executing, as `import` does: pydantic 2.14 looks the
    # module up in sys.modules when the example parametrizes `ava.Event[...]`.
    sys.modules["machine_pr_example"] = module
    spec.loader.exec_module(module)
    return module


def test_operator_native_calls(tmp_path):
    import time

    from avalanche.references import local_directory
    from avalanche.results import decode_workflow_result
    from runtime.operator.models import RunStatus
    from runtime.operator.operator import Operator
    from runtime.operator.state.machines import MachinesTable

    fixture = SDK / "test" / "fixtures" / "local_machine.py"
    source = tmp_path / "source"
    source.mkdir()
    (source / "data.txt").write_text("native call")
    tree = local_directory(source)
    file = ava.File.from_path(tree.path / "data.txt", directory=tree)
    values = {"id": 10, "document": file.model_dump(), "directory": tree.model_dump()}
    op = Operator(
        [str(fixture)],
        watch=False,
        schedule=False,
        webhook_port=0,
        state_db=tmp_path / "state.db",
    )

    def wait_for(predicate):
        until = time.monotonic() + 90
        while time.monotonic() < until:
            result = predicate()
            if result:
                return result
            assert op.fatal_error is None, op.fatal_error
            time.sleep(0.02)
        raise AssertionError("native call did not progress")

    def instance(run_id):
        with op._state_store.transaction() as connection:
            return MachinesTable.load(connection, run_id)

    def terminal(run_id):
        return wait_for(
            lambda: (
                op.get_run(run_id).status
                in {RunStatus.SUCCESS, RunStatus.FAILED, RunStatus.CANCELLED}
            )
        )

    # Each list row carries its family: the run that started it, and its child count.
    family = {}
    try:
        for target in ("echo_child", "flow_call_machine", "call_machine"):
            run = op.start_run("call_parent", input={**values, "target": target, "depth": 1})
            terminal(run)
            state = op.get_run(run)
            assert state.status == RunStatus.SUCCESS, state
            result = decode_workflow_result(op._get_run_result_payload(run))
            assert result["id"] == 10
            assert result["document"].ref == file.ref
            assert result["directory"].reference == tree.reference
            links = op.run_links(run)["children"]
            assert len(links) == 1 and links[0].created
            assert op.run_links(links[0].child_run_id)["parents"][0].parent_run_id == run
            family[links[0].child_run_id] = run
            assert op.get_run_summary(run)[0].child_run_count == 1
            assert op.get_run_summary(run)[0].parent_run_id is None
            assert op.get_run_summary(links[0].child_run_id)[0].parent_run_id == run

        # A call switched off with when=False shows as skipped, display only: the
        # step after it runs with its None and the run still succeeds.
        from runtime.operator.models import NodeStatus

        switched_off = op.start_run("machine_call_state_entry", input={"id": 12})
        terminal(switched_off)
        state = op.get_run(switched_off)
        assert state.status == RunStatus.SUCCESS, state
        assert decode_workflow_result(op._get_run_result_payload(switched_off))["id"] == 12
        assert not op.run_links(switched_off)["children"]
        by_name = {node.name: node for node in state.nodes.values()}
        assert by_name["start_run"].status == NodeStatus.SKIPPED
        assert by_name["start_run"].skip_reason == "when=False"
        assert by_name["call_machine"].status == NodeStatus.SUCCESS
        assert by_name["echo_result"].status == NodeStatus.SUCCESS
        assert (state.skips.count, state.skips.first_reason) == (1, "when=False")

        # A retained key can outlive its result: fail the call, not the host owner.
        from runtime.operator.state.results import RunResultTable

        expired = op.start_run("keyed_echo_child", input={"id": 19})
        terminal(expired)
        with op._state_store.transaction() as connection:
            stored = RunResultTable.delete(connection, expired)
        assert stored is not None
        op._result_store.discard(stored)
        unavailable = op.start_run(
            "call_parent", input={"id": 19, "target": "keyed_echo_child"}
        )
        terminal(unavailable)
        assert op.get_run(unavailable).status == RunStatus.FAILED
        assert any(
            "child_run_failed" in (node.error or "") and expired in node.error
            for node in op.get_run(unavailable).nodes.values()
        )

        large = op.start_run("large_call_parent")
        terminal(large)
        assert op.get_run(large).status == RunStatus.SUCCESS
        assert len(decode_workflow_result(op._get_run_result_payload(large))) == 3 * 1024 * 1024
        parallel = op.start_run("parallel_call_parent")
        terminal(parallel)
        assert decode_workflow_result(op._get_run_result_payload(parallel)) == 6 * 1024 * 1024
        assert len(op.run_links(parallel)["children"]) == 2

        for target in ("echo_child", "failing_child_machine"):
            failed = op.start_run(
                "call_parent", input={"id": 20, "fail": True, "target": target}
            )
            terminal(failed)
            assert op.get_run(failed).status == RunStatus.FAILED
            assert any(
                "child_run_failed" in (node.error or "")
                for node in op.get_run(failed).nodes.values()
            )
            if target == "failing_child_machine":
                # A failed entry step fails the machine run itself with the step's
                # error; it is not held as interrupted.
                (link,) = op.run_links(failed)["children"]
                child = op.get_run(link.child_run_id)
                assert child.status == RunStatus.FAILED
                assert child.error_code == "node_failed"
                assert child.error_step == "e1.echo_result_1"
                with op._state_store.transaction() as connection:
                    machine = MachinesTable.load(connection, child.run_id)
                assert machine.phase == "closed" and machine.reason is None

        # A failed or cancelled run frees its key: the next start of the key is a fresh
        # run with the new input, the old run stays readable by its ID, key-addressed
        # reads go to the newest run, and a send repeated after the fresh start answers
        # the earlier receipt without reaching the new run. A succeeded key is kept.
        import socket
        from uuid import uuid4

        import grpc

        from runtime.operator.proto import operator_pb2 as pb
        from runtime.operator.proto import operator_pb2_grpc as pb_grpc
        from runtime.operator.server import serve as serve_operator

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        server = serve_operator(op, port=port, block=False)
        channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        stub = pb_grpc.OperatorServiceV2Stub(channel)

        def start(target, values):
            # The public start path (ava run, REST, the UI), which resolves the key first.
            selector = next(
                item.selector for item in op.list_workflows() if item.name == target
            )
            return stub.StartRun(
                pb.StartRunRequestV2(
                    run_id=f"run_{uuid4().hex[:8]}",
                    workflow_selector=selector,
                    input_json=json.dumps(values),
                    context_json="{}",
                    trigger=pb.START_RUN_TRIGGER_V2_MANUAL,
                ),
                timeout=30,
            ).run_id

        for target in ("failing_child_machine", "keyed_echo_child"):
            first = start(target, {"id": 30, "fail": True})
            terminal(first)
            assert op.get_run(first).status == RunStatus.FAILED
            second = start(target, {"id": 30})
            assert second != first
            terminal(second)
            assert op.get_run(second).status == RunStatus.SUCCESS
            assert op.get_run(first).status == RunStatus.FAILED
            assert op._machine_host.resolve(target, {"id": 30}) == second
            assert start(target, {"id": 30, "fail": True}) == second
        channel.close()
        server.stop(grace=0).wait()
        journal = str(tmp_path / "fresh-start-journal")
        held = op.start_run("approval", input={"ticket": 31, "journal": journal})
        wait_for(lambda: op.get_run(held).status == RunStatus.WAITING)
        ignored = op._machine_host.send(held, "unhandled", {}, "delivery-31")
        op._machine_host.cancel(held)
        assert op.get_run(held).status == RunStatus.CANCELLED
        fresh = op.start_run("approval", input={"ticket": 31, "journal": journal})
        assert fresh != held
        wait_for(lambda: op.get_run(fresh).status == RunStatus.WAITING)
        assert op._machine_host.resolve("approval", {"ticket": 31}) == fresh
        repeated = op._machine_host.send(fresh, "unhandled", {}, "delivery-31")
        assert repeated.duplicate and repeated.receipt_id == ignored.receipt_id
        with op._state_store.transaction() as connection:
            assert not connection.execute(
                "SELECT 1 FROM wait_receipts WHERE run_id=?", (fresh,)
            ).fetchall()
        op._machine_host.cancel(fresh)

        # A failed run is retried from a state entry: a new run of its key enters that
        # state with the data the entry was entered with, linked both ways; the
        # failed run stays as it is. Only the key's newest failed or cancelled run,
        # and only a visited entry whose data was recorded, can be retried.
        from avalanche.local_waits import WaitRefusalError

        notes = str(tmp_path / "notes")
        Path(notes + ".fail").touch()
        failed = op.start_run("note_machine", input={"ticket": 32, "journal": notes})
        wait_for(lambda: op.get_run(failed).status == RunStatus.WAITING)
        op._machine_host.send(failed, "submit", {"text": "draft"}, "note-submit")
        wait_for(
            lambda: instance(failed).state == "drafting" and instance(failed).phase == "waiting"
        )
        op._machine_host.send(failed, "publish", {"text": "first"}, "note-publish")
        terminal(failed)
        assert op.get_run(failed).status == RunStatus.FAILED
        drafted = op._machine_host.retry_from(failed, 2)
        wait_for(lambda: op.get_run(drafted).status == RunStatus.WAITING)
        record = instance(drafted)
        assert (record.state, record.entry) == ("drafting", 1)
        assert record.payload == {"text": "draft"}
        assert record.retry_of.model_dump() == {"run_id": failed, "entry": 2}
        assert instance(failed).retried_by.model_dump() == {"run_id": drafted, "entry": 2}
        assert op.get_run(failed).status == RunStatus.FAILED
        assert op._machine_host.resolve("note_machine", {"ticket": 32}) == drafted
        for run, entry, code in (
            (failed, None, "run_not_newest"),
            (drafted, None, "run_not_retryable"),
        ):
            with pytest.raises(WaitRefusalError, match=code):
                op._machine_host.retry_from(run, entry)
        op._machine_host.send(drafted, "publish", {"text": "second"}, "note-publish-2")
        terminal(drafted)
        assert op.get_run(drafted).status == RunStatus.FAILED
        with pytest.raises(WaitRefusalError, match="entry_not_visited"):
            op._machine_host.retry_from(drafted, 3)
        # An entry recorded before entries kept their data offers only the last entry.
        with op._state_store.transaction() as connection:
            connection.execute(
                "UPDATE machine_state_entries "
                "SET record_json=json_remove(record_json, '$.data') WHERE run_id=? AND entry=1",
                (drafted,),
            )
        with pytest.raises(WaitRefusalError, match="entry_data_not_recorded"):
            op._machine_host.retry_from(drafted, 1)
        Path(notes + ".fail").unlink()
        published = op._machine_host.retry_from(drafted, None)
        terminal(published)
        assert op.get_run(published).status == RunStatus.SUCCESS
        assert instance(published).retry_of.model_dump() == {"run_id": drafted, "entry": 2}
        assert decode_workflow_result(op._get_run_result_payload(published)) == "second"
        assert op._machine_host.resolve("note_machine", {"ticket": 32}) == published

        # A7: idle machines expose event waits without inspecting node detail.
        idle = op.start_run(
            "approval", input={"ticket": 71, "journal": str(tmp_path / "idle-state-entries")}
        )
        wait_for(lambda: op.get_run_summary(idle)[0].human_status == "waiting")
        idle_summary = op.get_run_summary(idle)[0]
        assert idle_summary.kind == "machine"
        assert idle_summary.waiting_on == (0, 0, 1, 0, 0)

        lifecycle = op.start_run(
            "lifecycle_call_parent",
            input={"ticket": 70, "journal": str(tmp_path / "lifecycle-state-entries")},
        )
        lifecycle_link = wait_for(lambda: op.run_links(lifecycle)["children"])[0]
        wait_for(lambda: op.get_run(lifecycle_link.child_run_id).status == RunStatus.WAITING)
        assert op.get_run(lifecycle).status == RunStatus.RUNNING
        op._machine_host.send(lifecycle_link.child_run_id, "approved", {}, "close-child")
        terminal(lifecycle)
        assert op.get_run(lifecycle).status == RunStatus.SUCCESS

        timed = op.start_run("timeout_parent", input={"id": 30})
        terminal(timed)
        assert any(
            "child_run_timeout" in (node.error or "")
            for node in op.get_run(timed).nodes.values()
        )
        timed_child = op.run_links(timed)["children"][0].child_run_id
        wait_for(lambda: op.get_run(timed_child).status == RunStatus.RUNNING)
        op.cancel_run(timed)  # Cancelling a terminal timeout must not cancel its live child.
        assert op.get_run(timed_child).status == RunStatus.RUNNING

        cancelled = op.start_run("call_parent", input={"id": 31, "target": "slow_child"})
        cancel_child = wait_for(lambda: op.run_links(cancelled)["children"])[0].child_run_id
        op.cancel_run(cancel_child)
        terminal(cancelled)
        assert any(
            "child_run_cancelled" in (node.error or "")
            for node in op.get_run(cancelled).nodes.values()
        )

        created = op.start_run("call_parent", input={"id": 40, "target": "slow_child"})
        link = wait_for(lambda: op.run_links(created)["children"])[0]
        wait_for(lambda: link.child_run_id in op._active_runs)
        op.cancel_run(created)
        terminal(created)
        terminal(link.child_run_id)
        assert op.get_run(link.child_run_id).status == RunStatus.CANCELLED

        for name, code in (
            ("self_wait_machine", "child_run_self_wait"),
            ("cycle_a", "child_run_wait_cycle"),
        ):
            refused = op.start_run(name, input={"id": 60})
            terminal(refused)
            states = [op.get_run(refused)]
            states += [
                op.get_run(link.child_run_id) for link in op.run_links(refused)["children"]
            ]
            assert any(
                code in (node.error or "") for state in states for node in state.nodes.values()
            ), states

        existing = op.start_run("slow_child", input={"id": 50})
        attached = op.start_run("call_parent", input={"id": 50, "target": "slow_child"})
        link = wait_for(lambda: op.run_links(attached)["children"])[0]
        assert link.child_run_id == existing and not link.created
        # Attaching by key counts a child but does not make the parent its starter.
        wait_for(lambda: op.get_run_summary(attached)[0].child_run_count == 1)
        assert op.get_run_summary(existing)[0].parent_run_id is None
        op.cancel_run(attached)
        terminal(attached)
        assert op.get_run(existing).status not in {RunStatus.CANCELLED, RunStatus.FAILED}

        # A7 also counts an armed state timer as sleep, not only its accept wait.
        timed_idle = op.start_run(
            "approval", input={"ticket": 72, "journal": str(tmp_path / "timer-state-entries")}
        )
        wait_for(lambda: op.get_run_summary(timed_idle)[0].human_status == "waiting")
        op._machine_host.send(timed_idle, "approved", {}, "arm-state-timer")
        wait_for(lambda: op.get_run_summary(timed_idle)[0].waiting_on == (0, 0, 1, 0, 1))

        # Read the same persisted tree through the real REST bridge and CLI transport.
        import socket
        import subprocess
        import sys
        from urllib.request import urlopen

        from runtime.operator.server import serve
        from runtime.operator.web import start_browser_server

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        server = serve(op, port=port, block=False)
        browser = start_browser_server(f"127.0.0.1:{port}", port=0)
        try:
            url = f"http://127.0.0.1:{browser.port}/api/v1/runs/{attached}/links"
            with urlopen(url) as reply:
                rest_links = json.load(reply)
            assert rest_links["children"][0]["child_run_id"] == existing
            # The run list itself carries the family, no request per row; a run
            # with none leaves both fields out, so older clients read it unchanged.
            rows = {}
            for selector in ("call_parent", "echo_child", "slow_child"):
                with urlopen(
                    f"http://127.0.0.1:{browser.port}/api/v1/runs"
                    f"?workflow_selector={selector}&page_size=200"
                ) as reply:
                    rows |= {row["run_id"]: row for row in json.load(reply)["runs"]}
            assert rows[attached]["child_run_count"] == 1
            assert "parent_run_id" not in rows[attached]
            assert "parent_run_id" not in rows[existing]
            assert "child_run_count" not in rows[existing]
            echo = next(child for child in family if child in rows)
            assert rows[echo]["parent_run_id"] == family[echo]
            assert rows[family[echo]]["child_run_count"] == 1
            (tmp_path / "run-family-rows.json").write_text(
                json.dumps({run: rows[run] for run in (attached, existing, echo)}, indent=2)
            )
            command = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "ava_cli",
                    "run",
                    "links",
                    attached,
                    "--connect",
                    f"127.0.0.1:{port}",
                    "--json",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=True,
            )
            assert json.loads(command.stdout) == rest_links
            import grpc

            from runtime.operator.proto import operator_pb2 as pb
            from runtime.operator.proto import operator_pb2_grpc as rpc

            with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
                before = (
                    rpc.OperatorServiceV2Stub(channel)
                    .GetRunSummary(pb.GetRunSummaryRequestV2(run_id=idle))
                    .summary
                )
            assert before.kind == "machine" and before.status == "waiting"
            assert before.waiting_on.event == 1
        finally:
            browser.close()
            server.stop(grace=0).wait()
    finally:
        op.close()

    # A8: one process owns the same database after the first host shuts down.
    op = Operator(
        [str(fixture)],
        watch=False,
        schedule=False,
        webhook_port=0,
        state_db=tmp_path / "state.db",
    )
    server = serve(op, port=0, block=False)
    try:
        with grpc.insecure_channel(f"127.0.0.1:{server._avalanche_bound_port}") as channel:
            after = (
                rpc.OperatorServiceV2Stub(channel)
                .GetRunSummary(pb.GetRunSummaryRequestV2(run_id=idle))
                .summary
            )
        assert after.SerializeToString(deterministic=True) == before.SerializeToString(
            deterministic=True
        )
        # The restarted operator rebuilds every run's family from the stored links.
        for child, parent in family.items():
            assert op.get_run_summary(child)[0].parent_run_id == parent
            assert op.get_run_summary(parent)[0].child_run_count == 1
        assert op.get_run_summary(attached)[0].child_run_count == 1
        assert op.get_run_summary(existing)[0].parent_run_id is None
        from google.protobuf.json_format import MessageToDict

        evidence = {
            "A7": MessageToDict(after, preserving_proto_field_name=True),
            "A8_byte_equal": after.SerializeToString(deterministic=True)
            == before.SerializeToString(deterministic=True),
        }
        (tmp_path / "machine-status-evidence.json").write_text(json.dumps(evidence, indent=2))
        print("MACHINE_STATUS_EVIDENCE", json.dumps(evidence, sort_keys=True))
    finally:
        server.stop(grace=0).wait()
        op.close()


def test_native_calls():
    class Input(ava.BaseInput):
        id: int

    class Output(BaseModel):
        id: int

    @ava.step
    def answer(value: Input) -> Output:
        return Output(id=value.id)

    @ava.workflow(input=Input, output=Output)
    def child():
        return answer(ava.input)

    @ava.workflow(input=Input, output=Output)
    def entry():
        return ava.call(child, ava.input)

    @ava.machine(input=Input, key=("id",))
    def instance():
        done = ava.state(entry, initial=True, final=True)
        return done

    @ava.workflow(output=Output)
    def parent():
        return ava.call(instance, Input(id=7))

    driver = parent().test()
    assert driver.handle.result(timeout=1) == Output(id=7)
    assert len(driver.host.instances) == 1
    assert len(driver.host.flow_runs) == 1

    class Doubled(BaseModel):
        twice: int

    @ava.step
    def double(value: Output) -> Doubled:
        return Doubled(twice=value.id * 2)

    # No declared output: the call types the result by the chain's last step.
    @ava.workflow(input=Input)
    def chained():
        return (first := answer(ava.input)) >> double(first)

    @ava.workflow
    def calls_chained():
        return ava.call(chained, Input(id=3))

    assert calls_chained().test().handle.result(timeout=1) == Doubled(twice=6)

    # A reference to the same definition is not a recursive graph build.
    @ava.workflow
    def recursive_work():
        return ava.start_run(recursive, Input(id=2), when=False)

    @ava.machine(input=Input, key=("id",))
    def recursive():
        done = ava.state(recursive_work, initial=True, final=True)
        return done

    assert recursive.test(Input(id=1)).handle.result(timeout=1) is None

    from avalanche.machine_test import MachineTest, WorkflowTest
    from avalanche.run_steps import ChildRunError

    spec = importlib.util.spec_from_file_location(
        "calls_fixture", SDK / "test/fixtures/local_machine.py"
    )
    fixture = importlib.util.module_from_spec(spec)
    sys.modules["calls_fixture"] = fixture  # as `import` does; see load_example
    spec.loader.exec_module(fixture)
    nested = fixture.call_machine.test(fixture.CallInput(id=1, depth=2))
    assert nested.handle.result(timeout=1).id == 1
    assert len(nested.host.instances) == 3
    self_wait = MachineTest(fixture.self_wait_machine, fixture.CallInput(id=9), stub=None)
    with pytest.raises(ChildRunError, match="child_run_self_wait"):
        self_wait._sync(self_wait._drive())
    cycle = MachineTest(fixture.cycle_a, fixture.CallInput(id=9), stub=None)
    with pytest.raises(ChildRunError, match="child_run_failed"):
        cycle._sync(cycle._drive())
    assert any(
        "child_run_wait_cycle" in str(item.handle.exception())
        for item in cycle.host.instances.values()
    )

    parked = fixture.call_parent().test(
        fixture.CallInput(id=80, target="slow_child"), targets=(fixture.slow_child,)
    )
    parked_child = parked.host.flow_runs[0]
    # Re-attach to the same keyed child and ignore changed non-key input.
    attached = WorkflowTest(
        fixture.call_parent(),
        fixture.CallInput(id=80, target="slow_child", fail=True),
        host=parked.host,
    )
    attached._sync(attached._drive())
    attached.handle.cancel()
    assert attached.handle.cancelled() and not parked_child.handle.cancelled()
    parked.handle.cancel()
    assert parked.handle.cancelled() and parked_child.handle.cancelled()


def test_review_loop():
    example = load_example()
    example.test_review_loop()
    result = (
        example.review_round()
        .run(input=example.PR(repo="acme/api", number=42, head_sha="a1"))
        .result(timeout=5)
    )
    assert result.name == "review_done"
    assert isinstance(result.output, example.ReviewReport)
    registry = WorkflowRegistry()
    registry.scan([str(EXAMPLE)])
    info = next(info for info in registry.list_workflows() if info.name == "pr_lifecycle")
    captured = json.loads(info.machine_spec_json)
    assert captured == json.loads(GOLDEN.read_text())
    # Reconciliation needs each held node's own schema, not the work's result.
    work = captured["work_graphs"]["amend_round"]
    for node_id, policy in work["node_policies"].items():
        if policy["on_uncertain"] == "hold":
            assert work["node_output_schemas"][node_id] == (
                example.amend_round().nodes[node_id].node.step_interface.step_output.json_schema
            )
    # A builder is traced once and discovery never executes its async work.
    assert example.pr_lifecycle() is example.pr_lifecycle()
    keyed_graph = example.keyed_notification()
    assert {
        "key_fields": list(keyed_graph.key_fields),
        "input_schema": keyed_graph.input_type.model_json_schema(),
        "node_types": {
            name: ref.node.node_type.value for name, ref in keyed_graph.nodes.items()
        },
    } == json.loads((GOLDEN.parent / "keyed_notification.workflow.json").read_text())
    router_graph = example.lifecycle_router()
    router_topology = {
        "graph": dict(router_graph.graph),
        "node_types": {
            name: ref.node.node_type.value for name, ref in router_graph.nodes.items()
        },
        "node_runs": {name: spec.model_dump() for name, spec in router_graph.node_runs.items()},
        "node_machines": {
            name: spec.model_dump() for name, spec in router_graph.node_machines.items()
        },
    }
    assert router_topology == json.loads(
        (GOLDEN.parent / "pr_lifecycle.router.json").read_text()
    )
    routed = router_graph.test(
        example.Delivery(
            repo="acme/api", number=46, head_sha="a1", action="opened", delivery_id="d46"
        )
    )
    assert routed.handle.result(timeout=1)[0].created
    assert routed.handle.result(timeout=1)[1] is None
    assert example.pr_lifecycle.key(example.PR(repo="acme/api", number=42, head_sha="a1")) == (
        "acme/api",
        42,
    )
    timed = example.pr_lifecycle.test(example.PR(repo="acme/api", number=43, head_sha="a1"))
    assert timed.state == "ready_to_merge"
    timed.advance_time(timedelta(days=30))
    assert timed.state == "closed"
    assert timed.history[-2].source == "timer"

    # Router work stays ordinary graph work; machine calls are host-owned nodes.
    @ava.step
    def request() -> example.PR:
        return example.PR(repo="acme/api", number=44, head_sha="a1")

    @ava.step
    def instance_key(started: ava.RunStart) -> str:
        return started.run_id

    @ava.step
    def event_name() -> str:
        return "merged"

    @ava.workflow
    def router():
        value = request()
        started = ava.start_run(example.pr_lifecycle, value)
        # Existing key validates identity only and ignores invalid replacement input.
        again = ava.start_run(
            example.pr_lifecycle, {"repo": "acme/api", "number": 44, "head_sha": 123}
        )
        started >> again
        key = instance_key(again)
        receipt = example.pr_lifecycle.send(key, event_name())
        return started, again, receipt

    graph = router()
    assert {spec.op for spec in graph.node_machines.values()} == {"send"}
    assert len(graph.node_runs) == 2
    from runtime.operator.registry import workflow_to_info

    info = workflow_to_info(graph, __file__)
    assert info.node_machines == graph.node_machines
    assert info.node_runs == graph.node_runs
    with pytest.raises(RuntimeError, match="MachineHost"):
        graph.run()
    with pytest.raises(TypeError, match="ava run"):
        ava.start_run(
            example.pr_lifecycle, example.PR(repo="acme/api", number=44, head_sha="a1")
        )
    with pytest.raises(TypeError, match="host="):
        example.pr_lifecycle.send(("acme/api", 44), "merged")

    run = graph.test()
    started, again, receipt = run.handle.result(timeout=1)
    assert started.created and not again.created and started.run_id == again.run_id
    assert receipt.status == "accepted" and not receipt.duplicate
    instance = next(iter(run.host.instances.values()))
    assert instance.state == "closed" and instance.handle.done()
    assert [item.event for item in instance.history if item.source == "external"] == ["merged"]
    send_id = next(name for name, spec in graph.node_machines.items() if spec.op == "send")
    step_key = ava.RunContext(
        run_id=run.handle.run_id,
        workflow_name=graph.name,
        node_id=send_id,
    ).step_key
    assert next(iter(run.host.receipts))[-1] == step_key

    async def replay_and_explicit_host():
        replay = await example.pr_lifecycle.send(
            ("acme/api", 44),
            "merged",
            idempotency_key=step_key,
            host=run.host,
        )
        assert replay.receipt_id == receipt.receipt_id and replay.duplicate
        assert replay.accepted_at == receipt.accepted_at
        from avalanche.local_waits import WaitRefusalError

        with pytest.raises(WaitRefusalError, match="conflict"):
            await example.pr_lifecycle.send(
                ("acme/api", 44),
                "merged",
                {"changed": True},
                idempotency_key=step_key,
                host=run.host,
            )
        with pytest.raises(WaitRefusalError, match="run_closed"):
            await example.pr_lifecycle.send(
                ("acme/api", 44),
                "merged",
                idempotency_key="new",
                host=run.host,
            )
        with pytest.raises(TypeError, match="host"):
            ava.start_run(
                example.pr_lifecycle,
                example.PR(repo="acme/api", number=44, head_sha="a1"),
                host=run.host,
            )
        with pytest.raises(ValueError, match="idempotency_key"):
            example.pr_lifecycle.send(("acme/api", 44), "merged", host=run.host)
        async_run = await graph.test_async()
        assert async_run.handle.result(timeout=1)[2].status == "accepted"

    asyncio.run(replay_and_explicit_host())

    class FlowInput(ava.BaseInput):
        id: int
        body: str

    @ava.step
    def keyed_result(input: FlowInput) -> str:
        return input.body

    @ava.workflow(input=FlowInput, key=("id",))
    def keyed_child():
        return keyed_result()

    @ava.workflow
    def keyed_router():
        first = ava.start_run(keyed_child, FlowInput(id=1, body="first"))
        again = ava.start_run(keyed_child, {"id": "1", "body": 999})
        second = ava.start_run(keyed_child, FlowInput(id=2, body="second"))
        first >> again >> second
        return first, again, second

    keyed = keyed_router().test()
    first, again, second = keyed.handle.result(timeout=1)
    assert first.created and not again.created and second.created
    assert first.run_id == again.run_id and second.run_id != first.run_id
    assert first.key == [1] and second.key == [2]
    assert [run.handle.result(timeout=1) for run in keyed.host.flow_runs] == ["first", "second"]
    assert keyed_child().key({"id": "1"}) == (1,)
    with pytest.raises(RuntimeError, match="scheduler host"):
        keyed_child().run(input=FlowInput(id=1, body="first"))

    class RouteInput(ava.BaseInput):
        start: bool

    @ava.step
    def should_start(input: RouteInput) -> bool:
        return input.start

    @ava.step
    def should_send(input: RouteInput) -> bool:
        return not input.start

    @ava.step
    def flow_target() -> str:
        return "child_flow"

    @ava.step
    def child_result() -> int:
        return 42

    @ava.workflow
    def child_flow():
        return child_result()

    @ava.workflow(input=RouteInput)
    def conditional_router():
        seeded = ava.start_run(
            example.pr_lifecycle, example.PR(repo="acme/api", number=45, head_sha="a1")
        )
        started = ava.start_run(
            example.pr_lifecycle, {"repo": "acme/api", "number": 45}, when=should_start()
        )
        sent = example.pr_lifecycle.send(("acme/api", 45), "merged", when=should_send())
        # Skipped operations do not validate otherwise invalid arguments or call the host.
        skipped = ava.start_run("missing", {"invalid": True}, when=False)
        skipped_send = example.pr_lifecycle.send((), "", when=False)
        seeded >> started >> sent >> skipped >> skipped_send
        child = ava.start_run(flow_target())
        skipped_send >> child
        return started, sent, skipped, skipped_send, child

    for start in (True, False):
        conditional = conditional_router().test(RouteInput(start=start), targets=(child_flow,))
        started, sent, skipped, skipped_send, child = conditional.handle.result(timeout=1)
        assert (started is not None) == start
        assert (sent is None) == start
        assert skipped is None and skipped_send is None
        assert child.created and child.key is None
        assert conditional.host.flow_runs[0].handle.result(timeout=1) == 42
        assert len(conditional.host.instances) == 1
        assert next(iter(conditional.host.instances.values())).state == (
            "ready_to_merge" if start else "closed"
        )

    # The driver answers mapped decisions, skips and flow events as run() does.
    from avalanche.local_waits import WaitRefusalError

    class Verdict(ava.Event):
        kind: Literal["approve", "reject"]

    class Signed(BaseModel):
        envelope_id: str

    @ava.step
    def documents() -> list[str]:
        return ["a", "b"]

    @ava.step
    def nothing_to_send(log=ava.Logger()) -> str:
        log.info("no envelope to send")
        ava.skip("no envelope to send")

    @ava.step
    def after_skip(envelope: str) -> str:
        return f"sent {envelope}"

    @ava.step
    def tally(verdicts: list[Verdict], signed: Signed, sent: str | None) -> str:
        return f"{[v.kind for v in verdicts]} {signed.envelope_id} {sent}"

    @ava.workflow
    def review_and_sign():
        verdicts = ava.decision.map(
            Verdict,
            documents(),
            prompt="Approve the document?",
            timeout=timedelta(hours=1),
            on_timeout=Verdict(kind="reject"),
            slug="verdict",
        )
        signed = ava.wait_for_event(Signed, key="signed", timeout=None)
        skipped = nothing_to_send()
        return tally(verdicts, signed, skipped), after_skip(skipped)

    def items_waiting(handle) -> bool:
        # run() expands the mapped decision on its own thread: wait for both items.
        def ready():
            cards = handle.waits.snapshot()
            items = [card for card in cards if card["kind"] == "decision"]
            return sum("[" in card["node_id"] for card in items) == 2

        with handle.waits.condition:
            return handle.waits.condition.wait_for(ready, timeout=5)

    expected = ("['approve', 'reject'] e1 None", None)
    driver = review_and_sign().test()
    assert driver.decide("verdict[0]", {"kind": "approve"}, reason="ok").reason == "ok"
    assert driver.send("signed", {"envelope_id": "e1"}).reason == ""
    driver.decide("verdict[1]", Verdict(kind="reject"), reason="no")
    assert driver.handle.result(timeout=1) == expected
    handle = review_and_sign().run()
    assert items_waiting(handle)
    handle.decide("verdict[0]", {"kind": "approve"}, idempotency_key="d0", reason="ok")
    handle.send_event("signed", {"envelope_id": "e1"}, idempotency_key="e1")
    handle.decide("verdict[1]", {"kind": "reject"}, idempotency_key="d1", reason="no")
    assert handle.result(timeout=5) == expected

    # A mapped decision's timeout gives every item its on_timeout answer, in a list.
    timed_out = ("['reject', 'reject'] e2 None", None)
    driver = review_and_sign().test()
    driver.send("signed", {"envelope_id": "e2"})
    driver.advance_time(timedelta(hours=2))
    assert driver.handle.result(timeout=1) == timed_out
    handle = review_and_sign().run(events={"signed": {"envelope_id": "e2"}})
    assert items_waiting(handle)
    handle.advance_time(timedelta(hours=2))
    assert handle.result(timeout=5) == timed_out
    with pytest.raises(WaitRefusalError, match="unknown_key"):
        review_and_sign().test().send("unsigned", {"envelope_id": "e3"})
    # Called as a plain function, a step's default logger logs.
    with pytest.raises(ava.StepSkipped, match="no envelope"):
        nothing_to_send.fn()


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ('a = ava.state(work); a.on("go") >> a', "exactly one initial"),
        (
            "a = ava.state(work, initial=True); b = ava.state(work, initial=True)",
            "exactly one initial",
        ),
        ('a = ava.state(work, initial=True, final=True); a.on("go") >> a', "final state"),
        ('a = ava.state(work, initial=True); a.on("go") >> "missing"', "unknown target state"),
        (
            'a = ava.state(work, initial=True); b = ava.state(emitter); a.on("done") >> b',
            "not declared",
        ),
        ("a = ava.state(too_big, initial=True)", "64 nodes"),
        ("a = ava.state(bad_workflow, initial=True)", "workflow emits"),
    ],
)
def test_machine_discovery_rejects_invalid_state_entry(tmp_path, body, error):
    fixture = tmp_path / "flow.py"
    fixture.write_text(
        """import avalanche as ava
@ava.step
async def work() -> None:
    pass
@ava.step(emits=("done",))
async def emitter() -> ava.Event[int]:
    raise AssertionError("discovery executed work")
@ava.workflow
def too_big():
    for _ in range(65):
        work()
@ava.workflow(emits=("other",))
def bad_workflow():
    return emitter()
@ava.machine(input=Input, key=("id",))
def invalid():
    BODY
""".replace("@ava.machine", "class Input(ava.BaseInput):\n    id: int\n@ava.machine").replace(
            "BODY", body
        )
    )
    registry = WorkflowRegistry()
    registry.scan([str(fixture)])
    with pytest.raises(WorkflowDiscoveryError, match=error):
        raise_for_discovery_diagnostics(tuple(registry.list_diagnostics()))


@pytest.mark.asyncio
async def test_machine_run_control_early_events_payloads_and_defer(tmp_path):
    class Input(ava.BaseInput):
        id: int

    class Amended(BaseModel):
        sha: str
        file: ava.File | None = None
        tree: ava.Directory | None = None

    entered, release = asyncio.Event(), asyncio.Event()
    received: list[str] = []
    from avalanche.references import local_directory

    (tmp_path / "payload.txt").write_text("retained event bytes")
    tree = local_directory(tmp_path)
    file = ava.File.from_path(tree.path / "payload.txt", directory=tree)

    effects: set[str] = set()

    @ava.step
    async def idle(context: ava.RunContext) -> None:
        # A recipient dedupes retry identities but must not collapse distinct state entries.
        effects.add(context.step_key)

    @ava.step
    async def amend_work() -> None:
        entered.set()
        await release.wait()

    @ava.step
    async def close_work(payload: Amended) -> None:
        received.append(payload.sha)
        if payload.sha == "routed":
            assert payload.file.read_bytes() == b"retained event bytes"
            assert (payload.tree.path / "payload.txt").read_text() == "retained event bytes"

    @ava.machine(input=Input, key=("id",))
    def lifecycle():
        review = ava.state(idle, initial=True, defer=["deferred"])
        amend = ava.state(amend_work, defer=["deferred"])
        ready = ava.state(idle)
        closed = ava.state(close_work, final=True)
        review.on("start") >> amend
        amend.on("amended", payload=Amended) >> ready
        ready.on("deferred", payload=Amended) >> closed
        amend.after(timedelta(seconds=5)) >> closed

    m = await lifecycle.test_async(Input(id=1))
    assert (await m.asend("amended", Amended(sha="ignored"))).reason == "ignored"
    with pytest.raises(ValidationError):
        await m.asend("deferred", {"sha": 123})
    assert (await m.asend("deferred", Amended(sha="queued"))).reason == "accepted"
    drive = asyncio.create_task(m.asend("start"))
    await entered.wait()
    with pytest.raises(ValidationError):
        await m.asend("amended", {"sha": 123})
    assert (await m.asend("amended", Amended(sha="first"))).reason == "accepted"
    assert (await m.asend("amended", Amended(sha="stale"))).reason == "accepted"
    assert m.state == "amend"  # accepted early, but work has not completed
    release.set()
    await drive
    assert m.state == "closed"
    assert received == ["queued"]
    assert len(effects) == 2
    assert [(f.kind, f.event) for f in m.waits.facts] == [
        ("event_ignored", "amended"),
        ("event_dropped", "amended"),
    ]
    assert isinstance(m.handle.waits, MachineWaits)
    assert m.handle.done()
    # Exited amend's timer is cancelled; advancing it cannot add history.
    history = list(m.history)
    await m.aadvance_time(timedelta(seconds=5))
    assert m.history == history

    @ava.step
    def routed_payload() -> Amended:
        return Amended(sha="routed", file=file, tree=tree)

    @ava.step
    def routed_event() -> str:
        return "deferred"

    @ava.step
    def delivery_id() -> str:
        return "delivery-2"

    @ava.workflow
    def payload_router():
        started = ava.start_run(lifecycle, Input(id=2))
        buffered = lifecycle.send(
            (2,),
            routed_event(),
            routed_payload(),
            idempotency_key=delivery_id(),
        )
        started >> buffered
        start_event = lifecycle.send((2,), "start")
        buffered >> start_event
        amended = lifecycle.send((2,), "amended", Amended(sha="advance"))
        start_event >> amended
        return amended

    routed = await payload_router().test_async()
    assert routed.handle.result(timeout=1).status == "accepted"
    routed_instance = next(iter(routed.host.instances.values()))
    assert routed_instance.state == "closed"
    assert received == ["queued", "routed"]
    assert len(effects) == 4
    assert any(address[-1] == "delivery-2" for address in routed.host.receipts)

    # The test host binds one persistent local folder across all state entries and
    # passes the same File into the child started by the final state entry.
    spec = importlib.util.spec_from_file_location(
        "artifact_machine_fixture", SDK / "test" / "fixtures" / "local_machine.py"
    )
    fixture = importlib.util.module_from_spec(spec)
    sys.modules["artifact_machine_fixture"] = fixture  # as `import` does; see load_example
    spec.loader.exec_module(fixture)
    source = tmp_path / "portable"
    source.mkdir()
    (source / "data.txt").write_text("captured")
    ticket = fixture.ArtifactTicket(
        ticket=90,
        journal=str(tmp_path / "entries"),
        document=file,
        directory=ava.Directory.from_path(source),
    )
    instance = await fixture.artifact_approval.test_async(ticket)
    identity = instance.handle.run_id
    delivery_directory = local_directory(source)
    await instance.asend(
        "artifacts", fixture.ArtifactDelivery(document=file, directory=delivery_directory)
    )
    assert instance.input.directory.path != source
    await instance.asend("approved")
    assert instance.handle.run_id == identity and instance.handle.done()
    assert instance.host.flow_runs[0].handle.result().model_dump() == {
        "text": "retained event bytes:capturedxxx",
        "counts": [1, 2, 3],
    }
    assert (instance.input.directory.path / "data.txt").read_text() == "capturedxxxx"
    assert (delivery_directory.path / "data.txt").read_text() == "captured"
    assert instance.host.flow_runs[0].input.document.ref == file.ref


def test_machine_state_entry_reconciliation_reuses_local_waits():
    class Input(ava.BaseInput):
        id: int

    class Result(BaseModel):
        message: str

    calls: list[str] = []

    @ava.step(on_uncertain="hold", emits=("done",))
    async def uncertain() -> ava.Event[Result]:
        calls.append("effect")
        raise ava.OutcomeUnknownError("reply lost")

    @ava.step
    async def finish(result: Result) -> None:
        assert result.message == "verified"

    @ava.workflow(output=Result, emits=("done",))
    def work():
        return uncertain()

    @ava.machine(input=Input, key=("id",))
    def reconciled():
        waiting = ava.state(work, initial=True)
        closed = ava.state(finish, final=True)
        waiting.on("done") >> closed

    m = reconciled.test(Input(id=1))
    assert m.state == "waiting"
    assert not m.handle.done()
    assert calls == ["effect"]
    m.decide(
        "uncertain",
        {
            "kind": "done",
            "output": {
                "name": "done",
                "output": {"message": "verified"},
            },
        },
        reason="checked the external effect",
    )
    assert m.state == "closed"
    assert m.handle.done()
    assert calls == ["effect"]

    child_keys: set[str] = set()

    @ava.step(on_uncertain="hold")
    async def mapped(value: int, context: ava.RunContext) -> int:
        child_keys.add(context.step_key)
        calls.append(f"mapped:{value}")
        if value == 1:
            raise ava.OutcomeUnknownError("reply lost")
        return value * 10

    @ava.workflow
    def mapped_work():
        return mapped.map([1, 2], max_items=2)

    @ava.machine(input=Input, key=("id",))
    def mapped_machine():
        closed = ava.state(mapped_work, initial=True, final=True)
        return closed

    mapped_run = mapped_machine.test(Input(id=2))
    assert not mapped_run.handle.done()
    mapped_run.decide("mapped[0]", {"kind": "done", "output": 10}, reason="verified")
    assert mapped_run.handle.result(timeout=1) == [10, 20]
    assert calls == ["effect", "mapped:1", "mapped:2"]
    assert len(child_keys) == 2

    # A decision state runs no work: its card waits on the same local waits, the
    # answer chooses the way out, and the next entry's first steps receive the
    # data the state carried, then the answer.

    class Order(BaseModel):
        round: int

    class PlanReview(ava.Event):
        verdict: Literal["approve", "request changes"]
        feedback: str = ""

    planned: list[tuple[Order | None, PlanReview | None]] = []

    @ava.step(emits=("planned",))
    async def plan_work(
        previous: Order | None = None, review: PlanReview | None = None
    ) -> ava.Event[Order]:
        planned.append((previous, review))
        return ava.event("planned", Order(round=previous.round + 1 if previous else 1))

    @ava.step
    async def build_work(order: Order, review: PlanReview) -> str:
        return f"{order.round}:{review.verdict}:{review.feedback}"

    late = PlanReview(verdict="request changes", feedback="No answer in 3 days.")

    def gated_machine(**decision):
        @ava.machine(input=Input, key=("id",))
        def gated():
            plan = ava.state(plan_work, initial=True)
            approve_plan = ava.decision(
                PlanReview, prompt="Approve this plan?", **decision
            )
            build = ava.state(build_work, final=True)
            dropped = ava.state(final=True)
            plan.on("planned") >> approve_plan
            approve_plan.on("approve") >> build
            approve_plan.on("request changes") >> plan
            approve_plan.on("withdrawn") >> dropped

        return gated

    gated = gated_machine(timeout=timedelta(days=3), on_timeout=late)
    gate = gated.test(Input(id=3))

    def card() -> dict:
        (shown,) = gate.waits.snapshot()
        return shown

    assert gate.state == "approve_plan" and not gate.handle.done()
    assert planned == [(None, None)]
    assert (card()["node_id"], card()["kind"], card()["state"]) == (
        "approve_plan",
        "decision",
        "waiting",
    )
    # With no show=, the card shows the data the state carries.
    assert card()["show"] == {"round": 1}
    assert card()["remaining_seconds"] == timedelta(days=3).total_seconds()
    # An answer is given only by deciding: an event named like one is not taken.
    assert gate.send("approve").reason == "ignored"
    assert gate.state == "approve_plan" and card()["state"] == "waiting"
    with pytest.raises(ValidationError):
        gate.decide("approve_plan", {"verdict": "maybe"}, reason="not a verdict")
    assert gate.state == "approve_plan" and card()["state"] == "waiting"
    sent_back = gate.decide(
        "approve_plan", {"verdict": "request changes", "feedback": "smaller"}, reason="too big"
    )
    assert sent_back.reason == "too big"
    # Back through plan, which got the order and the answer, to a new card.
    assert planned[1] == (
        Order(round=1),
        PlanReview(verdict="request changes", feedback="smaller"),
    )
    assert gate.state == "approve_plan" and card()["show"] == {"round": 2}
    # The timeout answers as the system, routed like a person's answer.
    gate.advance_time(timedelta(days=3))
    assert planned[2] == (Order(round=2), late)
    assert gate.state == "approve_plan" and card()["show"] == {"round": 3}
    gate.decide(
        "approve_plan", PlanReview(verdict="approve", feedback="ship it"), reason="good"
    )
    assert gate.handle.result(timeout=1) == "3:approve:ship it"
    assert [(item.state, item.event, item.source) for item in gate.history] == [
        ("plan", "planned", "internal"),
        ("approve_plan", "request changes", "internal"),
        ("plan", "planned", "internal"),
        ("approve_plan", "request changes", "internal"),
        ("plan", "planned", "internal"),
        ("approve_plan", "approve", "internal"),
        ("build", None, None),
    ]
    # An outside event the decision state has a transition for still leaves it.
    withdrawn = gated.test(Input(id=4))
    withdrawn.send("withdrawn")
    assert withdrawn.state == "dropped" and withdrawn.handle.result(timeout=1) is None
    # A decision state that can time out must say what the timeout answers.
    with pytest.raises(ValueError, match="declare on_timeout"):
        gated_machine(timeout=timedelta(days=3)).spec
    # With no timeout it waits until answered.
    patient = gated_machine(timeout=None).test(Input(id=5))
    patient.advance_time(timedelta(days=365))
    assert patient.state == "approve_plan"
    assert patient.waits.snapshot()[0]["remaining_seconds"] is None


def test_machine_discovery_warns_without_executing_work(tmp_path):
    fixture = tmp_path / "warning_flow.py"
    fixture.write_text("""import avalanche as ava
class Input(ava.BaseInput):
    id: int
@ava.step(emits=("unhandled",))
async def work() -> ava.Event[int]:
    raise AssertionError("discovery executed work")
@ava.machine(input=Input, key=("id",), cron="0 * * * *",
             webhook=ava.Webhook(path="/machine"))
def warned():
    waiting = ava.state(work, initial=True)
    waiting.on("external") >> waiting
@ava.workflow(input=Input, key=("id",), emits=("unhandled",))
def keyed_flow():
    return work()
@ava.workflow
def router():
    started = ava.start_run(warned, Input(id=1))
    sent = warned.send((1,), "external")
    started >> sent
    return sent
""")
    registry = WorkflowRegistry(cache_dir=tmp_path / "cache")
    registry.scan([str(fixture)])
    diagnostics = tuple(registry.list_diagnostics())
    assert [d.kind for d in diagnostics] == ["warning"]
    assert "unhandled" in diagnostics[0].message
    raise_for_discovery_diagnostics(diagnostics)
    assert sorted(info.name for info in registry.list_workflows()) == [
        "keyed_flow",
        "router",
        "warned",
    ]
    keyed_info = next(info for info in registry.list_workflows() if info.name == "keyed_flow")
    assert keyed_info.key_fields == ("id",)
    machine_info = next(info for info in registry.list_workflows() if info.name == "warned")
    assert machine_info.cron == "0 * * * *"
    assert machine_info.webhook_path == "/machine"
    router = next(info for info in registry.list_workflows() if info.name == "router")
    assert {name: spec.model_dump() for name, spec in router.node_machines.items()} == {
        "warned_send_1": {"machine": "warned", "op": "send"},
    }
    assert {name: spec.model_dump() for name, spec in router.node_runs.items()} == {
        "start_run_1": {"op": "start"},
    }
    cached = WorkflowRegistry(cache_dir=tmp_path / "cache")
    cached.scan([str(fixture)])
    cached_router = next(info for info in cached.list_workflows() if info.name == "router")
    assert cached_router.node_machines == router.node_machines
    assert cached_router.node_runs == router.node_runs
    cached_keyed = next(info for info in cached.list_workflows() if info.name == "keyed_flow")
    assert cached_keyed.key_fields == keyed_info.key_fields


def test_machine_work_failure_retry_and_undeclared_event():
    class Input(ava.BaseInput):
        id: int

    calls: list[str] = []

    @ava.step(retries=2)
    async def fails() -> None:
        calls.append("attempt")
        raise ValueError("exhausted")

    @ava.machine(input=Input, key=("id",))
    def failed():
        state = ava.state(fails, initial=True)
        state.on("retry") >> state

    with pytest.raises(ExceptionGroup, match="TaskGroup") as failure:
        failed.test(Input(id=1))
    assert isinstance(failure.value.exceptions[0], ValueError)
    assert calls == ["attempt"] * 3
    calls.clear()

    @ava.step(retries=7, emits=("declared",))
    async def bad_event() -> ava.Event[int]:
        calls.append("attempt")
        return ava.event("typo", 1)

    @ava.machine(input=Input, key=("id",))
    def invalid_event():
        state = ava.state(bad_event, initial=True)
        state.on("declared") >> state

    with pytest.raises(ExceptionGroup) as failure:
        invalid_event.test(Input(id=2))
    assert isinstance(failure.value.exceptions[0], ava.NonRetryableError)
    assert calls == ["attempt"]
    calls.clear()

    @ava.workflow(emits=("declared",))
    def ordinary():
        return bad_event()

    handle = ordinary().run()
    assert isinstance(handle.exception(timeout=5), ava.NonRetryableError)
    assert calls == ["attempt"]


def test_frames_between_state_entries_and_agent_steps(tmp_path, monkeypatch):
    """Entry-owned frames cross machine state entries; agent steps pass run-owned frames."""
    pytest.importorskip("polars")
    import hashlib
    import time

    from runtime.operator.models import RunStatus
    from runtime.operator.operator import Operator, RunResultNotReadyError

    journal = tmp_path / "agent.txt"
    monkeypatch.setenv("FRAMES_AGENT_JOURNAL", str(journal))
    fixture = SDK / "test" / "fixtures" / "frames_flows.py"
    op = Operator(
        [str(fixture)],
        watch=False,
        schedule=False,
        webhook_port=0,
        state_db=tmp_path / "state.db",
    )
    lake = tmp_path / "lake"
    rows = 10_000
    scores = [(i % 7) * 2 for i in range(rows)]

    def wait_for(predicate):
        until = time.monotonic() + 90
        while time.monotonic() < until:
            result = predicate()
            if result:
                return result
            assert op.fatal_error is None, op.fatal_error
            time.sleep(0.05)
        raise AssertionError("frames run did not progress")

    def stored(run_id, **where):
        def ready():
            try:
                return json.loads(op._get_run_result_payload(run_id, **where).value_json)
            except RunResultNotReadyError:
                return None

        return wait_for(ready)["value"]

    def frame_ref(value):
        # An event result is a model: its output field holds the frame reference.
        if value["kind"] == "dict":
            value = dict(value["items"])["output"]
        assert value["kind"] == "frame", value
        return value

    def frames_under(prefix):
        return sorted(path.relative_to(lake) for path in prefix.rglob("*") if path.is_file())

    def assert_stored(ref, run_id, entry):
        assert ref["owner"] == {"run": run_id, "entry": entry}
        owner = lake / "runs" / run_id / ("" if entry is None else f"entries/{entry}")
        manifest = owner / ref["manifest"]
        data = manifest.read_bytes()
        assert hashlib.sha256(data).hexdigest() == ref["sha256"]
        assert manifest.name == ref["sha256"][2:] + ".frame.json"
        for chunk in json.loads(data)["chunks"]:
            digest = hashlib.sha256((owner / chunk["key"]).read_bytes()).hexdigest()
            assert digest == chunk["sha256"]

    try:
        run = op.start_run("frames_order", input={"order": 1, "journal": str(journal)})
        loaded = frame_ref(stored(run, entry=1))
        assert_stored(loaded, run, 1)
        assert loaded["rows"] == rows
        scored = frame_ref(stored(run, entry=2))
        assert_stored(scored, run, 2)
        snapshot = frame_ref(stored(run, entry=2, exit=True))
        assert_stored(snapshot, run, 2)
        assert snapshot["rows"] == 10
        # Entry 3 read entry 2's frame chunk by chunk: the exact sum of its scores.
        assert stored(run, entry=3) == {"kind": "scalar", "value": sum(scores)}
        wait_for(lambda: op.get_run(run).status == RunStatus.WAITING)
        op._machine_host.send(run, "peek", {}, "peek-1")
        peeked = frame_ref(stored(run, entry=3, reaction=1))
        assert_stored(peeked, run, 3)
        assert peeked["rows"] == scores.count(12)
        op._machine_host.send(run, "done", {}, "done-1")
        wait_for(lambda: op.get_run(run).status == RunStatus.SUCCESS)
        # The final entry read entry 2's frame whole, handed on as state data.
        assert op.get_run_result(run) == rows
        assert not (lake / "runs" / run / "frames").exists()
        for entry in (1, 2, 3):
            assert frames_under(lake / "runs" / run / "entries" / str(entry))

        flow = op.start_run("frames_agent")
        wait_for(
            lambda: (
                op.get_run(flow).status
                in {RunStatus.SUCCESS, RunStatus.FAILED, RunStatus.CANCELLED}
            )
        )
        assert op.get_run(flow).status == RunStatus.SUCCESS, op.get_run(flow)
        assert journal.read_text().splitlines() == [f"agent:{rows} rows"]
        [labelled] = [
            node_id for node_id in op.get_run(flow).nodes if node_id.startswith("label")
        ]
        labels = frame_ref(stored(flow, node_id=labelled))
        assert_stored(labels, flow, None)
        assert op.get_run_result(flow) == rows
        assert not (lake / "runs" / flow / "entries").exists()
    finally:
        op.close()
