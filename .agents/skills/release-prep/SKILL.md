---
name: release-prep
description: >-
  Prepare and publish an Avalanche release from main. Use when asked to prepare,
  version, tag, or push a release. Accepts an optional release version.
metadata:
  author: Avalanche
  version: "1.0"
---

# Prepare a release

**Input:** optional version. Accept `0.1.0`, `0.1.0-rc3`, `0.1.0rc3`, or the
corresponding `v`-prefixed tag. Normalize it to:

- Python package version: PEP 440 (`0.1.0rc3`)
- npm package version: hyphenated (`0.1.0-rc3`)
- Git tag: `v`-prefixed PEP 440 (`v0.1.0rc3`)

Avalanche and the source `@avalanche-run/operator-ui` keep one version and tag.
The UI is no longer npm-published; 0.20.15 was the last GitHub Packages version.
Hosts consume the UI through an in-repo pnpm workspace link. Do not create a
separate UI release. In the monorepo, follow the root Delta release skill and
tag a tested commit; the public mirror is not a publisher. Release checkouts
use `scripts/releases/bump-version.py stamp` and `verify-stamp`, never a
version-bump commit on main.
The release workflow stages a reproducible UI archive as evidence and publishes
Python distributions to PyPI after staging, before production activation.
Main remains at `0.0.0.dev0` (npm `0.0.0-dev.0`); release versions come from
tags.

Do not perform any release action until all preflight checks pass and the user
explicitly approves the proposed version. Do not switch branches, stash,
discard, commit, or otherwise repair a failed preflight.

## 1. Mandatory preflight

Run these commands from the repository root before reading tags, modifying
files, creating a tag, or pushing:

```bash
test "$(git branch --show-current)" = main \
  || { echo "Release preparation requires the main branch." >&2; exit 1; }
test -z "$(git status --porcelain=v1 --untracked-files=all)" \
  || { echo "Release preparation requires a completely clean worktree." >&2; exit 1; }
git remote get-url origin >/dev/null \
  || { echo "Release publication requires an origin remote." >&2; exit 1; }
```

If any check fails, stop and report the exact failure. Do not inspect tags,
propose a version, edit files, commit, create a tag, or push.

## 2. Resolve a proposed version

If the user supplied a version, validate and normalize it with this script.
Set `RELEASE_VERSION` exactly to the supplied value; leading or trailing
whitespace is invalid. It prints `<tag> <package-version> <npm-version>`.

```bash
RELEASE_VERSION='<user-input>' uv run python - <<'PY'
from __future__ import annotations

import os
import re

match = re.fullmatch(
    r"v?(?P<base>(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))"
    r"(?:-?(?P<channel>alpha|beta|rc)(?P<serial>0|[1-9]\d*))?",
    os.environ["RELEASE_VERSION"],
)
if match is None:
    raise SystemExit("Invalid release version.")

base = match["base"]
channel = match["channel"]
if channel is not None and base.rsplit(".", 1)[1] != "0":
    raise SystemExit("Prereleases require patch version zero.")
if channel is None:
    print(f"v{base} {base} {base}")
else:
    serial = match["serial"]
    package_channel = {"alpha": "a", "beta": "b", "rc": "rc"}[channel]
    print(
        f"v{base}{package_channel}{serial} "
        f"{base}{package_channel}{serial} {base}-{channel}{serial}"
    )
PY
```

Reject a tag that already exists.

Without input, infer the proposal from the highest supported existing tag. Read
only tags matching `vMAJOR.MINOR.PATCH` with an optional
`aN`, `bN`, or `rcN` suffix. Ignore unrelated tags. Use this policy:

- Latest stable tag → increment patch: `v1.2.3` becomes `v1.2.4`.
- Latest prerelease tag → increment that prerelease serial without changing its
  base or channel: `v1.2.0rc4` becomes `v1.2.0rc5`.
- No supported release tags → stop and ask for an explicit version; do not guess.

Use this script to compute the proposal. It performs no mutation:

```bash
uv run python - <<'PY'
from __future__ import annotations

import re
import subprocess

pattern = re.compile(
    r"^v(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:(?P<channel>a|b|rc)(?P<serial>0|[1-9]\d*))?$"
)
channel_order = {"a": 0, "b": 1, "rc": 2, None: 3}
releases = []
for tag in subprocess.run(
    ["git", "tag", "--list"], check=True, text=True, capture_output=True
).stdout.splitlines():
    match = pattern.fullmatch(tag)
    if match is None:
        continue
    parts = match.groupdict()
    releases.append((
        (
            int(parts["major"]),
            int(parts["minor"]),
            int(parts["patch"]),
            channel_order[parts["channel"]],
            int(parts["serial"] or 0),
        ),
        parts,
    ))

if not releases:
    raise SystemExit("No supported release tags; provide an explicit version.")

_, latest = max(releases)
major, minor, patch = (int(latest[name]) for name in ("major", "minor", "patch"))
channel = latest["channel"]
if channel is None:
    proposal = f"v{major}.{minor}.{patch + 1}"
else:
    proposal = f"v{major}.{minor}.{patch}{channel}{int(latest['serial']) + 1}"
    if patch != 0:
        raise SystemExit("Latest prerelease is a hotfix; provide a stable or minor release version.")
print(proposal)
PY
```

Before asking for approval, ensure `git rev-parse -q --verify
"refs/tags/$TAG"` fails for the normalized proposed tag. Then present:

```text
Proposed release: <tag>
pyproject.toml artifact version: <package-version>
src/avalanche/__init__.py artifact version: <package-version>
CHANGELOG.md notes: Unreleased at the candidate commit
uv.lock artifact package version: <package-version>
web/operator/package.json artifact version: <npm-version>
Candidate: <exact-tested-commit-sha>, with its own full GREEN receipt.
Only an annotated tag will be created on that commit and pushed to `origin`.
Main stays at the development version; artifact checkouts are stamped in CI.
The source UI is versioned, not npm-published.
Proceed?
```

Wait for an explicit affirmative response that names or unambiguously accepts
the proposal. A version suggestion alone is not approval.

## 3. Apply the approved release

Re-run the mandatory preflight after approval. Revalidate that the selected tag
does not exist. In the monorepo, follow the root Delta release skill: select the
exact candidate SHA, complete release admission, and fetch that commit's own
full GREEN `refs/notes/merge-gate` receipt from `gate-vm.yml`. This runs
`make merge-gate TIER=full`. A local full run is not a substitute.

The commit need not be main's tip. Later merges do not make it stale. Check it
before tagging with a maintainer-owned receipt directory:

```bash
python3 scripts/releases/check-full-gate.py \
  --commit "$CANDIDATE" --receipt-dir "$RECEIPT_DIR" --main-ref origin/main
```

The check refuses an absent or RED receipt, a tree/digest mismatch, or a commit
not on main.
Prerelease tags keep the main-ancestry exemption, but still need the tagged
commit's own full GREEN receipt. Do not use a parent's receipt.

Do not edit versions or create a release commit. Main always carries
`0.0.0.dev0` (npm `0.0.0-dev.0`) in manifests, locks and source literals. Only
`bump-version.py set 0.0.0.dev0` sets main's versions, and normally never needs
to run again. Every main change goes through a PR and the merge gate.

Release notes are the `## Unreleased` section as of the tagged commit. Do not
manufacture notes or write a version heading before tagging. If `Unreleased`
has no content, stop and report that there is nothing to release. After release,
a normal small PR retitles the notes to `## <package-version>` and opens a fresh
`## Unreleased` section.

## 4. Tag, push, and verify

Confirm the exact candidate SHA and version with the releasing maintainer before
pushing. Create an annotated tag on that tested commit and push only the tag:

```bash
git tag -a "$TAG" -m "$TAG" "$CANDIDATE"
git push origin "$TAG"
```

If the tag push fails, report the failed command and leave the local tag intact;
do not delete it or force-push. Verify the published tag's peeled commit matches
the approved candidate, not necessarily main's tip:

```bash
test "$(git rev-list -n 1 "$TAG")" = "$CANDIDATE"
git ls-remote --exit-code --tags origin "refs/tags/$TAG^{}"
```

Check that the remote peeled SHA is exactly `$CANDIDATE`. In the monorepo,
`release.yml` validates the tagged commit's own receipt. Every artifact-building
job uses `.github/actions/stamp-release-version` to run
`bump-version.py stamp <tag>` and
`bump-version.py verify-stamp <tag> --commit HEAD`. This sets artifact versions
without committing and proves only version files and locks changed. The image
build uses the tag's git archive plus exactly those stamped files as an overlay
(`DELTA_RELEASE_STAMP_TAG`); the source-tree label stays the tag's tree.

The public mirror's main is the plain subtree split, carrying `0.0.0.dev0`.
Its release tag adds one mirror-only commit from `mirror_release_commit.py`,
stamping only `pyproject.toml`, `src/avalanche/__init__.py`, `uv.lock` and
`web/operator/package.json`, so a Git install at the tag reports the release
version. Never release directly from the public mirror.

Report the release tag, candidate SHA, pushed remote (`origin`), and the exact
verification commands that passed. A tag alone is not publication evidence:
read back the staged checksums and successful PyPI publication. No GitHub
Packages publish or npm visibility check is required for the source UI.

If publication partially fails, rerun failed jobs in the same workflow run to
reuse validated artifacts. Do not move a published tag or publish a separate UI
version. PyPI skips already uploaded files. Before any publication, a wrong tag
follows the root release skill's failure-modes tag-move rule and needs explicit
maintainer authority.
