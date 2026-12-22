"""The contract of a cloud-account plug-in: sign in to a cloud and link projects to it.

A plug-in is a zero-argument factory in the ``avalanche.cloud_accounts`` entry-point
group. The local operator loads it on the first call that needs it and keeps that one
instance until it stops, so a plug-in may hold a sign-in in progress in memory. It
stores the finished sign-in itself. Without a plug-in the operator says the cloud
account is not available, and everything else works the same.
"""

from __future__ import annotations

from collections.abc import Sequence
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


@runtime_checkable
class CloudAccount(Protocol):
    """What a plug-in implements. Calls are synchronous and may come from several threads.

    The operator runs ``start_sign_in``, ``sign_out`` and ``link_project`` one at a
    time. Report a failure with one of the errors of this module: the operator hides
    the text of any other exception, because it may hold a credential or a path.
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
