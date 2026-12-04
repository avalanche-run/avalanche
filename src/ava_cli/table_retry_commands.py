"""``ava table quarantine ls`` and ``ava table retry``: quarantined streaming-table commits.

An input commit whose unit fails five attempts is quarantined: later refreshes
skip it. ``retry`` releases one, resets its attempt count and starts a refresh at
once, so it needs a running operator (unlike the catalog-reading table commands).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable

import grpc

from runtime.operator.proto import operator_pb2 as pb
from runtime.operator.proto import operator_pb2_grpc as pb_grpc


def add_table_retry_commands(commands: argparse._SubParsersAction) -> None:
    """Add ``quarantine ls`` and ``retry`` to the ``ava table`` subcommands."""
    quarantine = commands.add_parser(
        "quarantine", help="list a streaming table's quarantined input commits"
    )
    actions = quarantine.add_subparsers(dest="quarantine_command", metavar="COMMAND")
    actions.required = True
    ls = actions.add_parser("ls", help="quarantined input commits with their last error")
    ls.add_argument("table", metavar="TABLE", help="streaming table name")
    ls.set_defaults(handler=_run_ls)

    retry = commands.add_parser(
        "retry",
        help="release a quarantined input commit and start a refresh at once",
    )
    retry.add_argument("table", metavar="TABLE", help="streaming table name")
    retry.add_argument("version", metavar="INPUT_VERSION", type=int, help="input version")
    retry.set_defaults(handler=_run_retry)

    for command in (ls, retry):
        command.add_argument("--json", action="store_true", help="print JSON")
        command.add_argument("--connect", default="localhost:7433", metavar="HOST:PORT")


def _run_ls(args: argparse.Namespace) -> int:
    def ls(stub: pb_grpc.OperatorServiceV2Stub) -> None:
        commits = stub.ListQuarantine(pb.ListQuarantineRequestV2(table=args.table), timeout=30)
        rows = [
            {
                "commit_id": c.commit_id,
                "version": c.version,
                "attempts": c.attempts,
                "error": f"{c.error_type}: {c.error_message}" if c.error_type else None,
            }
            for c in commits.commits
        ]
        if args.json:
            print(json.dumps({"table": args.table, "quarantined": rows}))
        elif not rows:
            print(f"No quarantined commits in {args.table}.")
        else:
            print("INPUT COMMIT\tVERSION\tATTEMPTS\tLAST ERROR")
            for row in rows:
                print(
                    f"{row['commit_id']}\t{row['version']}\t{row['attempts']}\t{row['error']}"
                )

    return _call(args, ls)


def _run_retry(args: argparse.Namespace) -> int:
    def retry(stub: pb_grpc.OperatorServiceV2Stub) -> None:
        request = pb.RetryInputCommitRequestV2(table=args.table, version=args.version)
        answer = stub.RetryInputCommit(request, timeout=30)
        if args.json:
            print(
                json.dumps(
                    {
                        "commit_id": answer.commit_id,
                        "run_id": answer.run_id,
                        "queued_follow_up": answer.queued_follow_up,
                    }
                )
            )
        elif answer.queued_follow_up:
            print(f"released {answer.commit_id}; {answer.run_id} runs; follow-up queued")
        else:
            print(f"released {answer.commit_id}; started refresh {answer.run_id}")

    return _call(args, retry)


def _call(
    args: argparse.Namespace, action: Callable[[pb_grpc.OperatorServiceV2Stub], None]
) -> int:
    try:
        with grpc.insecure_channel(args.connect) as channel:
            action(pb_grpc.OperatorServiceV2Stub(channel))
        return 0
    except grpc.RpcError as exc:
        print(exc.details(), file=sys.stderr)
        return 1
