"""The host names a local HTTP listener answers to."""

from __future__ import annotations

import ipaddress
import logging
import re
import threading
from collections.abc import Iterable, Sequence

logger = logging.getLogger(__name__)

# Enough for every real tunnel; a caller that keeps changing names cannot fill the log.
_MAX_REPORTED_NAMES = 100
_NAME = re.compile(r"[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?(\.[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?)*")


class RequestHosts:
    """Names a loopback listener answers to: loopback ones, and those the person allows."""

    def __init__(self, allowed: Iterable[str] = (), *, requests: str = "requests") -> None:
        """``requests`` says in the operator's log what kind of request was refused."""
        self._allowed = frozenset(map(_allowed_name, allowed))
        self._requests = requests
        self._reported: set[str] = set()
        self._lock = threading.Lock()

    def refusal(self, hosts: Sequence[str]) -> str | None:
        """Why a request with these ``Host`` headers is refused, or None to answer it.

        The first refusal of each valid name is also logged: the person who runs the operator
        does not see the answer a webhook's sender gets.
        """
        name = _name(hosts[0]) if len(hosts) == 1 else None
        if name is not None and (_is_loopback(name) or name in self._allowed):
            return None
        option = "NAME"
        if name is not None and _NAME.fullmatch(name):
            option = name
            self._report(name)
        return (
            "This listener answers requests for localhost only. To use another host name, "
            f"start it with --allow-host {option}."
        )

    @staticmethod
    def name_loopback(hosts: Sequence[str]) -> bool:
        """Whether these ``Host`` headers name this machine itself."""
        name = _name(hosts[0]) if len(hosts) == 1 else None
        return name is not None and _is_loopback(name)

    def _report(self, name: str) -> None:
        with self._lock:
            if name in self._reported or len(self._reported) >= _MAX_REPORTED_NAMES:
                return
            self._reported.add(name)
        logger.warning(
            "Refused %s for the host name %s (403). To allow it, restart with --allow-host %s",
            self._requests,
            name,
            name,
        )


def _allowed_name(value: str) -> str:
    name = value.lower().removesuffix(".")
    if not _NAME.fullmatch(name):
        raise ValueError(
            f"--allow-host takes a host name without a scheme or port, not {value!r}"
        )
    return name


def _name(host: str) -> str | None:
    """The name in a ``Host`` header, without its port."""
    match = re.fullmatch(r"(\[[0-9a-f:.]+\]|[^\[\]:]+)(:[0-9]*)?", host.strip().lower())
    return match[1].removesuffix(".") if match else None


def _is_loopback(name: str) -> bool:
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(name.strip("[]")).is_loopback
    except ValueError:
        return False
