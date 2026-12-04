"""``ava table``: list, show and drop the local operator's named tables.

The commands read the table catalog in ``lake/tables/`` beside the operator's
state database. The catalog is its own SQLite file, so they work whether an
operator is running or not.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from ava_cli.table_retry_commands import add_table_retry_commands
from runtime.operator.state.cli import add_state_db_argument
from runtime.operator.state.store import MEMORY

if TYPE_CHECKING:
    import polars as pl
    from pydantic import JsonValue

    from avalanche._tables import CommitRecord, LocalTableCatalog, TableHold, TableInfo

TABLE_HELP = "list, show, drop and clean up the operator's named tables"
TABLE_DESCRIPTION = (
    "List, show and drop the named tables runs write on the local operator. The table "
    "catalog sits in lake/tables/ beside the state database and is read directly, so "
    "these commands work with or without a running operator."
)
DEFAULT_PREVIEW_ROWS = 10


class TableCommandError(Exception):
    """A table command cannot run: no state database, or a missing optional package."""


def add_table_commands(table: argparse.ArgumentParser) -> None:
    """Add ``ls``, ``show`` and ``drop`` to the ``ava table`` parser."""
    commands = table.add_subparsers(dest="table_command", metavar="COMMAND", required=True)

    ls = commands.add_parser("ls", help="list tables with their latest version, rows and bytes")
    ls.set_defaults(handler=_run_ls)

    show = commands.add_parser(
        "show", help="show a table's schema, versions, commit records and first rows"
    )
    show.add_argument("name", metavar="NAME", help="table name, such as exports.events")
    show.add_argument(
        "--version",
        type=_whole_number("version"),
        metavar="N",
        help="show this version's commit record and first rows (default: latest)",
    )
    show.add_argument(
        "--rows",
        type=_whole_number("number of rows"),
        default=DEFAULT_PREVIEW_ROWS,
        metavar="K",
        help=f"how many first rows to show (default: {DEFAULT_PREVIEW_ROWS}; 0 shows none)",
    )
    show.set_defaults(handler=_run_show)

    drop = commands.add_parser(
        "drop",
        help="delete a table's versions and files; refused while a run holds a version",
    )
    drop.add_argument("name", metavar="NAME", help="table name, such as exports.events")
    drop.add_argument(
        "--force",
        action="store_true",
        help=(
            "release the holds of the runs that read the table and drop it anyway; a "
            "later rerun of those runs that reads it fails"
        ),
    )
    drop.set_defaults(handler=_run_drop)

    cleanup = commands.add_parser(
        "cleanup",
        help="delete replaced table files kept 7 days that no held version lists",
    )
    cleanup.add_argument(
        "--now",
        type=_utc_instant,
        metavar="ISO",
        help=(
            "dev loop only: sweep as if it were this UTC time (such as "
            "2026-12-10T00:00:00Z), to fast-forward the 7-day wait"
        ),
    )
    cleanup.set_defaults(handler=_run_cleanup)

    add_table_retry_commands(commands)

    for command in (ls, show, drop, cleanup):
        command.add_argument("--json", action="store_true", help="print JSON")
        add_state_db_argument(command)

    reset = commands.add_parser(
        "reset",
        help="reset a streaming table to an input version; refused while a refresh runs",
        description=(
            "Count every input commit up to N as done and the ones above N as pending, "
            "so the next refresh reprocesses them. Output rows already written from "
            "inputs above N stay (streaming tables are append-only), so they may appear "
            "twice. Needs the running operator."
        ),
    )
    reset.add_argument("name", metavar="NAME", help="streaming table name")
    reset.add_argument(
        "--input-version", type=_whole_number("input version"), required=True, metavar="N"
    )
    reset.add_argument("--connect", default="localhost:7433", metavar="HOST:PORT")
    reset.set_defaults(handler=_run_reset)


def _run_reset(args: argparse.Namespace) -> int:
    import grpc

    from runtime.operator.proto import operator_pb2 as pb
    from runtime.operator.proto import operator_pb2_grpc as pb_grpc

    request = pb.ResetPositionRequest(table=args.name, input_version=args.input_version)
    try:
        with grpc.insecure_channel(args.connect) as channel:
            answer = pb_grpc.OperatorServiceV2Stub(channel).ResetPosition(request, timeout=30)
    except grpc.RpcError as exc:
        print(f"ava table reset: {exc.details()}", file=sys.stderr)
        return 1
    print(
        f"reset {args.name} to input version {args.input_version} (version "
        f"{answer.version}); the next refresh reprocesses the input commits above it"
    )
    return 0


def _run_ls(args: argparse.Namespace) -> int:
    def ls(catalog: LocalTableCatalog) -> int:
        tables = catalog.tables()
        if args.json:
            _print_json({"tables": [table.model_dump(mode="json") for table in tables]})
            return 0
        if not tables:
            print("No tables.")
            return 0
        _print_rows(
            ("NAME", "VERSION", "ROWS", "BYTES", "FILES", "HOLDS", "UPDATED"),
            [
                (
                    table.name,
                    str(table.latest_version),
                    str(table.rows),
                    str(table.bytes),
                    str(table.files),
                    str(table.holds),
                    _timestamp(table.updated_at),
                )
                for table in tables
            ],
        )
        return 0

    return _with_catalog(args, ls)


def _run_show(args: argparse.Namespace) -> int:
    def show(catalog: LocalTableCatalog) -> int:
        info = catalog.table(args.name)
        version = info.latest_version if args.version is None else args.version
        selected = None if version == 0 else catalog.commit(args.name, version)
        versions = catalog.commits(args.name)
        holds = catalog.holds(args.name)
        preview = _first_rows(catalog, args.name, version, args.rows)
        if args.json:
            _print_json(
                {
                    "table": info.model_dump(mode="json"),
                    "holds": [hold.model_dump(mode="json") for hold in holds],
                    "versions": [record.model_dump(mode="json") for record in versions],
                    "version": version,
                    "commit": None if selected is None else selected.model_dump(mode="json"),
                    "first_rows": None if preview is None else json.loads(preview.write_json()),
                }
            )
            return 0
        _print_table(info)
        _print_holds(holds)
        _print_versions(versions)
        if selected is not None:
            print(f"Commit record of version {version}:")
            print(json.dumps(selected.model_dump(mode="json"), indent=2, sort_keys=True))
        if preview is not None:
            print(f"First {_plural(preview.height, 'row')} at version {version}:")
            print(preview)
        return 0

    return _with_catalog(args, show)


def _run_drop(args: argparse.Namespace) -> int:
    def drop(catalog: LocalTableCatalog) -> int:
        dropped = catalog.drop(args.name, force=args.force)
        if args.json:
            _print_json(dropped.model_dump(mode="json"))
            return 0
        print(
            f"Dropped table {dropped.name} ({dropped.table_id}): "
            f"{_plural(dropped.versions, 'version')}, {_plural(dropped.files, 'file')}, "
            f"{_plural(dropped.bytes, 'byte')} freed; "
            f"released {_plural(dropped.released_holds, 'hold')}."
        )
        return 0

    return _with_catalog(args, drop)


def _run_cleanup(args: argparse.Namespace) -> int:
    def cleanup(catalog: LocalTableCatalog) -> int:
        from avalanche._tables._models import utc_now

        cleaned = catalog.cleanup(utc_now() if args.now is None else args.now)
        if args.json:
            _print_json(cleaned.model_dump(mode="json"))
            return 0
        print(
            f"Deleted {_plural(cleaned.files, 'replaced file')} "
            f"({_plural(cleaned.bytes, 'byte')}); "
            f"kept {_plural(cleaned.held, 'past-due file')} a held version lists."
        )
        return 0

    return _with_catalog(args, cleanup)


def _utc_instant(value: str) -> datetime:
    try:
        instant = datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{value!r} is not an ISO 8601 time") from exc
    if instant.tzinfo is None:
        raise argparse.ArgumentTypeError(f"{value!r} needs a time zone, such as Z")
    return instant


def _with_catalog(args: argparse.Namespace, command: Callable[[LocalTableCatalog], int]) -> int:
    from avalanche._tables import LocalTableCatalog, TableError, TableHeldError

    try:
        catalog = LocalTableCatalog.beside_state_db(_state_database(args.state_db))
        return command(catalog)
    except TableHeldError as exc:
        print(
            f"error: {exc}\nHeld by: {', '.join(exc.holders)}\n"
            "Deleting those runs (`ava state delete RUN_ID...`) releases their holds; "
            "--force releases them and drops the table now.",
            file=sys.stderr,
        )
        return 1
    except (TableError, TableCommandError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _state_database(path: str) -> Path:
    if path == MEMORY:
        raise TableCommandError(
            "ava table needs a database file: a :memory: database and its tables are "
            "private to the operator that opened it."
        )
    database = Path(os.path.expanduser(path)).resolve()
    if not database.is_file():
        raise TableCommandError(
            f"No operator state database at {database}. Pass the --state-db the operator uses."
        )
    return database


def _first_rows(
    catalog: LocalTableCatalog, name: str, version: int, count: int
) -> pl.DataFrame | None:
    """The first ``count`` rows of ``version`` as a polars frame, or None for none."""
    if count == 0:
        return None
    try:
        import polars as pl
    except ImportError as exc:
        raise TableCommandError(
            "Showing rows needs polars: install the dataframes extra "
            "(uv add 'avalanche-ai[dataframes]'), or pass --rows 0."
        ) from exc
    scan = catalog.read(name, version, pl.LazyFrame)
    return scan.head(count).collect()


def _print_table(info: TableInfo) -> None:
    rows = [
        ("Table", f"{info.name} ({info.table_id})"),
        (
            "Latest",
            f"version {info.latest_version}: {_plural(info.rows, 'row')}, "
            f"{_plural(info.files, 'file')}, {_plural(info.bytes, 'byte')}",
        ),
        ("Schema", info.schema_sha256),
        ("Created", _timestamp(info.created_at)),
        ("Updated", _timestamp(info.updated_at)),
    ]
    width = max(len(label) for label, _ in rows) + 1
    for label, value in rows:
        print(f"{label + ':':<{width}} {value}")
    print("Columns:")
    _print_rows(
        ("NAME", "TYPE", "NULLABLE"),
        [
            (column.name, column.type, "yes" if column.nullable else "no")
            for column in info.columns
        ],
        indent="  ",
    )


def _print_holds(holds: Sequence[TableHold]) -> None:
    if not holds:
        print("Holds: none")
        return
    print(f"Holds: {len(holds)}")
    _print_rows(
        ("HOLDER", "VERSION", "PINNED", "FIRST RUN", "HELD AT"),
        [
            (
                hold.holder,
                str(hold.version),
                "yes" if hold.pinned else "no",
                hold.first_run,
                _timestamp(hold.held_at),
            )
            for hold in holds
        ],
        indent="  ",
    )


def _print_versions(versions: Sequence[CommitRecord]) -> None:
    if not versions:
        print("Versions: none committed (version 0 is the empty table)")
        return
    print(f"Versions: {len(versions)}")
    _print_rows(
        ("VERSION", "OP", "ADDED ROWS", "FILES", "WRITER RUN", "STEP", "SEQ", "COMMITTED"),
        [
            (
                str(record.version),
                record.op,
                str(sum(added.rows for added in record.add)),
                str(len(record.add)),
                record.writer.run,
                record.writer.step,
                str(record.writer.seq),
                _timestamp(record.committed_at),
            )
            for record in versions
        ],
        indent="  ",
    )


def _print_rows(
    header: tuple[str, ...], rows: Sequence[tuple[str, ...]], *, indent: str = ""
) -> None:
    widths = [max(len(row[i]) for row in (header, *rows)) for i in range(len(header))]
    for row in (header, *rows):
        cells = [cell.ljust(width) for cell, width in zip(row, widths, strict=True)]
        print(indent + "  ".join(cells).rstrip())


def _print_json(value: JsonValue) -> None:
    print(json.dumps(value, allow_nan=False, separators=(",", ":")))


def _timestamp(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _whole_number(what: str) -> Callable[[str], int]:
    def parse(value: str) -> int:
        try:
            number = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"{value!r} is not a whole number") from exc
        if number < 0:
            raise argparse.ArgumentTypeError(f"the {what} cannot be negative")
        return number

    return parse


def _plural(count: int, singular: str) -> str:
    return f"{count} {singular if count == 1 else singular + 's'}"
