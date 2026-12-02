"""The operator's frame store folder: ``lake/`` beside the state database.

Run workers write frames through :class:`RecordedFrameStore`, which also lists
each stored frame in the frame index ``lake/runs/_frames.db``: the frames'
record, readable while an operator runs (it locks ``state.db``), so storage
usage is summed from it without walking the lake. Deleting a run deletes its
rows; ``ava state clear`` removes the index with ``lake/runs/``.

The index can always be rebuilt from the manifests, so its writes are not
flushed to disk one by one (WAL, ``synchronous=NORMAL``): a machine crash may
lose the newest rows. The operator marks the index open when it starts and
clean, after flushing it, when it stops; starting after a stop that was not
clean rebuilds it from the manifests once.
"""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from avalanche._frames import (
    LAKE_FOLDER_NAME,
    FrameManifest,
    FrameOwner,
    FrameRef,
    LocalFrameStore,
)
from avalanche._usage import frame_objects

FRAME_INDEX_NAME = "_frames.db"
_BUSY_TIMEOUT_MS = 60_000
_SCHEMA = (
    # One row per stored object (manifest or chunk), keyed like the lake.
    """CREATE TABLE IF NOT EXISTS frame_objects (
  prefix TEXT NOT NULL,
  key TEXT NOT NULL,
  run TEXT NOT NULL,
  manifest INTEGER NOT NULL,
  bytes INTEGER NOT NULL,
  PRIMARY KEY (prefix, key)
)""",
    "CREATE INDEX IF NOT EXISTS frame_objects_by_run ON frame_objects (run)",
    "CREATE TABLE IF NOT EXISTS index_state (name TEXT PRIMARY KEY, value TEXT NOT NULL)",
)


class FrameLake:
    """Owns the folder run workers write frames into.

    A ``:memory:`` database gets a private temporary folder, removed at close,
    like saved step outputs. A lake made before the frame index existed has its
    index built once, here.
    """

    def __init__(self, database: Path | None) -> None:
        if database is None:
            self.root = Path(tempfile.mkdtemp(prefix="avalanche-lake-"))
            self._temporary = True
        else:
            self.root = database.resolve().parent / LAKE_FOLDER_NAME
            self.root.mkdir(mode=0o700, exist_ok=True)
            self._temporary = False
            # A new lake gets an empty index marked built, so its first count reads
            # rows only; an older lake's frames are listed once.
            (self.root / "runs").mkdir(mode=0o700, exist_ok=True)
            self._index = FrameIndex(self.root)
            self._index.open_for_operator()

    def close(self) -> None:
        if self._temporary:
            shutil.rmtree(self.root, ignore_errors=True)
        else:
            self._index.close_for_operator()


class FrameIndex:
    """The frame index: every stored frame object, with its owner run and size."""

    def __init__(self, lake_root: Path, *, keep_open: bool = False) -> None:
        """``keep_open``: hold one connection for every call (a run worker's store,
        shared by its threads under a lock), instead of one connection per call."""
        self.runs_root = lake_root / "runs"
        self.path = self.runs_root / FRAME_INDEX_NAME
        self._keep_open = keep_open
        self._held: sqlite3.Connection | None = None
        self._lock = threading.Lock()

    def record(self, owner: FrameOwner, ref: FrameRef, manifest: FrameManifest) -> None:
        """List a frame whose manifest is stored (a retried write is a no-op)."""
        prefix = owner.prefix()
        with self._write() as connection:
            connection.executemany(
                "INSERT OR IGNORE INTO frame_objects (prefix, key, run, manifest, bytes) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (prefix, item.key, owner.run, item.key == ref.manifest, item.bytes)
                    for item in frame_objects(ref.manifest, manifest)
                ],
            )

    def close(self) -> None:
        """Close the held connection, if any."""
        with self._lock:
            if self._held is not None:
                self._held.close()
                self._held = None

    def delete_run(self, run_id: str) -> int:
        """Forget every frame the run owns (its folder was deleted)."""
        if not self.path.exists():
            return 0
        with self._write() as connection:
            return connection.execute(
                "DELETE FROM frame_objects WHERE run = ?", (run_id,)
            ).rowcount

    def totals(self) -> tuple[int, int]:
        """``(frames, bytes)`` over every listed frame."""
        if not self.path.exists():
            return 0, 0
        with self._connection() as connection:
            frames, size = connection.execute(
                "SELECT COALESCE(SUM(manifest), 0), COALESCE(SUM(bytes), 0) FROM frame_objects"
            ).fetchone()
        return frames, size

    def ensure_built(self) -> None:
        """Build the index once from the stored manifests if this lake predates it.

        A one-time upgrade, marked done in the index, so every later count reads
        rows only. Frames written meanwhile are listed by their writers; listing
        them again is a no-op.
        """
        if not self.runs_root.is_dir():
            return
        if self._state("built") is None:
            self._list_manifests()
            self._set_state("built", "1")

    def open_for_operator(self) -> None:
        """At operator start: build or repair the index, then mark it open.

        No run writes frames yet. After a stop that was not clean (a crash,
        which may have lost the newest rows), the rows are rebuilt from the
        manifests: the only other walk of the lake.
        """
        if self._state("built") is None:
            self.ensure_built()
        elif self._state("clean") == "0":
            with self._write() as connection:
                connection.execute("DELETE FROM frame_objects")
            self._list_manifests()
        self._set_state("clean", "0")

    def close_for_operator(self) -> None:
        """At operator stop, after its runs: flush the index to disk and mark it clean."""
        self._set_state("clean", "1")
        with self._connection() as connection:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def _state(self, name: str) -> str | None:
        if not self.path.exists():
            return None
        with self._connection() as connection:
            row = connection.execute(
                "SELECT value FROM index_state WHERE name = ?", (name,)
            ).fetchone()
        return None if row is None else row[0]

    def _set_state(self, name: str, value: str) -> None:
        with self._write() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO index_state (name, value) VALUES (?, ?)", (name, value)
            )

    def _list_manifests(self) -> None:
        """List every stored manifest of the lake (a walk; upgrade and repair only)."""
        for run_folder in sorted(self.runs_root.iterdir()):
            if not run_folder.is_dir():
                continue
            for manifest_path in sorted(run_folder.glob("**/frames/sha256/*/*.frame.json")):
                # runs/{run}/frames/... or runs/{run}/entries/{n}/frames/...
                owner_folder = manifest_path.parents[3]
                owner = FrameOwner(
                    run=run_folder.name,
                    entry=None if owner_folder == run_folder else int(owner_folder.name),
                )
                manifest = FrameManifest.model_validate_json(manifest_path.read_bytes())
                ref = FrameRef.for_manifest(owner, manifest, via="store")
                self.record(owner, ref, manifest)

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            connection.execute("COMMIT")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        if not self._keep_open:
            connection = self._open()
            try:
                yield connection
            finally:
                connection.close()
            return
        with self._lock:
            if self._held is None:
                self._held = self._open()
            yield self._held

    def _open(self) -> sqlite3.Connection:
        self.runs_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        connection = sqlite3.connect(
            self.path,
            timeout=_BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
            check_same_thread=not self._keep_open,
        )
        try:
            connection.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = NORMAL")
            for statement in _SCHEMA:
                connection.execute(statement)
        except BaseException:
            connection.close()
            raise
        return connection


class RecordedFrameStore(LocalFrameStore):
    """The local frame store that also lists each frame in the frame index.

    The manifest is stored first: a write killed before its row exists leaves
    an unlisted frame, like an upload never committed, which usage does not count.
    """

    def __init__(self, lake_root: Path) -> None:
        super().__init__(lake_root)
        self.index = FrameIndex(lake_root, keep_open=True)

    def put_manifest(self, owner: FrameOwner, manifest: FrameManifest) -> FrameRef:
        ref = super().put_manifest(owner, manifest)
        self.index.record(owner, ref, manifest)
        return ref

    def close(self) -> None:
        """Close the index connection; a last close folds its write-ahead log."""
        self.index.close()
