"""The operator's frame store folder: ``lake/`` beside the state database."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from avalanche._frames import LAKE_FOLDER_NAME


class FrameLake:
    """Owns the folder run workers write frames into.

    A ``:memory:`` database gets a private temporary folder, removed at close,
    like saved step outputs.
    """

    def __init__(self, database: Path | None) -> None:
        if database is None:
            self.root = Path(tempfile.mkdtemp(prefix="avalanche-lake-"))
            self._temporary = True
        else:
            self.root = database.resolve().parent / LAKE_FOLDER_NAME
            self.root.mkdir(mode=0o700, exist_ok=True)
            self._temporary = False

    def close(self) -> None:
        if self._temporary:
            shutil.rmtree(self.root, ignore_errors=True)
