"""``ava dataflow``: list, inspect, refresh, enable and disable data flows on an operator."""

from __future__ import annotations

import argparse
import json
import sys
import time

import grpc

from runtime.operator.proto import operator_pb2 as pb
from runtime.operator.proto import operator_pb2_grpc as pb_grpc

DATAFLOW_HELP = "list, inspect and refresh data flows on a running operator"
DATAFLOW_DESCRIPTION = (
    "A data flow recomputes its tables in one refresh run. Refreshes run one at a "
    "time: a refresh asked for while one runs queues one follow-up. Schedule and "
    "on_commit triggers start disabled; enable turns both on."
)
_TERMINAL = {"succeeded", "failed", "cancelled"}


def add_dataflow_commands(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="dataflow_command", metavar="COMMAND", required=True)
    for name, summary in (
        ("ls", "list data flows: triggers, state, last refresh, follow-up"),
        ("show", "a data flow's tables, inputs, latest versions and last 10 refreshes"),
        ("refresh", "refresh now, or queue the follow-up when a refresh runs"),
        ("enable", "let the schedule and on_commit triggers start refreshes"),
        ("disable", "stop the schedule and on_commit triggers"),
    ):
        command = commands.add_parser(name, help=summary)
        if name != "ls":
            command.add_argument("name", help="data flow name")
        if name == "refresh":
            command.add_argument("--full", action="store_true", help="recompute every table")
            command.add_argument(
                "--force",
                action="store_true",
                help="with --full: reset streaming tables and reprocess every input commit "
                "(agent and vendor calls repeat)",
            )
            command.add_argument("--wait", action="store_true", help="wait until it ends")
        command.add_argument("--json", action="store_true", help="emit JSON")
        command.add_argument("--connect", default="localhost:7433", metavar="HOST:PORT")
        command.set_defaults(handler=_run)


def _info_json(info: pb.DataflowInfoV2) -> dict[str, object]:
    return {
        "name": info.name,
        "schedule": info.schedule or None,
        "on_commit": info.on_commit,
        "enabled": info.enabled,
        "running": info.running_run_id or None,
        "follow_up": info.follow_up,
        "tables": [
            {
                "name": t.name,
                "inputs": list(t.inputs),
                "external_inputs": list(t.external_inputs),
                "latest_version": t.latest_version,
            }
            for t in info.tables
        ],
        "refreshes": [
            {
                "run_id": r.run_id,
                "trigger": r.trigger,
                "status": r.status,
                "full": r.full,
                "cause": f"{r.trigger_table}@{r.trigger_version}" if r.trigger_table else None,
            }
            for r in info.refreshes
        ],
    }


def _find(stub: pb_grpc.OperatorServiceV2Stub, name: str) -> pb.DataflowInfoV2:
    for info in stub.ListDataflows(pb.ListDataflowsRequestV2(), timeout=30).dataflows:
        if name in (info.name, info.workflow_id):
            return info
    raise ValueError(f"no data flow named {name!r}")


def _run(args: argparse.Namespace) -> int:
    try:
        with grpc.insecure_channel(args.connect) as channel:
            stub = pb_grpc.OperatorServiceV2Stub(channel)
            if args.dataflow_command == "ls":
                flows = stub.ListDataflows(pb.ListDataflowsRequestV2(), timeout=30).dataflows
                if args.json:
                    print(json.dumps([_info_json(info) for info in flows]))
                    return 0
                print("NAME\tSCHEDULE\tON_COMMIT\tSTATE\tLAST REFRESH\tFOLLOW-UP")
                for info in flows:
                    state = f"running {info.running_run_id}" if info.running_run_id else "idle"
                    last = info.refreshes[0] if info.refreshes else None
                    print(
                        f"{info.name}\t{info.schedule or '-'}\t{info.on_commit}\t"
                        f"{'enabled' if info.enabled else 'disabled'}, {state}\t"
                        f"{f'{last.run_id} {last.status}' if last else '-'}\t"
                        f"{'queued' if info.follow_up else '-'}"
                    )
            elif args.dataflow_command == "show":
                print(
                    json.dumps(
                        _info_json(_find(stub, args.name)), indent=None if args.json else 2
                    )
                )
            elif args.dataflow_command in ("enable", "disable"):
                info = _find(stub, args.name)
                stub.SetScheduleEnabled(
                    pb.SetScheduleEnabledRequestV2(
                        workflow_selector=info.workflow_id,
                        enabled=args.dataflow_command == "enable",
                    ),
                    timeout=30,
                )
                print(json.dumps(_info_json(_find(stub, args.name))))
            else:
                if args.force and not args.full:
                    raise ValueError("--force only applies with --full")
                request = pb.RefreshDataflowRequestV2(
                    name=args.name, full=args.full, force=args.force
                )
                try:
                    answer = stub.RefreshDataflow(request, timeout=30)
                except grpc.RpcError as exc:
                    if exc.code() != grpc.StatusCode.FAILED_PRECONDITION or not (
                        exc.details().startswith("full_refresh_refused")
                    ):
                        raise
                    print(exc.details(), file=sys.stderr)
                    return 2
                if args.json:
                    print(
                        json.dumps(
                            {
                                "run_id": answer.run_id,
                                "queued_follow_up": answer.queued_follow_up,
                            }
                        )
                    )
                elif answer.queued_follow_up:
                    print(
                        f"refresh {answer.run_id} is running; queued one follow-up refresh "
                        "after it"
                    )
                else:
                    print(f"started refresh {answer.run_id}")
                if args.wait:
                    return _wait(stub, args.name, answer)
        return 0
    except (grpc.RpcError, ValueError, OSError) as exc:
        print(exc.details() if isinstance(exc, grpc.RpcError) else str(exc), file=sys.stderr)
        return 1


def _wait(
    stub: pb_grpc.OperatorServiceV2Stub, name: str, answer: pb.RefreshDataflowResponseV2
) -> int:
    """Wait for the started refresh, or for the queued follow-up after the running one."""
    run_id = answer.run_id
    while True:
        status = stub.GetRunSummary(pb.GetRunSummaryRequestV2(run_id=run_id), timeout=30)
        if status.summary.status in _TERMINAL:
            if not answer.queued_follow_up:
                print(f"refresh {run_id} {status.summary.status}")
                return 0 if status.summary.status == "succeeded" else 1
            # The follow-up is the newest refresh started after the one it waited for.
            newest = _find(stub, name).refreshes
            if newest and newest[0].run_id != run_id:
                answer = pb.RefreshDataflowResponseV2(run_id=newest[0].run_id)
                run_id = answer.run_id
                continue
        time.sleep(0.5)
