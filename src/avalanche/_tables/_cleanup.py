"""When a replaced table version's data files may be deleted: one rule for every host.

A commit that retires files (Delta Lake ``remove`` actions, written by the
``replace`` op) replaces the versions that list them. A file retired at version
``r`` and added at version ``a`` is listed by versions ``a .. r-1``. The newest
of those, ``r-1``, was replaced when ``r`` committed, so the file stays for
``REPLACED_VERSION_RETENTION`` after that commit, and longer while any held
version falls in ``a .. r-1``. This is Delta Lake's VACUUM with a 7-day
``deletedFileRetentionDuration``, plus holds. Delta readers can still read every
kept version, because a kept version's files are never due.

The rule works from commit records alone: per replacing commit, work grows with
the files it retires and the table's holds, never with the table's other files,
and no data file is listed or read.

Dormant: no host calls it yet. Tables are append-only until the ``replace`` op
exists, so no commit retires a file; each host's cleanup imports this rule then.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta

from ._models import CommitRecord

REPLACED_VERSION_RETENTION = timedelta(days=7)
"""How long a replaced, unheld version's files are kept after it was replaced."""


def retirement_due_at(retirement: CommitRecord) -> datetime:
    """When the files ``retirement`` retires become deletable, unless a hold keeps them."""
    return retirement.committed_at + REPLACED_VERSION_RETENTION


def retired_files_due(
    retirement: CommitRecord,
    added_versions: Mapping[str, int],
    held_versions: Iterable[int],
    now: datetime,
) -> tuple[str, ...]:
    """The keys ``retirement`` retires that may be deleted at ``now``.

    ``added_versions`` maps each retired key to the version that added it (the
    host's own file records); ``held_versions`` are the table's held versions.
    A key is due once ``retirement`` committed ``REPLACED_VERSION_RETENTION``
    ago and no held version lists it. A retired key missing from
    ``added_versions`` raises ``KeyError``: the host's records are incomplete,
    and deleting a file a held version may list is never a safe default.
    """
    if not retirement.retire or now < retirement_due_at(retirement):
        return ()
    held = sorted(set(held_versions))
    due: list[str] = []
    for key in retirement.retire:
        first_listed = added_versions[key]
        nearest = bisect_left(held, first_listed)
        if nearest == len(held) or held[nearest] >= retirement.version:
            due.append(key)
    return tuple(due)
