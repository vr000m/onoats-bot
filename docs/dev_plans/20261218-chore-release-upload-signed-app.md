# Task: Attach the signed Onoats.app to GitHub releases

**Status**: Not Started
**Component**: release, macos, packaging
**Plan format**: 2
**Assigned to**: Varun Singh
**Priority**: Medium
**Branch**: chore/release-upload-signed-app
**Created**: 2026-12-18
**Completed**: YYYY-MM-DD (fill when done)

## Objective

Publish the locally built and signed `Onoats.app` as a zip plus SHA-256 file on the matching GitHub release, by a local script run on the maintainer's Mac. Start with 1.8.0, uploaded by hand from the Mac that holds the 1.8.0 build, then script it for later releases.

## Context

- The v1.8.0 GitHub release has no assets. `.github/workflows/release.yml` (trigger `push: tags: ["v*"]`, top-level `permissions: contents: read`) builds and publishes the wheel to PyPI and never touches a GitHub release. The release itself is created afterwards by `/release X.Y.Z` (AGENTS.md, "Releasing to PyPI").
- The app is signed locally. `native/Makefile` signs with `IDENTITY ?= Code Signing` (L46), a self-signed certificate made by `make -C native cert`, with `--timestamp=none` and no hardened runtime (`sign:` L163-169). `native/README.md` L12-15 says "Build-from-source + self-signed only. No notarization". The GitHub runners cannot sign, so the upload is local.
- The copies on the machine this plan was written on are 1.7.1 (`~/Applications/Onoats.app` and the gitignored `native/Onoats.app`, built 2026-12-10). No signed 1.8.0 exists there, and none of the older releases has a surviving signed build. A rebuild of an old tag gives a new signature, cdhash and app-tree hash, so older releases are out of scope. 1.8.0 is built on a second Mac.
- `native/release_install.sh` (added after the v1.8.0 tag, in PRs #60 and #61) does identity, smoke and install, but takes no tag argument and never compares the app version with a tag. The second Mac builds from the v1.8.0 tag, which predates the script, so it uses the manual steps in `native/README.md`.

## Requirements

- Asset names are fixed: `Onoats-X.Y.Z.zip` and `Onoats-X.Y.Z.zip.sha256`. The `.sha256` file is in `shasum -a 256` format, so `shasum -a 256 -c` verifies it from the download folder.
- The zip is made with `ditto -c -k --keepParent` so the code signature and extended attributes survive. A plain `zip` is not allowed.
- `native/release_upload.sh vX.Y.Z [--dry-run]` refuses to upload unless all of these hold, each with its own `die` message and a non-zero exit:
  - the argument matches `^v[0-9]+\.[0-9]+\.[0-9]+$`;
  - `native/Onoats.app` exists and its `CFBundleShortVersionString` equals the tag's version;
  - `codesign --verify --deep --strict` passes;
  - the git tree is clean and `HEAD` is the tag's commit (`git rev-parse vX.Y.Z^{commit}`);
  - `scripts/release_check.sh vX.Y.Z HEAD` passes;
  - the GitHub release for the tag exists (`gh release view`), and neither asset is already on it.
- No `--clobber`. A published checksum must never change under a downloader, so a re-upload means deleting the asset by hand.
- `--dry-run` runs every gate and builds the zip and checksum in the output directory but skips `gh release upload`. Any other argument is refused, as in `release_install.sh` L47-49.
- The script prints the zip path, SHA-256, cdhash and designated requirement of the app (`codesign -dr -`). It does not upload the cdhash or requirement.
- Never signal, install or modify anything: the script reads the app, writes only the output directory (default a fresh `mktemp -d`), and calls `gh`.

## Review Focus

- Gatekeeper: a zip downloaded in a browser is quarantined, and an app signed with a self-signed certificate is refused with no "Open" button on current macOS. The documented workaround must be exact and tested on a clean download before it goes in the README. See Open Questions.
- TCC identity: mic and system-audio grants key on the designated requirement, which derives from the signing certificate. A build signed with a different self-signed certificate (a second Mac with its own `make cert`) has a different requirement and asks for the grants again. See Open Questions.
- The gate that `HEAD` is the tagged commit does not prove `native/Onoats.app` was built from it: the bundle records no commit. The version match is the only binding. This is an accepted bound unless the build is changed to stamp a revision.
- Follow the process-boundary checklist in AGENTS.md for `gh`, `codesign`, `ditto` and `git`: argv only, no shell, trusted `PATH` entries, bounded runs, loud failure.

## Implementation Checklist

Phase 1 is a manual, one-off procedure and is not driven by `/conduct`. Phases 2 and 3 are.

### Phase 1: One-off upload of 1.8.0 from the Mac that has the build (manual)

On that Mac, from a clone of this repo. Skip the rebuild step if the existing app was built from the v1.8.0 tag; the version and signature checks below still apply.

```sh
git fetch --tags && git switch --detach v1.8.0
scripts/release_check.sh v1.8.0 HEAD
make -C native rebuild
/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' native/Onoats.app/Contents/Info.plist   # must print 1.8.0
codesign --verify --deep --strict native/Onoats.app
codesign -dr - native/Onoats.app
out="$HOME/onoats-release"; mkdir -p "${out}"
ditto -c -k --keepParent native/Onoats.app "${out}/Onoats-1.8.0.zip"
( cd "${out}" && shasum -a 256 Onoats-1.8.0.zip > Onoats-1.8.0.zip.sha256 && shasum -a 256 -c Onoats-1.8.0.zip.sha256 )
gh release upload v1.8.0 "${out}/Onoats-1.8.0.zip" "${out}/Onoats-1.8.0.zip.sha256"
```

- Record the printed designated requirement in `## Findings` below, and compare it with `codesign -dr - ~/Applications/Onoats.app` on the first Mac. A difference means the second Mac signs with another certificate (see Open Questions).
- Download the zip from the release page in a browser on a Mac that did not build it, and record what Gatekeeper does and which command opens it.

### Phase 2: `native/release_upload.sh` and tests

**Impl files:** `native/release_upload.sh`
**Test files:** `tests/test_release_upload_script.py`
**Test command:** `uv run pytest tests/test_release_upload_script.py -v`
**Goal:** Every refusal in Requirements fails before anything is uploaded, and an upload is only reachable when all gates pass.

- Write the script in the style of `native/release_install.sh`: `#!/bin/bash`, `set -euo pipefail`, `die()` prefixed `release_upload:`, `script_dir`/`repo_root`, an EXIT trap that removes only a temp output directory the script created, INT/TERM/HUP exit 130/143.
- Read the version with `/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString'` as `release_install.sh` L277 does.
- Tests follow `tests/test_release_install_script.py`: `SCRIPT` path, `pytestmark = skipif(not SCRIPT.exists())`, a minimal `_env()`, a `short_tmp` fixture, `subprocess.run(["bash", SCRIPT, ...])`. Add a skip on non-Darwin, since PlistBuddy and `codesign` are macOS tools.
- Stub `gh`, `codesign` and `git` first on `PATH` in the test `_env()`. The test app is a tiny bundle with a real `Info.plist`. Test-only overrides for the app path, the release-check command and the output directory are honoured only when the first argument is `--selftest`, as `ONOATS_CONFIG_PATH` is only honoured under `--selftest-config`. A normal run reads none of them.
- Cases: bad tag formats; version mismatch; missing app; `codesign` failing; dirty tree; `HEAD` not at the tag; release check failing; release missing; asset already present; `--dry-run` uploads nothing and leaves a zip whose `shasum -a 256 -c` passes; a full run calls `gh release upload` once with exactly the two asset paths; unknown argument refused; the zip unpacks to one `Onoats.app` with the signature files intact.

### Phase 3: Documentation

**Impl files:** `AGENTS.md, native/README.md, CHANGELOG.md`
**Test files:** `tests/test_release_meta.py`
**Test command:** `uv run pytest tests/test_release_meta.py -q`

- `AGENTS.md`, directly after the `/release` paragraph (L117-120): after `/release X.Y.Z` creates the release, run `native/release_upload.sh vX.Y.Z` from the tagged commit on the Mac that holds the signing certificate. The workflow cannot attach the app.
- `native/README.md`: a short "Publishing the signed build" section next to the `release_install.sh` description (L219), with the Gatekeeper and certificate caveats once Phase 1 has confirmed them.
- `CHANGELOG.md` `## [Unreleased]` → `### Added`, in the AGENTS.md changelog shape: a one-line bold headline for the user, maintainer detail in indented sub-bullets, no hard wrap.

## Technical Specifications

### Files to Modify
- `AGENTS.md` - release note after L117-120.
- `native/README.md` - publishing section; keep the L12-15 "self-signed only" callout accurate.
- `CHANGELOG.md` - Unreleased `### Added` entry.

### New Files to Create
- `native/release_upload.sh` - the upload gate and uploader.
- `tests/test_release_upload_script.py` - stubbed-tool tests.

### Architecture Decisions
- The script is local and not a CI job, because the signing certificate lives in a login keychain.
- It lives next to `release_install.sh` and reuses its conventions, but does not call it: upload needs no smoke, identity receipt or install.
- It reuses `scripts/release_check.sh` as the single version-surface gate rather than reimplementing it.
- No tag argument is added to `release_install.sh`; the two scripts stay independent.

### Dependencies
- `gh` (GitHub CLI) logged in with permission to upload release assets. Version not pinned or checked.
- macOS system tools `codesign`, `ditto`, `shasum` and PlistBuddy. No Python dependency changes (`pyproject.toml`: `requires-python >=3.12`, `hatchling>=1.27`, `pytest>=8`, `ruff>=0.15,<0.16`).

### Integration Seams

| Seam | Writer (task) | Caller (task) | Contract |
|------|---------------|---------------|----------|
| Asset names | Phase 1 manual commands | `release_upload.sh`, README text | `Onoats-X.Y.Z.zip` and `.zip.sha256` in both, so a later script run matches the hand-uploaded 1.8.0 |
| Version gate | `release_check.sh` (Info.plist at the commit) | `release_upload.sh` (built app's plist) | Both must equal the tag's version; the script checks the built bundle, the release check checks the commit |
| `/release` skill | `/release X.Y.Z` creates the release | `release_upload.sh` | The release must exist first; the script refuses otherwise |

## Testing Notes

### Test Approach
- Stubbed `gh`, `codesign` and `git` on `PATH` with a fixture bundle, as in Phase 2. No test calls the network or the real certificate.
- Manual: the Phase 1 browser download on a second Mac, and one `--dry-run` of the real script against a real build once it exists.

### Edge Cases to Test
- Tag with a leading `V`, a missing `v`, or four components.
- App version `1.8.0` against tag `v1.8.00` or `v1.8.0-rc1`.
- A directory named `Onoats.app` that is empty or has no `Info.plist`.
- Output directory already contains a zip of the same name.

## Open Questions

- **Gatekeeper.** What does a browser-downloaded, self-signed, un-notarized `Onoats.app` do on the current macOS, and what exact steps open it (`xattr -dr com.apple.quarantine`, or System Settings → Privacy & Security → Open Anyway)? Phase 1 answers it. Notarization needs a paid Developer ID and is out of scope (`native/README.md` L12-15), but this decides whether a download is usable by anyone other than the maintainer.
- **Certificate on the second Mac.** Does it hold the same "Code Signing" certificate (imported from the first Mac) or its own? Compare the designated requirements. If they differ, mic and system-audio grants prompt again on install, and the 1.8.0 asset has a different identity from the 1.7.x installs.
- **Cdhash and requirement in the release.** The default is to print them and not upload them. Publishing them in a third asset would let a user compare, but it needs a trust story the self-signed setup does not have.
- **Stamping the source commit into the bundle** so the script can prove the app was built from the tag. Out of scope here; the version match is the accepted bound.

## Acceptance Criteria

- The v1.8.0 release carries `Onoats-1.8.0.zip` and `Onoats-1.8.0.zip.sha256`, and `shasum -a 256 -c` passes on a downloaded copy.
- `native/release_upload.sh` refuses each case in Requirements before uploading, and every refusal has a test.
- `uv run pytest tests/test_release_upload_script.py tests/test_release_meta.py -q` passes, with `uv run ruff format` and `uv run ruff check` clean.
- `python3 scripts/check_review_markers.py` passes.
- AGENTS.md, `native/README.md` and CHANGELOG describe the upload step and its Gatekeeper and certificate caveats.
- Code reviewed and approved.

## Progress

- [ ] Phase 1: One-off upload of 1.8.0 from the Mac that has the build (manual)
- [ ] Phase 2: `native/release_upload.sh` and tests
- [ ] Phase 3: Documentation

## Findings

- (append findings here as work proceeds: Phase 1 designated requirements, Gatekeeper result)

## Issues & Solutions

## Final Results

### Summary
(fill when complete)
