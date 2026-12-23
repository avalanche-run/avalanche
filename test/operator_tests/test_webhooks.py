"""Real webhook ingress, route ownership, and HTTP rejection boundaries."""

import http.client
import json
import logging
import time
from urllib.parse import urlsplit

import pytest

from runtime.operator import Operator
from runtime.operator.models import RunStatus, TriggerKind, WorkflowDescriptor, WorkflowLocator
from runtime.operator.webhooks import MAX_WEBHOOK_BODY_BYTES, routes_for


def _descriptor(
    *, workflow_id: str = "root/reports/daily.py::shared", path: str | None = None
) -> WorkflowDescriptor:
    return WorkflowDescriptor(
        workflow_id=workflow_id,
        display_name="shared",
        locator=WorkflowLocator("root", "reports/daily.py", "shared"),
        node_ids=(),
        graph=(),
        node_types=(),
        display_names=(),
        webhook_enabled=True,
        webhook_path=path,
    )


def test_default_routes_are_hierarchical_and_collisions_reject_the_catalog():
    route = routes_for((_descriptor(),))
    assert list(route) == ["/webhooks/root/reports/daily/shared"]

    with pytest.raises(ValueError):
        routes_for(
            (
                _descriptor(path="/same"),
                _descriptor(workflow_id="other.py::flow", path="/same"),
            )
        )


def test_webhook_executes_json_input_and_rejects_invalid_or_removed_routes(tmp_path, caplog):
    caplog.set_level(logging.WARNING)  # Another test may have left INFO on.
    workflow_path = tmp_path / "ingress.py"
    workflow_path.write_text(
        """import avalanche as ava

class Input(ava.BaseInput):
    message: str

@ava.source
def capture(payload: Input):
    return payload.message

@ava.workflow(input=Input, webhook=ava.Webhook(path="/ingest"))
def ingress():
    return capture()

@ava.workflow(input=Input, key=("message",), webhook=ava.Webhook(path="/keyed"))
def keyed_ingress():
    return capture()
"""
    )
    operator = Operator(
        [str(workflow_path)],
        schedule=False,
        watch=False,
        webhook_port=0,
        allow_hosts=["Hooks.example"],
        state_db=":memory:",
    )
    try:
        flow = next(item for item in operator.list_workflows() if item.name == "ingress")
        address = urlsplit(flow.webhook_url)
        assert address.hostname == "127.0.0.1"

        def request(
            method,
            body=b"",
            *,
            path="/ingest",
            content_type="application/json",
            length=None,
            host="localhost",
        ):
            connection = http.client.HTTPConnection(address.hostname, address.port, timeout=5)
            try:
                headers = {"Content-Type": content_type, "Host": host}
                if length is not None:
                    headers["Content-Length"] = str(length)
                connection.request(method, path, body=body, headers=headers)
                response = connection.getresponse()
                return response.status, json.loads(response.read())
            finally:
                connection.close()

        status, body = request("POST", b'{"message":"delivered"}', path="/ingest?source=test")
        assert status == 202
        run_id = body["run_id"]
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            run = operator.get_run(run_id)
            if run.status in (RunStatus.SUCCESS, RunStatus.FAILED):
                break
            time.sleep(0.02)
        assert run.status is RunStatus.SUCCESS
        assert operator.get_run_result(run_id) == "delivered"
        assert run.triggered_by is TriggerKind.WEBHOOK

        for method, payload, content_type, length, expected in (
            ("GET", b"", "application/json", None, 405),
            ("POST", b"{}", "text/plain", None, 415),
            ("POST", b"not json", "application/json", None, 400),
            ("POST", b"[]", "application/json", None, 400),
            ("POST", b"", "application/json", MAX_WEBHOOK_BODY_BYTES + 1, 413),
        ):
            status, _ = request(method, payload, content_type=content_type, length=length)
            assert status == expected
        # A body its input model refuses gets the model's reason, keyed or not, and no run.
        for path, payload, reason in (
            ("/ingest", b'{"message":5}', "message: Input should be a valid string"),
            ("/ingest", b'{"message":"x","extra":1}', "extra: Extra inputs are not permitted"),
            ("/keyed", b"{}", "message: Field required"),
            ("/keyed", b'{"message":"x","extra":1}', "extra: Extra inputs are not permitted"),
        ):
            status, body = request("POST", payload, path=path)
            assert status == 400
            assert body["error"] == f"The run's input is invalid: {reason} (Input)"
        assert [run.run_id for run in operator.list_runs(flow.selector)] == [run_id]
        assert operator.list_runs("keyed_ingress") == []

        # Another host name is refused before anything else, unless it was allowed.
        for method in ("POST", "GET"):
            status, body = request(method, b'{"message":"x"}', host="other.example:7434")
            assert status == 403
            assert "--allow-host other.example" in body["error"]
        # The operator's own terminal says it too, once for the name.
        assert [record.getMessage() for record in caplog.records] == [
            "Refused webhook requests for the host name other.example (403). "
            "To allow it, restart with --allow-host other.example"
        ]
        assert [run.run_id for run in operator.list_runs(flow.selector)] == [run_id]
        assert request("POST", b"[]", host="hooks.example")[0] == 400

        operator._webhooks.reconcile({})
        assert request("POST", b'{"message":"removed"}')[0] == 404
        assert [run.run_id for run in operator.list_runs(flow.selector)] == [run_id]
    finally:
        operator.close()
