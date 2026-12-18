"""The name the local operator records on decision and event receipts."""

from __future__ import annotations

import getpass
import subprocess


def operator_identity() -> str:
    """Return git's ``user.email`` for the operator's folder, else the OS account.

    The operator reads it once when it starts. The operator's owner may answer every
    decision of its runs; this name only says who answered on the receipt.
    """
    try:
        completed = subprocess.run(
            ["git", "config", "--get", "user.email"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5.0,
        )
    except (OSError, subprocess.SubprocessError):
        return getpass.getuser()
    email = completed.stdout.strip()
    return email if completed.returncode == 0 and email else getpass.getuser()
