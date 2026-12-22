"""The contract of a cloud-account plug-in: sign in to a cloud, link projects, deploy them.

A plug-in is a zero-argument factory in the ``avalanche.cloud_accounts`` entry-point
group. The local operator loads it on the first call that needs it and keeps that one
instance until it stops, so a plug-in may hold a sign-in or a deploy in progress in
memory; both end with the operator. It stores the finished sign-in itself. Without a
plug-in the operator says the cloud account is not available, and everything else works
the same.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

CLOUD_ACCOUNT_GROUP = "avalanche.cloud_accounts"


class CloudAccountError(Exception):
    """A cloud-account call that failed. The message is shown to the person as it is."""


class CloudAccountSignedOutError(CloudAccountError):
    """The call needs a sign-in, and there is none or it is no longer valid."""


class CloudAccountRefusedError(CloudAccountError):
    """The cloud or the plug-in refuses this request; trying again changes nothing."""


class CloudAccountUnavailableError(CloudAccountError):
    """The cloud cannot be reached; trying again may help."""


class UnknownCloudSignInError(CloudAccountError):
    """No sign-in with this ID is waiting or recently finished."""


class UnknownCloudDeployError(CloudAccountError):
    """No deploy with this ID is running or recently finished."""


class _Model(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


class CloudAccountStatus(_Model):
    """Whether a person is signed in, and the name of the organization they picked."""

    signed_in: bool
    organization: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _organization_needs_a_sign_in(self) -> CloudAccountStatus:
        if self.organization is not None and not self.signed_in:
            raise ValueError("a signed-out account has no organization")
        return self


class CloudSignIn(_Model):
    """One browser sign-in and how far it is; never a token, a code or a secret."""

    sign_in_id: str = Field(min_length=1)
    # The page to open in a browser on the operator's machine.
    authorization_url: str = Field(pattern=r"^https?://")
    status: Literal["waiting", "signed_in", "failed"]
    error: str | None = None


class CloudProject(_Model):
    """A project of the signed-in organization."""

    project_id: str = Field(min_length=1)
    name: str = Field(min_length=1)


class CloudSchedule(_Model):
    """A cron schedule a flow declares."""

    flow: str = Field(min_length=1)
    cron: str = Field(min_length=1)


class CloudDeployPreview(_Model):
    """What a deploy of a local project would do. It changes nothing.

    Env variables are named, never read: a deploy sends no value.
    """

    # The cloud project's name, and its ID unless the deploy would create it.
    project_name: str = Field(min_length=1)
    project_id: str | None = Field(default=None, min_length=1)
    flows: tuple[str, ...]
    # Names the flows declare that have no value in the cloud, or None when the person
    # may not read the names set there.
    missing_env: tuple[str, ...] | None
    # Schedules that are not running now and would be after the deploy.
    starting_schedules: tuple[CloudSchedule, ...] = ()


class CloudDeployment(_Model):
    """A finished deploy of a project."""

    deployment_id: str = Field(min_length=1)
    project: CloudProject
    created_at: datetime
    # The project's page in the cloud, when it has one.
    url: str | None = Field(default=None, pattern=r"^https?://")


class CloudDeploy(_Model):
    """One deploy and how far it is."""

    deploy_id: str = Field(min_length=1)
    status: Literal["running", "succeeded", "failed"]
    # The step a running deploy is at, or the one a failed deploy stopped at.
    step: Literal["checking", "building", "uploading", "finishing"] = "checking"
    error: str | None = None
    deployment: CloudDeployment | None = None

    @model_validator(mode="after")
    def _ends_with_its_result(self) -> CloudDeploy:
        if (self.deployment is not None) != (self.status == "succeeded"):
            raise ValueError("a deploy has a deployment exactly when it succeeded")
        if (self.error is not None) != (self.status == "failed"):
            raise ValueError("a deploy has an error exactly when it failed")
        return self


@runtime_checkable
class CloudAccount(Protocol):
    """What a plug-in implements. Calls are synchronous and may come from several threads.

    The operator runs ``start_sign_in``, ``sign_out``, ``link_project`` and
    ``start_deploy`` one at a time. Report a failure with one of the errors of this
    module: the operator hides the text of any other exception, because it may hold a
    credential or a path.
    """

    def status(self) -> CloudAccountStatus:
        """Answer from the stored sign-in, without a request: screens poll this."""
        ...

    def start_sign_in(self) -> CloudSignIn:
        """Start a browser sign-in and return once the page's address is known.

        The person picks the organization there. The plug-in finishes the sign-in and
        stores it; it does not open the browser.
        """
        ...

    def sign_in(self, sign_in_id: str) -> CloudSignIn:
        """How far a sign-in is, without waiting for it."""
        ...

    def sign_out(self) -> None:
        """Remove the stored sign-in. Signing out twice succeeds."""
        ...

    def projects(self) -> Sequence[CloudProject]:
        """The organization's projects a local project can be linked to."""
        ...

    def link_project(self, root: Path, name: str, project_id: str | None) -> CloudProject:
        """Link the local project in ``root`` to a cloud project, and return that one.

        Without ``project_id``, create a cloud project called ``name`` first. The link
        is written in ``[cloud]`` of the ``avalanche.toml`` in ``root``.
        """
        ...

    def linked_project(self, root: Path) -> str | None:
        """The ID of the cloud project the folder ``root`` is linked to, or None.

        Answer from the folder's files, without a request and signed in or not: screens
        ask for every project. A link the plug-in kept elsewhere before ``[cloud]`` counts.
        """
        ...

    def preview_deploy(self, root: Path, name: str) -> CloudDeployPreview:
        """What deploying the local project in ``root`` would do, changing nothing.

        A project without a link goes to the cloud project called ``name``.
        """
        ...

    def start_deploy(self, root: Path, name: str) -> CloudDeploy:
        """Start deploying the project in ``root`` and return without waiting for it.

        Send its code and the names of its env variables, never a value. A project
        without a link goes to the cloud project called ``name``, created if there is
        none, and is linked once the deploy succeeded. While a deploy of the project
        runs, return that one.
        """
        ...

    def deploy(self, deploy_id: str) -> CloudDeploy:
        """How far a deploy is, without waiting for it."""
        ...

    def last_deployment(self, root: Path) -> CloudDeployment | None:
        """The newest deployment of the linked cloud project, or None without one."""
        ...
