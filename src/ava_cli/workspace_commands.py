"""``ava workspaces``: the local operator's workspaces, read from its store.

Works with or without a running operator: the store is ``workspaces/workspaces/``
beside the state database.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from ava_cli.table_commands import TableCommandError, _print_json, _print_rows, _state_database
from runtime.operator.state.cli import add_state_db_argument

WORKSPACES_HELP = "list, create, download and delete workspaces"
WORKSPACES_DESCRIPTION = (
    "Workspaces are versioned folders shared across runs. Step code loads one "
    "with ava.Workspace.load(slug); a successful step that changed it publishes the "
    "next version. These commands read the local operator's store beside its state "
    "database."
)


def _store(args: argparse.Namespace):
    from avalanche.local_workspaces import WORKSPACES_FOLDER, LocalWorkspaceStore
    from runtime.operator.run_directories import WORKSPACE_FOLDER_NAME

    database = _state_database(args.state_db)
    return LocalWorkspaceStore(database.parent / WORKSPACE_FOLDER_NAME / WORKSPACES_FOLDER)


def add_workspace_commands(workspaces: argparse.ArgumentParser) -> None:
    commands = workspaces.add_subparsers(
        dest="workspaces_command", metavar="COMMAND", required=True
    )
    listing = commands.add_parser("list", help="list workspaces and their head version")
    listing.add_argument("--prefix", type=_prefix, help="only names starting with this")
    create = commands.add_parser("create", help="create an empty workspace (version 0)")
    create.add_argument("slug")
    versions = commands.add_parser("versions", help="list a workspace's versions, newest first")
    versions.add_argument("slug")
    files = commands.add_parser("files", help="list the files of a version")
    files.add_argument("slug")
    download = commands.add_parser("download", help="copy a version's files to a folder")
    download.add_argument("slug")
    download.add_argument("--path", help="one file to download (default: every file)")
    download.add_argument("--out", default=".", help="destination folder (default: .)")
    delete = commands.add_parser(
        "delete",
        help="delete a workspace, or every one whose name starts with a prefix",
        description="Shows the workspaces it will delete, with every version and file, "
        "and asks before deleting them. This cannot be undone.",
    )
    chosen = delete.add_mutually_exclusive_group(required=True)
    chosen.add_argument("slug", nargs="?")
    chosen.add_argument("--prefix", type=_prefix, help="delete every name starting with this")
    delete.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    for parser, handler in (
        (listing, _list),
        (create, _create),
        (versions, _versions),
        (files, _files),
        (download, _download),
        (delete, _delete),
    ):
        if parser in (files, download):
            parser.add_argument("--version", type=int, help="version (default: latest)")
        parser.add_argument("--json", action="store_true", help="print JSON")
        add_state_db_argument(parser)
        parser.set_defaults(handler=handler)


def _prefix(value: str) -> str:
    from avalanche.workspace import validate_slug

    try:
        return validate_slug(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"no workspace name starts with {value!r}: names use lowercase letters, "
            "digits, '-' and '_', and start with a letter"
        ) from None


def _run(handler, args: argparse.Namespace) -> int:
    from avalanche.workspace import WorkspaceNotFound

    try:
        return handler(args)
    except (WorkspaceNotFound, TableCommandError, FileExistsError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _version(store, args: argparse.Namespace) -> int:
    return args.version if args.version is not None else store.get(args.slug).head_version


def _list(args: argparse.Namespace) -> int:
    def run(args):
        rows = _store(args).list_workspaces(args.prefix or "")
        if args.json:
            _print_json(
                [
                    {
                        "slug": w.slug,
                        "head_version": w.head_version,
                        "expire_after_seconds": w.expire_after_seconds,
                        "expires_at": w.expires_at,
                    }
                    for w in rows
                ]
            )
        else:
            _print_rows(
                ("SLUG", "HEAD", "CREATED", "EXPIRES"),
                [
                    (w.slug, str(w.head_version), w.created_at, w.expires_at or "-")
                    for w in rows
                ],
            )
        return 0

    return _run(run, args)


def _create(args: argparse.Namespace) -> int:
    def run(args):
        _store(args).create(args.slug, created_by={"kind": "api", "subject": "ava-cli"})
        print(f"created {args.slug} at version 0")
        return 0

    return _run(run, args)


def _delete(args: argparse.Namespace) -> int:
    def run(args):
        store = _store(args)
        found = store.list_workspaces(args.prefix) if args.prefix else [store.get(args.slug)]
        if found and not args.yes:
            count = "1 workspace" if len(found) == 1 else f"{len(found)} workspaces"
            if args.json or not sys.stdin.isatty():
                raise TableCommandError(f"refusing to delete {count} without --yes")
            _print_rows(
                ("SLUG", "HEAD", "CREATED"),
                [(w.slug, str(w.head_version), w.created_at) for w in found],
            )
            answer = input(f"Delete {count} with every version? [y/N] ")
            if answer.strip().lower() not in {"y", "yes"}:
                print("Nothing deleted.")
                return 1
        deleted = store.delete(found)
        if args.json:
            _print_json({"deleted": deleted})
        else:
            print("\n".join(f"deleted {slug}" for slug in deleted) or "No workspaces.")
        return 0

    return _run(run, args)


def _versions(args: argparse.Namespace) -> int:
    def run(args):
        rows = _store(args).versions(args.slug)
        if args.json:
            _print_json(
                [
                    {
                        "version": v.version,
                        "parent_version": v.parent_version,
                        "file_count": v.file_count,
                        "size_bytes": v.size_bytes,
                        "merged": v.merged,
                        "created_at": v.created_at,
                        "created_by": v.created_by,
                    }
                    for v in rows
                ]
            )
        else:
            _print_rows(
                ("VERSION", "PARENT", "FILES", "BYTES", "MERGED", "BY"),
                [
                    (
                        str(v.version),
                        "-" if v.parent_version is None else str(v.parent_version),
                        str(v.file_count),
                        str(v.size_bytes),
                        "yes" if v.merged else "no",
                        " ".join(f"{k}={x}" for k, x in v.created_by.items()),
                    )
                    for v in rows
                ],
            )
        return 0

    return _run(run, args)


def _files(args: argparse.Namespace) -> int:
    def run(args):
        store = _store(args)
        files = store.files(args.slug, _version(store, args))
        if args.json:
            _print_json(
                [
                    {
                        "path": p,
                        "size_bytes": f.size_bytes,
                        "sha256": f.sha256,
                        "executable": f.executable,
                    }
                    for p, f in files.items()
                ]
            )
        else:
            _print_rows(
                ("PATH", "BYTES", "SHA256"),
                [(p, str(f.size_bytes), f.sha256[:12]) for p, f in files.items()],
            )
        return 0

    return _run(run, args)


def _download(args: argparse.Namespace) -> int:
    def run(args):
        store = _store(args)
        version = _version(store, args)
        files = store.files(args.slug, version)
        paths = [args.path] if args.path else list(files)
        out = Path(args.out)
        for path in paths:
            entry, blob = store.file_path(args.slug, version, path)
            target = out / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(blob, target)
            target.chmod(0o755 if entry.executable else 0o644)
        print(f"downloaded {len(paths)} file(s) of {args.slug} v{version} to {out}")
        return 0

    return _run(run, args)
