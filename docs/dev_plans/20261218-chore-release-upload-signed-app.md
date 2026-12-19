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

Publish the locally built and signed `Onoats.app` as a zip plus SHA-256 file on the matching GitHub release, by a local script run on the maintainer's Mac. Start with 1.8.0, uploaded by hand from the Mac that builds it, then script it for later releases.

## Context

- The v1.8.0 GitHub release has no assets. `.github/workflows/release.yml` (trigger `push: tags: ["v*"]`, top-level `permissions: contents: read`) builds and publishes the wheel to PyPI and never touches a GitHub release. The release itself is created afterwards by `/release X.Y.Z` (AGENTS.md, "Releasing to PyPI").
- The app is signed locally. `native/Makefile` signs with `IDENTITY ?= Code Signing` (L46), a self-signed certificate made by `make -C native cert`, with `--timestamp=none` and no hardened runtime (`sign:` L163-169). `native/README.md` L12-15 says "Build-from-source + self-signed only. No notarization". The GitHub runners cannot sign, so the upload is local.
- The copies on the first Mac are 1.7.1 (`~/Applications/Onoats.app` and the gitignored `native/Onoats.app`, built 2026-12-10). No signed 1.8.0 exists there. 1.8.0 is built on a second Mac, from the `v1.8.0` tag, by the steps in Phase 1.
- No surviving signed build exists for the older releases. The assumption is that rebuilding an old tag gives a different signature, cdhash and app-tree hash from what shipped (a cdhash covers only the CodeDirectory, so a deterministic build signed by the same certificate might reproduce it). That assumption is why older releases are out of scope. See Open Questions for the check.
- The zip carries only the SwiftUI app and the embedded capturer, no Python. Start runs `~/.local/bin/onoats bot` (`native/README.md` "Phase 5b"; override with the `cliPath` default). On a Mac without that file the downloaded app shows "Recorder unavailable", a Start is refused (`RecorderModel.swift`: `canSpawnRecorder` and the launch guard both require `cliAvailable`), and Settings → Diagnostics points at `make -C native install-cli`, which needs a repo checkout. Nothing bootstraps the CLI, so the published build is usable only after the CLI is installed from PyPI (see Bootstrap below).
- `native/release_install.sh` (added after the v1.8.0 tag, in PRs #60 and #61) does identity, smoke and install, but takes no tag argument and never compares the app version with a tag. The v1.8.0 tag predates it, so Phase 1 uses manual steps, not the script. `main`'s `native/onoats-menubar/Info.plist` still reads 1.8.0, so a version check cannot tell a tag build from a later `main` build.

## Requirements

- Asset names are fixed: `Onoats-X.Y.Z.zip` and `Onoats-X.Y.Z.zip.sha256`. The `.sha256` file is in `shasum -a 256` format, so `shasum -a 256 -c` verifies it when both files sit in one directory under those names.
- The zip is made with `ditto -c -k --keepParent` so the code signature and extended attributes survive. A plain `zip` is not allowed.
- Script: `native/release_upload.sh [--selftest] vX.Y.Z [--dry-run]`. `--selftest` is accepted only as the first argument, and any other argument or order is refused. This follows the argument guard of `release_install.sh` L47-49, which accepts `--selftest-config` and `--selftest-duplicates`; the upload script has the single flag `--selftest`. `--dry-run` runs every gate and builds and verifies the zip and checksum but skips `gh release upload`.
- The script checks, in this order, cheap gates first, each with its own `die` message and a non-zero exit:
  1. the tag matches `^v[0-9]+\.[0-9]+\.[0-9]+$`;
  2. every tool resolves (see Tool resolution below);
  3. `native/Onoats.app` exists and its `CFBundleShortVersionString` equals the tag's version;
  4. the tag exists, `HEAD` is its commit (`git rev-parse vX.Y.Z^{commit}`) and the git tree is clean;
  5. `codesign --verify --deep --strict` passes on the app;
  6. `gh auth status` succeeds, and `gh release view vX.Y.Z --repo vr000m/onoats-bot --json assets` succeeds and lists neither asset (a failed call is reported as "could not read the release", not "release missing").
- Then the script builds the zip in the output directory and verifies it before writing the checksum: unpack it with `ditto -x -k` into a fresh temporary directory, run `codesign --verify --deep --strict` on the copy, require the copy's cdhash to equal the source app's, and require no `__MACOSX` or `._*` entries. It writes the `.sha256` file and checks it with `shasum -a 256 -c`. It lists the release assets again immediately before uploading and refuses if either is now present.
- `gh` is always called with `--repo vr000m/onoats-bot`. There is no `--clobber`: a published checksum must never change under a downloader, so a re-upload means deleting the asset by hand.
- The script does not run `scripts/release_check.sh`. That script is the pre-tag gate (AGENTS.md: run before pushing any release tag), so the tagged commit has already passed it, and rerunning it would need uv, the diarization extra and a Swift toolchain on the uploading Mac and would write build outputs.
- Tool resolution: the script ignores the caller's `PATH`. It calls `/usr/bin/codesign`, `/usr/bin/ditto`, `/usr/bin/shasum`, `/usr/bin/git` and `/usr/libexec/PlistBuddy` by absolute path and finds `gh` only at `/opt/homebrew/bin/gh` or `/usr/local/bin/gh`. It sets its own `PATH` for child processes.
- `--selftest` is the only way tools can be replaced. It requires an override for every tool and for the app path and output directory (`ONOATS_UPLOAD_GH`, `ONOATS_UPLOAD_CODESIGN` and so on) and refuses to run if any is missing, so a selftest can never reach the real `gh`, whatever is on `PATH`. A normal run reads none of these variables.
- Output directory: always a fresh `mktemp -d` (no `--out`). It is kept on success and on `--dry-run`, and its path printed; a failure removes it. The round-trip temporary directory is always removed. Under `--selftest` the output directory comes from `ONOATS_UPLOAD_OUT`.
- The script reads the app and the repo, writes only the output directory and its temporary round-trip directory, and calls `gh`. It never touches the app bundle, signals a process or installs anything. INT, TERM and HUP exit 130, 143 and 143.
- The script prints the zip path, its SHA-256, and the app's cdhash and designated requirement (`codesign -dvvv` and `codesign -dr -`). That is display only, not a gate: the script has no reference requirement to compare against.

### Bootstrap on a Mac that only downloaded the app

The upload script installs nothing. The README section states these steps for a user without a checkout; Phase 1 runs them on a clean user account and records the result. Prerequisites: Apple Silicon and macOS 14.4+ (the zip takes the build Mac's architecture, and the `macos` extra pulls `mlx-whisper`, which needs Apple Silicon), plus `uv`.

0. Install `uv` if it is missing. The README states how, from what Phase 1 records.
1. Download both assets with `gh release download vX.Y.Z --repo vr000m/onoats-bot` or `curl -LO`, then verify with `shasum -a 256 -c Onoats-X.Y.Z.zip.sha256` and unpack with `ditto -x -k`. Do not use a browser download folder.
2. Install the CLI at the app's release version: `uv tool install 'onoats[macos]==X.Y.Z'`. The `macos` extra is required for the app and the in-process Whisper backend; the README Quickstart's bare `uv tool install onoats` is the PortAudio path for other platforms (`docs/installation.md`). The shim lands in `uv tool dir --bin`, which is `~/.local/bin` only while `UV_TOOL_BIN_DIR`, `XDG_BIN_HOME` and `XDG_DATA_HOME` are unset. The app invokes only `~/.local/bin/onoats` (or the `cliPath` default), so if `uv tool dir --bin` prints another directory, run `defaults write net.varunsingh.onoats cliPath <that dir>/onoats`. The `diarization` extra alone gives no speaker labels: `_preflight_diarization` also needs the websocket STT backend, cached weights and the flag on, and fails Start otherwise. The README does not recommend it for this path.
3. Create `config.toml` only if it is missing, with `~/.local/bin/onoats init --stt local` (the full path, since a fresh shell may not have `~/.local/bin` on `PATH`; `uv tool update-shell` fixes that). `init` on an existing config re-reads it and rewrites the file, so never run it over one. `--stt local` selects in-process Whisper-MLX, the one backend that needs no STT server or API key; it downloads its model on first use.
4. Gatekeeper: the README gives the exact steps Phase 1 records for opening a quarantined, self-signed app, and they come before the first open. Until Phase 1 confirms them, the README says "not tested".
5. Move `Onoats.app` to `~/Applications` and open it from Finder, so macOS makes the app its own TCC responsible process. The mic and system-audio prompts appear on the first Start.
6. Keep the CLI and app on the same release. The Swift and Python contracts are parity-tested per release (onoats code only: a PyPI install resolves pipecat and `pipecat-local-stt-server` fresh, not from `uv.lock`), and nothing in the app checks that the two versions match, so a mismatch is unsupported. To upgrade, reinstall with the new pin and every extra already installed (`uv tool install --force 'onoats[macos]==X.Z.W'`: a reinstall drops any extra it does not repeat) and replace the app. Whether `uv tool upgrade` moves past an `==` pin is not tested; the README says to reinstall.

The `uv tool install` line is not run by the app and not by `release_upload.sh`. A source build (`make -C native install`) installs an editable CLI instead and is a separate path.

## Review Focus

- Gatekeeper: a zip downloaded in a browser is quarantined. The expectation, to be confirmed in Phase 1 and not yet verified, is that an app signed with a self-signed certificate is refused without a normal "Open" button. Record the macOS version tested. The README workaround goes in only after it is confirmed.
- TCC identity: mic and system-audio grants key on the designated requirement, which derives from the signing certificate (`native/README.md` L14-33). A build signed with another self-signed certificate asks for the grants again. Phase 1 therefore compares the requirement before uploading, and `--clobber` is not allowed.
- Identity binding is deliberately weaker than the install path. The upload script does not use `release_identity.py` or a smoke receipt, so a published zip may not have passed the installed-app smoke. The round-trip check proves only that the zip holds the bundle that was verified. The `HEAD` gate does not prove `native/Onoats.app` was built from the tag either: the bundle records no commit, so the version match is the only binding.
- Process boundary (AGENTS.md checklist): argv only, no shell, absolute tool paths, a script-set `PATH`, loud failure with a non-zero exit. Runs are not bounded: macOS bash has no `timeout`, and `gh`, `codesign` and `ditto` run unbounded in an interactive script. This is an accepted bound.

## Implementation Checklist

Phase 1 is a manual, one-off procedure and is not driven by `/conduct`. Phase 2 is driven by `/conduct`. Phase 3 runs only after Phase 1's results are committed to this branch (see Phase 3).

### Phase 1: One-off upload of 1.8.0 from the Mac that builds it (manual)

Prerequisites, checked before anything else:

- This reviewed plan is committed and pushed, so the build Mac can fetch it. The build Mac owns the Findings commit; run `git pull --rebase` before any push on this branch and before Phase 3.
- On the first Mac, before the build starts: run `codesign -dr - ~/Applications/Onoats.app 2>&1 | grep '^designated =>'`, record the result in `## Findings`, then commit and push it. The comparison below reads that value, so no value has to cross Macs by hand.
- On the build Mac: a clean clone of this repo with this branch fetched; the "Code Signing" identity in the login keychain; `gh` logged in with write access to `vr000m/onoats-bot`. The certificate must be the first Mac's certificate, imported, not a new `make cert`, or the requirement will differ.
- A clean test environment for the Bootstrap run: a freshly created macOS user account on the first Mac, or a third Mac. It has no `~/.local/bin/onoats`, no `$XDG_CONFIG_HOME/onoats` and no TCC grants for the bundle id, and it leaves the first Mac's 1.7.1 app, uv tool and config untouched. Record which one was used.

```sh
security find-identity -p codesigning | grep 'Code Signing'
gh auth status
git fetch --tags
git switch --detach v1.8.0
make -C native rebuild
/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' native/Onoats.app/Contents/Info.plist   # must print 1.8.0
codesign --verify --deep --strict native/Onoats.app
out="$(mktemp -d)"
codesign -dr - native/Onoats.app 2>&1 | grep '^designated =>' > "${out}/dr-build.txt"
```

- Always rebuild on the detached `v1.8.0` checkout. Do not reuse an existing app: its source cannot be checked.
- Compare `dr-build.txt` with the first Mac's requirement recorded in `## Findings`. If they differ, stop. Either import the first Mac's certificate and rebuild, or explicitly accept the new identity and record that in `## Findings` and the CHANGELOG before continuing. Nothing is uploaded before this passes.

```sh
ditto -c -k --keepParent native/Onoats.app "${out}/Onoats-1.8.0.zip"
( cd "${out}" && shasum -a 256 Onoats-1.8.0.zip > Onoats-1.8.0.zip.sha256 && shasum -a 256 -c Onoats-1.8.0.zip.sha256 )
chk="$(mktemp -d)" && ditto -x -k "${out}/Onoats-1.8.0.zip" "${chk}" && codesign --verify --deep --strict "${chk}/Onoats.app"
codesign -dvvv "${chk}/Onoats.app" 2>&1 | grep '^CDHash='; codesign -dvvv native/Onoats.app 2>&1 | grep '^CDHash='   # must be equal
unzip -l "${out}/Onoats-1.8.0.zip" | grep -E '__MACOSX|\._'   # must print nothing
gh release view v1.8.0 --repo vr000m/onoats-bot --json assets -q '.assets[].name'   # must print nothing
gh release upload v1.8.0 "${out}/Onoats-1.8.0.zip" "${out}/Onoats-1.8.0.zip.sha256" --repo vr000m/onoats-bot
git switch chore/release-upload-signed-app
```

- Back on the branch, record in `## Findings`: the printed requirement, the macOS version, the cdhash, and `lipo -archs` of the app's main executable.
- Rollback: if `shasum -a 256 -c`, `codesign --verify` or the cdhash comparison fails on the downloaded copy, delete both assets with `gh release delete-asset v1.8.0 Onoats-1.8.0.zip --repo vr000m/onoats-bot` and the same for the `.sha256`, then rebuild. A Gatekeeper or Bootstrap failure alone does not pull the assets; it is recorded and the README says so.
- On a Mac that did not build the app, download both files with `gh release download v1.8.0 --repo vr000m/onoats-bot` (and separately once in a browser), run `shasum -a 256 -c`, unpack with `ditto -x -k`, run `codesign --verify --deep --strict`, and compare the cdhash with the one recorded. Record what Gatekeeper does on first open, the exact steps that open it, and whether the browser kept the filename.
- In the clean test environment, with no `~/.local/bin/onoats` present, first record what the app shows (panel text, Start state, Diagnostics hint). Then run the Bootstrap steps above exactly as written, with `onoats[macos]==1.8.0` from PyPI and `init --stt local`. Pass condition: press Start, speak on both branches (mic and system audio), press Stop, and a session file with both `me` and `them` lines lands in `pending/`. That PyPI CLI plus a downloaded app has not been run together, so the README states the steps only after this passes. Also record: whether `uv` was already installed (if not, how the README says to get it); the output of `uv tool dir --bin`; the resolved `pipecat-ai` version (`uv tool list --show-with`); and the Gatekeeper steps that opened the app.
- Commit and push the Findings on this branch. This is the gate for Phase 3.

### Phase 2: `native/release_upload.sh` and tests

**Impl files:** `native/release_upload.sh`
**Test files:** `tests/test_release_upload_script.py`
**Test command:** `uv run pytest tests/test_release_upload_script.py -v`
**Goal:** Every refusal in Requirements fails before anything is uploaded, an upload is reachable only when all gates pass, and no test can reach the real `gh`.

- Write the script in the style of `native/release_install.sh`: `#!/bin/bash`, `set -euo pipefail`, `die()` prefixed `release_upload:`, `script_dir`/`repo_root`, an EXIT trap that removes the failure-path output directory and the round-trip directory, and INT/TERM/HUP exits 130/143. Read the version with PlistBuddy as `release_install.sh` L276 does.
- Tests follow `tests/test_release_install_script.py`: `SCRIPT` path, `pytestmark = skipif(not SCRIPT.exists())`, a minimal `_env()`, a `short_tmp` fixture, `subprocess.run(["bash", SCRIPT, ...])`. There is no module-wide Darwin skip: the argument, tag and git gates run before any macOS tool, and tools are stubbed through the `--selftest` overrides, so they run on the ubuntu CI. Only the cases that need the real `ditto` or `codesign` skip off Darwin.
- Cases, each failing against a script that lacks the gate: bad tag formats (leading `V`, missing `v`, four components, `-rc1`); unknown argument and wrong argument order; `--selftest` without all overrides refuses; a normal run ignores the override variables; a hostile `PATH` entry (a fake `gh` first) is never run. A normal run dies at a gate before any tool call (gate 2 on ubuntu, gate 3 or 4 on a Mac), so those two cases would pass against a script without the guard. Each therefore needs a form that reaches a tool call: a static check that the script has no bare `gh`, `codesign`, `ditto`, `shasum` or `git` call and no `command -v` (runs on every platform), plus a Darwin case with a fake app, a temp repo at the tag and recording fakes first on `PATH`, asserting none is run; missing app; empty app directory with no `Info.plist`; version mismatch; `codesign` failing; dirty tree; `HEAD` not at the tag; tag missing; `gh auth status` failing; `gh release view` failing (reported as unreadable, not missing); release missing; zip-only and sha256-only already present; both present; assets appearing between the first check and the upload; a failing `ditto`; a failing `gh release upload` (no success message, non-zero exit, output directory removed); round-trip cdhash mismatch; `__MACOSX` entry in the zip; `--dry-run` uploads nothing, leaves the output directory, and its zip passes `shasum -a 256 -c`; a full run under `--selftest` calls the stub `gh release upload` once with exactly `--repo vr000m/onoats-bot`, the tag and the two asset paths; printed cdhash and designated requirement; the app tree is byte-identical before and after (hash it); the output directory survives success and is removed on failure; INT, TERM and HUP exit 130, 143 and 143 and remove the failure-path directory; with two gates failing at once, the earlier gate's message is the one printed (one case per adjacent pair); the cheap gates run before the zip is built (a stub `ditto` that records being called is not called when a gate fails).
- Darwin-only cases with the real tools: the fixture app is ad-hoc signed (`codesign -s -`), because an unsigned fixture fails `codesign --verify` and never reaches the zip checks. The zip unpacks to one `Onoats.app` with `_CodeSignature/CodeResources` and an extended attribute preserved (the fixture carries both), which a plain `zip` would not give.

### Phase 3: Documentation

Start this phase only after Phase 1's results are committed and pulled onto this branch. `/conduct` runs Phase 2 only, then stops for Phase 1 to finish.

**Impl files:** `AGENTS.md, native/README.md, docs/installation.md, README.md, CHANGELOG.md`
**Test files:** `tests/test_release_upload_script.py, tests/test_release_meta.py`
**Test command:** `uv run pytest tests/test_release_upload_script.py tests/test_release_meta.py -q`

- `AGENTS.md`, directly after the `/release` paragraph (L117-120): after `/release X.Y.Z` creates the release, run `native/release_upload.sh vX.Y.Z` from the tagged commit on the Mac that holds the signing certificate, after `make -C native rebuild` on that checkout. The workflow cannot attach the app. State the accepted bounds from Review Focus (no smoke receipt, no commit stamp, unbounded tool runs).
- `native/README.md`: a "Publishing the signed build" section next to the `release_install.sh` description (L219). It states what Phase 1 recorded about Gatekeeper and the certificate, and carries the Bootstrap steps (uv, verified download, CLI from PyPI at the matching version, `init` only when no config exists, Gatekeeper, open from `~/Applications`, keep app and CLI on one release and how to upgrade) in that order, as Phase 1 confirmed them, with the Apple Silicon and macOS 14.4+ prerequisites. A result Phase 1 did not confirm is written as "not tested", not as fact. It verifies downloads with `gh release download` or `curl -LO`, then `shasum -a 256 -c`, not a browser download folder.
- `docs/installation.md` is the owner of install modes (its table, L8-12). Add a row for "Downloaded app + PyPI CLI" that points at the `native/README.md` section, and update the sentence that says the app and capturer are built from source. In `README.md`, add a one-line pointer from the Quickstart to that row.
- `CHANGELOG.md` `## [Unreleased]` → `### Added`, in the AGENTS.md changelog shape: a one-line bold headline for the user, maintainer detail in indented sub-bullets, no hard wrap. Record any accepted new signing identity from Phase 1 here.
- Add docs pin cases to `tests/test_release_upload_script.py`: AGENTS.md and `native/README.md` name `native/release_upload.sh`, and the asset-name pattern in both matches the one the script builds. Also pin the Bootstrap text: the `native/README.md` section contains the `uv tool install 'onoats[macos]==` line, every extra it names exists in `pyproject.toml`, the CLI path it names equals the Swift default in `RecorderModel.swift`, and `docs/installation.md` names the `native/README.md` section.

## Technical Specifications

### Files to Modify
- `AGENTS.md` - release note after L117-120.
- `native/README.md` - publishing section; keep the L12-15 "self-signed only" callout accurate.
- `docs/installation.md` and `README.md` - the downloaded-app install mode and a Quickstart pointer.
- `CHANGELOG.md` - Unreleased `### Added` entry.

### New Files to Create
- `native/release_upload.sh` - the upload gate and uploader.
- `tests/test_release_upload_script.py` - stubbed-tool tests and docs pins.

### Architecture Decisions
- The script is local and not a CI job, because the signing certificate lives in a login keychain.
- It lives next to `release_install.sh` and reuses its conventions, but does not call it: upload needs no smoke, identity receipt or install. No tag argument is added to `release_install.sh`; the two scripts stay independent.
- Decision (grilled): tool resolution. The script uses absolute tool paths and a script-set `PATH` and finds `gh` only in `/opt/homebrew/bin` or `/usr/local/bin`. Tests replace tools only through `--selftest` overrides, and a hostile-`PATH` test pins that a normal run ignores the caller's `PATH`. Runs are unbounded, an accepted bound for an interactive script. This follows `release_identity.py`, which pins `/usr/bin/codesign` and `/usr/bin/ditto`.
- Decision (grilled): identity. The script prints the app's cdhash and designated requirement via `codesign` as display only. It does not use `release_identity.py`, `install_staged.py release-identity` or a smoke receipt, because the 1.8.0 tag predates the install script and receipts live in `$TMPDIR` on the installing Mac. The round-trip check proves the zip is the bundle that was verified.
- Decision (grilled): no `release_check.sh` in the script or in Phase 1. It is the pre-tag gate and would need uv, mlx and Swift on the uploading Mac and would write build outputs. The script checks only what an upload can break: tag, `HEAD`, clean tree, version, signature, round trip and release state.
- Decision (grilled): certificate identity. Phase 1 compares the designated requirement with the first Mac's installed app before uploading, and stops on a mismatch until the first Mac's certificate is imported and the app rebuilt, or a new identity is explicitly accepted and recorded. The script only prints the requirement, because it has no reference value to compare against.
- The output directory is a fresh `mktemp -d` kept on success and removed on failure; there is no `--out` argument.

### Dependencies
- `gh` (GitHub CLI) logged in with permission to upload release assets, installed at `/opt/homebrew/bin` or `/usr/local/bin`. Version not pinned or checked.
- macOS system tools `codesign`, `ditto`, `shasum`, `git` and PlistBuddy. No Python dependency changes (`pyproject.toml`: `requires-python >=3.12`, `hatchling>=1.27`, `pytest>=8`, `ruff>=0.15,<0.16`).

### Integration Seams

| Seam | Writer (task) | Caller (task) | Contract |
|------|---------------|---------------|----------|
| Asset names | Phase 1 manual commands | `release_upload.sh`, README text, pin tests | `Onoats-X.Y.Z.zip` and `.zip.sha256` in all four, so a later script run matches the hand-uploaded 1.8.0 |
| Version gate | `release_check.sh` (pre-tag, version surfaces at the commit) | `release_upload.sh` (built app's plist) | The tag passed the pre-tag gate; the script checks the built bundle's version equals the tag's |
| `/release` skill | `/release X.Y.Z` creates the release | `release_upload.sh` | The release must exist first; the script refuses otherwise |
| Phase 1 → Phase 3 | Phase 1 Findings (committed on this branch) | Phase 3 README text | Phase 3 states only what Phase 1 recorded |

## Testing Notes

### Test Approach
- Stubbed `gh`, `codesign`, `ditto`, `git` and PlistBuddy through the `--selftest` overrides, with a fixture bundle, as in Phase 2. No test calls the network or the real certificate, and none can reach the real `gh`.
- Real-tool cases (Darwin only): the `ditto` round trip with the fixture's `_CodeSignature/CodeResources` and extended attribute.
- Manual: the Phase 1 download and Gatekeeper check on a Mac that did not build the app. A real `--dry-run` of the script against a real build happens at the next release tag, before the real upload, because v1.8.0 does not contain the script and already carries the assets.

### Edge Cases to Test
- Tag with a leading `V`, a missing `v`, four components, or a suffix such as `-rc1`.
- App version `1.8.0` against tag `v1.8.00`.
- A directory named `Onoats.app` that is empty or has no `Info.plist`.
- One of the two assets already present, and assets appearing between the check and the upload.

## Open Questions

- **Gatekeeper.** What does a browser-downloaded, self-signed, un-notarized `Onoats.app` do on the current macOS, and what exact steps open it (`xattr -dr com.apple.quarantine`, or System Settings → Privacy & Security → Open Anyway)? Phase 1 answers it. Notarization needs a paid Developer ID and is out of scope (`native/README.md` L12-15), but this decides whether a download is usable by anyone but the maintainer.
- **Older releases (assumption).** The claim that a rebuilt old tag gives a different cdhash and app-tree hash is unverified. A check, optional and not blocking: rebuild `v1.7.1` on the first Mac and compare `make -C native cdhash` and `app-tree-hash` with `~/Applications/Onoats.app`, a 1.7.1 build. If they match, older releases could be backfilled.
- **Version-skew guard and Diagnostics hint.** The app does not check that the CLI version equals its own, and its Diagnostics hint names a checkout-only command. A Swift change (a version check, and a hint naming `uv tool install 'onoats[macos]'`) would fix both. Out of scope here, since it touches the signed bundle and its harness tests; the README documents the manual steps instead.
- **uv behaviour (unverified assumption).** The bin-directory order (`UV_TOOL_BIN_DIR`, `XDG_BIN_HOME`, `XDG_DATA_HOME`) and whether `uv tool upgrade` honours an `==` pin come from memory of uv's documentation, not from a check. Phase 1 records `uv tool dir --bin` and the README says to reinstall rather than upgrade.
- **Cdhash and requirement in the release.** The default is to print them and not upload them. Publishing them in a third asset would let a user compare, but it needs a trust story the self-signed setup does not have.
- **Stamping the source commit into the bundle** so the script can prove the app was built from the tag. Out of scope here; the version match is the accepted bound.

## Acceptance Criteria

- The v1.8.0 release carries `Onoats-1.8.0.zip` and `Onoats-1.8.0.zip.sha256`. Evidence in `## Findings`: a copy fetched with `gh release download` passes `shasum -a 256 -c`, unpacks with `ditto -x -k`, passes `codesign --verify --deep --strict`, and has the cdhash recorded before the upload.
- `native/release_upload.sh` refuses each case in Requirements before uploading, and every refusal has a test that runs on the ubuntu CI unless it needs the real `ditto` or `codesign`.
- `uv run pytest tests/test_release_upload_script.py tests/test_release_meta.py -q` passes, with `uv run ruff format` and `uv run ruff check` clean.
- `python3 scripts/check_review_markers.py` passes.
- AGENTS.md, `native/README.md` and CHANGELOG describe the upload step and the accepted bounds. Any Gatekeeper or certificate result Phase 1 did not confirm is written as "not tested". The `native/README.md` wording matches the Phase 1 Findings.
- `## Findings` records a run of the Bootstrap steps in a clean environment (a fresh user account or a third Mac) with the downloaded 1.8.0 app and the PyPI `onoats[macos]==1.8.0` CLI. It passes when Start, speech on both branches and Stop leave a session file with `me` and `them` lines in `pending/`. `native/README.md` and `docs/installation.md` state only the steps that run confirmed.
- The first real run of the script happens at the next release, starting with `--dry-run`.
- Code reviewed and approved.

<!-- reviewed: 2026-12-19 @ 4f081904f102ccc8652934a987c919b5c54944de -->

<!-- /review-plan writes the marker line above. Everything below is the workspace: edits here do NOT invalidate the marker. -->

## Progress

- [ ] Phase 1: One-off upload of 1.8.0 from the Mac that builds it (manual)
- [ ] Phase 2: `native/release_upload.sh` and tests
- [ ] Phase 3: Documentation

## Findings

- 2026-12-18 `/review-plan` (run 20261218T103253): 37 findings, none Critical, none waived. Four were grilled and accepted as proposed: tool resolution, identity source, no `release_check.sh` in the script, and gating on the designated requirement before upload. The rest were folded into the plan above.
- 2026-12-18 `/review-plan` (run 20261218T162726, lenses only: architecture, sequencing, spec-and-testing, assumptions, codebase-claims; 29 findings, none Critical; the Contradiction Pass and reconcile step were not run). All folded into the plan above: Bootstrap rewritten (uv, verified download, shim location and `cliPath`, `init --stt local` only without a config, Gatekeeper before first open, upgrade by reinstall), a named clean test environment, Phase 1 rollback and prerequisites, vacuous Phase 2 cases fixed, HUP and gate-order tests, `docs/installation.md` and the README pointer in Phase 3.
- (append Phase 1 results here: designated requirement, macOS version, Gatekeeper outcome, filename kept by the browser)

## Issues & Solutions

## Final Results

### Summary
(fill when complete)
