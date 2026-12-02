"""``ava storage usage``: bytes the local operator's lake holds, from its records.

The count reads the frame index and the table catalog in ``lake/`` beside the
state database, never the lake's folders, so it costs the same whatever the
lake holds and works with or without a running operator.
"""

from __future__ import annotations

import argparse
import sys

from ava_cli.state_commands import _size
from ava_cli.table_commands import (
    TableCommandError,
    _print_json,
    _print_rows,
    _state_database,
)
from runtime.operator.state.cli import add_state_db_argument

STORAGE_HELP = "report the storage the operator's frames and tables use"
STORAGE_DESCRIPTION = (
    "Report the bytes the local operator keeps in lake/ beside the state database: "
    "data frames steps returned, named tables, and their bookkeeping. Computed from "
    "the operator's own records, so it works with or without a running operator. "
    "Run results, saved step outputs and input files are shown by `ava state info`."
)


def add_storage_commands(storage: argparse.ArgumentParser) -> None:
    """Add ``usage`` to the ``ava storage`` parser."""
    commands = storage.add_subparsers(dest="storage_command", metavar="COMMAND", required=True)
    usage = commands.add_parser(
        "usage", help="total bytes, by kind (frames, tables, other) and by table"
    )
    usage.add_argument("--json", action="store_true", help="print JSON")
    add_state_db_argument(usage)
    usage.set_defaults(handler=_run_usage)


def _run_usage(args: argparse.Namespace) -> int:
    from avalanche._frames import LAKE_FOLDER_NAME
    from avalanche._tables import TableError
    from runtime.operator.storage_usage import local_storage_usage

    try:
        lake = _state_database(args.state_db).parent / LAKE_FOLDER_NAME
        usage = local_storage_usage(lake)
    except (TableError, TableCommandError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        _print_json(usage.model_dump(mode="json"))
        return 0
    print(f"Storage in {lake}: {_amount(usage.total)}")
    _print_rows(
        ("KIND", "BYTES", "SIZE", "COUNT"),
        [
            ("frames", str(usage.frames), _size(usage.frames), f"{usage.frame_count} frames"),
            (
                "tables",
                str(usage.table_bytes),
                _size(usage.table_bytes),
                f"{len(usage.tables)} tables",
            ),
            ("other", str(usage.other), _size(usage.other), "catalog and index"),
        ],
        indent="  ",
    )
    if usage.tables:
        print("Tables:")
        _print_rows(
            ("NAME", "VERSION", "FILES", "DATA", "LOG", "TOTAL"),
            [
                (
                    table.name,
                    str(table.versions),
                    str(table.files),
                    _size(table.data_bytes),
                    _size(table.log_bytes + table.definition_bytes),
                    f"{_size(table.bytes)} ({table.bytes} B)",
                )
                for table in usage.tables
            ],
            indent="  ",
        )
    return 0


def _amount(size_bytes: int) -> str:
    return f"{_size(size_bytes)} ({size_bytes} bytes)"
