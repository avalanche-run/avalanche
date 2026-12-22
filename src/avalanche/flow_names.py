"""The name a flow answers to on every host.

A workflow function named ``price_orders`` is the flow ``price-orders`` locally and on
Avalanche Cloud. This module imports only the standard library, so a host that cannot
depend on the whole package can carry a copy of it. Keep it that way.
"""

from __future__ import annotations

import re

_NOT_NAME_CHARACTERS = re.compile(r"[^a-z0-9]+")


class FlowNameError(ValueError):
    """A workflow name holds nothing a flow name can be made of."""


def flow_name(workflow_name: str) -> str:
    """Return the flow name of a workflow: lower case, other runs of characters as ``-``."""
    name = _NOT_NAME_CHARACTERS.sub("-", workflow_name.strip().lower()).strip("-")
    if not name:
        raise FlowNameError(f"Workflow name {workflow_name!r} cannot produce a flow name.")
    return name
