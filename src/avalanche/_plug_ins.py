"""Loading the plug-ins that other distributions register as entry points."""

from __future__ import annotations

import threading
from importlib.metadata import EntryPoint

# Python refuses an import when two threads import modules that need each other, as two
# plug-ins of one distribution can. A factory may itself load another plug-in.
_LOADING = threading.RLock()


def load_plug_in(entry: EntryPoint) -> object:
    """Import a plug-in and call its zero-argument factory, one plug-in at a time."""
    with _LOADING:
        return entry.load()()
