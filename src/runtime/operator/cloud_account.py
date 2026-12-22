"""The operator's slot for a cloud account, filled by an installed plug-in."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from importlib.metadata import entry_points
from pathlib import Path

from avalanche.cloud_account import (
    CLOUD_ACCOUNT_GROUP,
    CloudAccount,
    CloudAccountError,
    CloudAccountRefusedError,
    CloudAccountStatus,
    CloudAccountUnavailableError,
    CloudDeploy,
    CloudDeployment,
    CloudDeployPreview,
    CloudProject,
    CloudSignIn,
)

from .discovery import ConfiguredRoot
from .project_roots import project_for

logger = logging.getLogger(__name__)

_POLL_SECONDS = 0.1


class CloudAccountNotAvailableError(CloudAccountError):
    """No plug-in is installed, so there is no cloud account to use."""

    def __init__(self) -> None:
        super().__init__("The cloud account is not available: no plug-in is installed.")


CLOUD_ACCOUNT_IS_LOCAL = (
    "The cloud account is not available here: the operator has no login, so it is offered "
    "only on the operator's own machine. Start the operator on localhost and open it there."
)


class CloudAccountNotLocalError(CloudAccountError):
    """The call can come from another machine, whose person is not the one signed in."""

    def __init__(self) -> None:
        super().__init__(CLOUD_ACCOUNT_IS_LOCAL)


class UnknownLocalProjectError(CloudAccountError):
    """The operator scans no project with this name."""


class CloudAccountSlot:
    """Loads the plug-in on first use and passes calls to it."""

    def __init__(self) -> None:
        self._account: CloudAccount | None = None
        self._load_lock = threading.Lock()
        # Two link calls at once could create two cloud projects for one folder.
        self._change_lock = threading.Lock()

    def status(self) -> CloudAccountStatus | None:
        """The account's status, or None when no plug-in is installed."""
        try:
            account = self._load()
        except CloudAccountNotAvailableError:
            return None
        return _expect(CloudAccountStatus, account.status)

    def start_sign_in(self) -> CloudSignIn:
        account = self._load()
        with self._change_lock:
            return _expect(CloudSignIn, account.start_sign_in)

    def sign_in(self, sign_in_id: str, wait_seconds: float) -> CloudSignIn:
        """How far a sign-in is, waiting up to ``wait_seconds`` for it to end."""
        account = self._load()
        return _wait_for_change(
            lambda: _expect(CloudSignIn, lambda: account.sign_in(sign_in_id)),
            pending="waiting",
            wait_seconds=wait_seconds,
        )

    def sign_out(self) -> CloudAccountStatus:
        account = self._load()
        with self._change_lock:
            _expect(type(None), account.sign_out)
            return _expect(CloudAccountStatus, account.status)

    def projects(self) -> tuple[CloudProject, ...]:
        account = self._load()
        return _expect(tuple, lambda: tuple(account.projects()))

    def link_project(
        self, roots: tuple[ConfiguredRoot, ...], name: str, project_id: str | None
    ) -> CloudProject:
        """Link a project the operator scans, named as on its flows.

        The caller names a project, never a folder, so it cannot have a file written
        outside the projects this operator was started on.
        """
        account = self._load()
        folder = _project_folder(roots, name)
        with self._change_lock:
            return _expect(CloudProject, lambda: account.link_project(folder, name, project_id))

    def preview_deploy(
        self, roots: tuple[ConfiguredRoot, ...], name: str
    ) -> CloudDeployPreview:
        account = self._load()
        folder = _project_folder(roots, name)
        return _expect(CloudDeployPreview, lambda: account.preview_deploy(folder, name))

    def start_deploy(self, roots: tuple[ConfiguredRoot, ...], name: str) -> CloudDeploy:
        account = self._load()
        folder = _project_folder(roots, name)
        with self._change_lock:
            return _expect(CloudDeploy, lambda: account.start_deploy(folder, name))

    def deploy(self, deploy_id: str, wait_seconds: float) -> CloudDeploy:
        """How far a deploy is, waiting up to ``wait_seconds`` for its next step or end."""
        account = self._load()
        return _wait_for_change(
            lambda: _expect(CloudDeploy, lambda: account.deploy(deploy_id)),
            pending="running",
            wait_seconds=wait_seconds,
        )

    def last_deployment(
        self, roots: tuple[ConfiguredRoot, ...], name: str
    ) -> CloudDeployment | None:
        account = self._load()
        folder = _project_folder(roots, name)
        return _expect((CloudDeployment, type(None)), lambda: account.last_deployment(folder))

    def _load(self) -> CloudAccount:
        with self._load_lock:
            if self._account is not None:
                return self._account
            installed = tuple(entry_points(group=CLOUD_ACCOUNT_GROUP))
            if not installed:
                raise CloudAccountNotAvailableError
            if len(installed) > 1:
                names = ", ".join(sorted(entry.name for entry in installed))
                raise CloudAccountRefusedError(
                    f"Several cloud-account plug-ins are installed: {names}. Keep one."
                )
            (entry,) = installed
            self._account = _expect(CloudAccount, lambda: entry.load()())
            return self._account


def _project_folder(roots: tuple[ConfiguredRoot, ...], name: str) -> Path:
    """The folder of a project the operator scans, named as on its flows."""
    root = next((root for root in roots if root.project == name), None)
    if root is None:
        known = ", ".join(sorted({root.project for root in roots}))
        raise UnknownLocalProjectError(
            f"No local project is named {name!r}. Local projects: {known}."
        )
    try:
        project = project_for(root.target)
    except ValueError as exc:
        # The project file was broken after the operator read it.
        raise CloudAccountRefusedError(str(exc)) from None
    return root.path if project is None else project.root


def _wait_for_change[T: (CloudSignIn, CloudDeploy)](
    read: Callable[[], T], *, pending: str, wait_seconds: float
) -> T:
    """Read until it is no longer pending as at first, or the time is up."""
    deadline = time.monotonic() + wait_seconds
    first = now = read()
    while now == first and now.status == pending:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(_POLL_SECONDS, left))
        now = read()
    return now


def _expect[T](expected: type[T] | tuple[type[T], type[None]], call: Callable[[], object]) -> T:
    """Run plug-in code. Its own errors pass; the text of any other stays here."""
    try:
        result = call()
    except CloudAccountError:
        raise
    except Exception as exc:
        # The text may hold a credential or a path, so only the type is logged.
        logger.warning("The cloud-account plug-in failed: %s", type(exc).__name__)
        raise CloudAccountUnavailableError("The cloud-account plug-in failed.") from None
    if not isinstance(result, expected):
        logger.warning("The cloud-account plug-in returned %s", type(result).__name__)
        raise CloudAccountUnavailableError("The cloud-account plug-in failed.")
    return result
