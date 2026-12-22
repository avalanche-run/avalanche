"""External proof cloud account. The test approves a sign-in by writing a file."""

from __future__ import annotations

import os
from pathlib import Path

from avalanche.cloud_account import (
    CloudAccountRefusedError,
    CloudAccountSignedOutError,
    CloudAccountStatus,
    CloudAccountUnavailableError,
    CloudProject,
    CloudSignIn,
    UnknownCloudSignInError,
)


class Account:
    def __init__(self) -> None:
        self._folder = Path(os.environ["CLOUD_ACCOUNT_PROOF_DIR"])
        self._organization = self._folder / "organization"
        self._started = 0

    def status(self) -> CloudAccountStatus:
        if (self._folder / "broken").exists():
            raise RuntimeError("proof-secret-in-an-error")
        if not self._organization.exists():
            return CloudAccountStatus(signed_in=False)
        return CloudAccountStatus(signed_in=True, organization=self._organization.read_text())

    def start_sign_in(self) -> CloudSignIn:
        self._started += 1
        return self.sign_in(f"sign-in-{self._started}")

    def sign_in(self, sign_in_id: str) -> CloudSignIn:
        if sign_in_id != f"sign-in-{self._started}" or not self._started:
            raise UnknownCloudSignInError(f"No sign-in {sign_in_id!r}.")
        answer = self._folder / sign_in_id
        page = f"https://cloud.example/approve?id={sign_in_id}"
        if not answer.exists():
            status, error = "waiting", None
        elif answer.read_text() == "denied":
            status, error = "failed", "The sign-in was denied."
        else:
            status, error = "signed_in", None
            self._organization.write_text(answer.read_text())
        return CloudSignIn(
            sign_in_id=sign_in_id, authorization_url=page, status=status, error=error
        )

    def sign_out(self) -> None:
        self._organization.unlink(missing_ok=True)

    def projects(self) -> list[CloudProject]:
        if not self._organization.exists():
            raise CloudAccountSignedOutError("Sign in first.")
        if (self._folder / "offline").exists():
            raise CloudAccountUnavailableError("The cloud is unreachable.")
        return [CloudProject(project_id="proj_existing", name="Existing")]

    def link_project(self, root: Path, name: str, project_id: str | None) -> CloudProject:
        known = {project.project_id: project for project in self.projects()}
        if project_id is None:
            project = CloudProject(project_id="proj_new", name=name)
        elif project_id in known:
            project = known[project_id]
        else:
            raise CloudAccountRefusedError(f"No cloud project {project_id!r}.")
        file = root / "avalanche.toml"
        text = file.read_text().split("\n[cloud]", 1)[0]
        file.write_text(f'{text}\n[cloud]\nproject = "{project.project_id}"\n')
        return project
