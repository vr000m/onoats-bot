# Task: Attach the signed Onoats.app to GitHub releases

**Status**: Not Started
**Component**: release, macos, packaging
**Plan format**: 2
**Assigned to**: Varun Singh
**Priority**: Medium
**Branch**: chore/release-upload-signed-app (Phase 1); `docs/release-upload-signed-app`, cut from `main` after the 1.8.1 release, carries the manual step's Findings and Phase 2
**Created**: 2026-12-18
**Completed**: YYYY-MM-DD (fill when done)

## Objective

Publish the locally built and signed `Onoats.app` as a zip plus SHA-256 file on the matching GitHub release, by a local script run on the maintainer's Mac. The first release to carry the app is 1.8.1, the next version. The script (Phase 1) lands on `main` before the 1.8.1 release commit, so it is inside the `v1.8.1` tag, and the 1.8.1 upload is its first real run, after a `--dry-run`. Documentation (Phase 2) follows once the upload and the clean-machine checks have run.

## Context

- The v1.8.0 GitHub release has no assets and stays that way: the first release to carry the app is 1.8.1. `.github/workflows/release.yml` (trigger `push: tags: ["v*"]`, top-level `permissions: contents: read`) builds and publishes the wheel to PyPI and never touches a GitHub release. The release itself is created afterwards by `/release X.Y.Z` (AGENTS.md, "Releasing to PyPI").
- The app is signed locally. `native/Makefile` signs with `IDENTITY ?= Code Signing` (L46), a self-signed certificate made by `make -C native cert`, with `--timestamp=none` and no hardened runtime (`sign:` L163-169). `native/README.md` L12-15 says "Build-from-source + self-signed only. No notarization". The GitHub runners cannot sign, so the upload is local.
- "The first Mac" is the maintainer's main Mac: it holds this checkout, the signing certificate and the installed app. Both copies there (`~/Applications/Onoats.app` and the gitignored `native/Onoats.app`) read 1.8.0 (built 2026-12-17); re-read both before Phase 1 and correct this line if they differ. 1.8.1 is not tagged: `pyproject.toml`, the `uv.lock` onoats entry and `native/onoats-menubar/Info.plist` still read 1.8.0 on `main`. Once 1.8.1 is tagged, it is built on a second Mac (the build Mac) from the `v1.8.1` tag, by the manual step.
- No surviving signed build exists for releases before 1.8.0. The assumption is that rebuilding an old tag gives a different signature, cdhash and app-tree hash from what shipped (a cdhash covers only the CodeDirectory, so a deterministic build signed by the same certificate might reproduce it). That assumption is why older releases are out of scope. See Open Questions for the check.
- The zip carries only the SwiftUI app and the embedded capturer, no Python. Start runs `~/.local/bin/onoats bot` (`native/README.md` "Phase 5b"; override with the `cliPath` default). On a Mac without that file the downloaded app shows "Recorder unavailable", a Start is refused (`RecorderModel.swift`: `canSpawnRecorder` and the launch guard both require `cliAvailable`), and Settings → Diagnostics points at `make -C native install-cli`, which needs a repo checkout. Nothing bootstraps the CLI, so the published build is usable only after the CLI is installed from PyPI (see Bootstrap below).
- `native/release_install.sh` (PRs #60 and #61, merged after the v1.8.0 tag and so inside the v1.8.1 tag) does identity, smoke and install, but takes no tag argument, never compares the app version with a tag and uploads nothing. After the 1.8.1 release commit, `native/onoats-menubar/Info.plist` reads 1.8.1 on `main` until the next bump, so a version check cannot tell a tag build from a later `main` build.

## Requirements

- Asset names are fixed: `Onoats-X.Y.Z.zip` and `Onoats-X.Y.Z.zip.sha256`. The `.sha256` file is written by running `shasum -a 256 Onoats-X.Y.Z.zip` from the output directory, so its content is exactly `<64 hex>  Onoats-X.Y.Z.zip` with no path, and `shasum -a 256 -c` verifies it when both files sit in one directory under those names.
- The zip is made with `ditto -c -k --keepParent --norsrc --noextattr --noqtn`. The flags keep the code signature (it lives in `_CodeSignature` and the Mach-O files) and drop extended attributes, resource forks and quarantine, so the zip has no `._*` AppleDouble entries. PKZip has no field for an extended attribute, so plain `ditto -c -k --keepParent` writes one `._*` entry per attributed file (21 on a real build, from `com.apple.provenance`), and a plain `zip` is not allowed. An extended attribute does not survive the zip, by design.
- Script: `native/release_upload.sh [--selftest] vX.Y.Z [--dry-run]`. `--selftest` is accepted only as the first argument, and any other argument or order is refused. This follows the argument guard of `release_install.sh` L47-49, which accepts `--selftest-config` and `--selftest-duplicates`; the upload script has the single flag `--selftest`. `--dry-run` runs every gate, including gate 6 and its second asset listing, and builds and verifies the zip and checksum, but skips `gh release upload`.
- The script checks, in this order, cheap gates first, each with its own `die` message and a non-zero exit. Argument and `--selftest` override checks come before gate 1.
  1. the tag matches `^v[0-9]+\.[0-9]+\.[0-9]+$`;
  2. every tool resolves (see Tool resolution below);
  3. `native/Onoats.app` exists and its `CFBundleShortVersionString` equals the tag's version;
  4. the tag exists, `HEAD` is its commit (`git rev-parse vX.Y.Z^{commit}`, so an annotated tag dereferences) and the git tree is clean;
  5. `codesign --verify --deep --strict` passes on the app;
  6. `gh auth status --hostname github.com` succeeds, and `gh release view vX.Y.Z --repo vr000m/onoats-bot --json assets` succeeds and lists neither asset. Every non-zero result of the view is one message, "could not read the release (missing, wrong repo or not logged in)" plus the first line of `gh`'s stderr: `gh` 2.108.0 exits 1 both for a missing release and for bad credentials, and only the stderr wording differs, so the script does not try to tell them apart. A passing `gh auth status` does not prove write access; `gh release upload` is the first proof of that.
- Then the script builds the zip in the output directory and verifies it before writing the checksum: unpack it with `ditto -x -k` into a fresh temporary directory, run `codesign --verify --deep --strict` on the copy, require the copy's cdhash to equal the source app's, and list the archive with `/usr/bin/zipinfo -1` (reading the archive, since `ditto -x -k` folds AppleDouble entries into attributes) and require no `__MACOSX` or `._*` entry. It writes the `.sha256` file and checks it with `shasum -a 256 -c`. It lists the release assets again immediately before uploading and refuses if either is now present.
- `gh` is always called with `--repo vr000m/onoats-bot`. There is no `--clobber`: a published checksum must never change under a downloader, so a re-upload means deleting the asset by hand. If `gh release upload` fails, one of the two assets may already be public: the script lists the assets again, prints the `gh release delete-asset` command for each one now present, and keeps the output directory.
- The script does not run `scripts/release_check.sh`. That script is the pre-tag gate (AGENTS.md: run before pushing any release tag), so the tagged commit has already passed it, and rerunning it would need uv, the diarization extra and a Swift toolchain on the uploading Mac and would write build outputs.
- Tool resolution: the script ignores the caller's `PATH`. It calls `/usr/bin/codesign`, `/usr/bin/ditto`, `/usr/bin/shasum`, `/usr/bin/git`, `/usr/bin/zipinfo` and `/usr/libexec/PlistBuddy` by absolute path and finds `gh` only at `/opt/homebrew/bin/gh` or `/usr/local/bin/gh`. It sets its own `PATH` (`/usr/bin:/bin`) for child processes.
- `--selftest` is the only way tools can be replaced. It requires every one of `ONOATS_UPLOAD_GH`, `ONOATS_UPLOAD_CODESIGN`, `ONOATS_UPLOAD_DITTO`, `ONOATS_UPLOAD_SHASUM`, `ONOATS_UPLOAD_GIT`, `ONOATS_UPLOAD_PLISTBUDDY`, `ONOATS_UPLOAD_ZIPINFO`, `ONOATS_UPLOAD_APP` and `ONOATS_UPLOAD_OUT` and refuses to run if any is missing, so a selftest can never reach the real `gh`, whatever is on `PATH`. A normal run reads none of these variables.
- Output directory: always a fresh `mktemp -d` (no `--out`). It is kept on success, on `--dry-run` and on an upload failure, and its path printed; every other failure removes it. The round-trip temporary directory is always removed. Under `--selftest` the output directory comes from `ONOATS_UPLOAD_OUT`.
- The script reads the app and the repo, writes only the output directory and its temporary round-trip directory, and calls `gh`. It never touches the app bundle, signals a process or installs anything. INT, TERM and HUP exit 130, 143 and 143.
- The script prints the zip path, its SHA-256, and the app's cdhash and designated requirement (`codesign -dvvv` and `codesign -dr -`). That is display only, not a gate: the script has no reference requirement to compare against.

### Bootstrap on a Mac that only downloaded the app

The upload script installs nothing. The steps below are what the manual step runs on a clean user account and records; Phase 2 puts them in `docs/installation.md` for a user without a checkout. Prerequisites: Apple Silicon and macOS 14.4+ (the zip takes the build Mac's architecture, and the `macos` extra pulls `mlx-whisper`, which needs Apple Silicon), plus `uv`.

0. Install `uv` if it is missing. The docs state how, from what the manual step records.
1. Download both assets and verify them. `gh release download vX.Y.Z --repo vr000m/onoats-bot` needs `gh` installed and logged in; `curl -LO https://github.com/vr000m/onoats-bot/releases/download/vX.Y.Z/Onoats-X.Y.Z.zip` (and the same URL ending `.zip.sha256`) needs neither. Then run `shasum -a 256 -c Onoats-X.Y.Z.zip.sha256` and unpack with `ditto -x -k`. Do not use a browser download folder.
2. Install the CLI at the app's release version: `uv tool install 'onoats[macos]==X.Y.Z'`. The `macos` extra is required for the app and the in-process Whisper backend; the README Quickstart's bare `uv tool install onoats` is the PortAudio path for other platforms (`docs/installation.md`). The shim lands in `uv tool dir --bin`, which is `~/.local/bin` only while `UV_TOOL_BIN_DIR`, `XDG_BIN_HOME` and `XDG_DATA_HOME` are unset. The app invokes only `~/.local/bin/onoats` (or the `cliPath` default), so if `uv tool dir --bin` prints another directory, run `defaults write net.varunsingh.onoats cliPath <that dir>/onoats`. The command names no Python: `requires-python` is `>=3.12` with no upper bound and CI gates 3.12 and 3.13, so the manual step records which interpreter uv chose, and the docs name one only if it is confirmed. The `diarization` extra alone gives no speaker labels: `_preflight_diarization` also needs the websocket STT backend, cached weights and the flag on, and fails Start otherwise. The docs do not recommend it for this path.
3. Create `config.toml` only if it is missing, with `~/.local/bin/onoats init --stt local` (the full path, since a fresh shell may not have `~/.local/bin` on `PATH`; `uv tool update-shell` fixes that). `init` on an existing config re-reads it and rewrites the file, so never run it over one. `--stt local` selects in-process Whisper-MLX, the one backend that needs no STT server or API key; it downloads its model on first use.
4. Gatekeeper: the docs give the exact steps the manual step records for opening a quarantined, self-signed app, one set per download path (see Review Focus), and they come before the first open. Until the manual step confirms them, the docs say "not tested".
5. Move `Onoats.app` to `~/Applications` and open it from Finder, so macOS makes the app its own TCC responsible process. The mic and system-audio prompts appear on the first Start.
6. Keep the CLI and app on the same release. The Swift and Python contracts are parity-tested per release (onoats code only: a PyPI install resolves pipecat and `pipecat-local-stt-server` fresh, not from `uv.lock`), and nothing in the app checks that the two versions match, so a mismatch is unsupported. To upgrade, reinstall with the new pin and every extra already installed (`uv tool install --force 'onoats[macos]==X.Z.W'`: a reinstall drops any extra it does not repeat) and replace the app. Whether `uv tool upgrade` moves past an `==` pin is not tested; the docs say to reinstall.

The `uv tool install` line is not run by the app and not by `release_upload.sh`. A source build (`make -C native install`) installs an editable CLI instead and is a separate path.

## Review Focus

- Gatekeeper: a zip downloaded in a browser is quarantined. Whether a `gh release download` or `curl` copy is quarantined is not known. The expectation, to be confirmed in the manual step and not yet verified, is that an app signed with a self-signed certificate is refused without a normal "Open" button. For each of the `gh`, `curl` and browser copies the manual step records `xattr -p com.apple.quarantine` on the zip and on the unpacked app, the first-open result and the steps that open it, plus `sw_vers -productVersion` of the Mac that downloaded. The docs workaround goes in only after it is confirmed, one set of steps per path.
- TCC identity: mic and system-audio grants key on the designated requirement, which derives from the signing certificate (`native/README.md` L14-33). A build signed with another self-signed certificate asks for the grants again. The manual step therefore compares the requirement before uploading, and `--clobber` is not allowed.
- Identity binding is deliberately weaker than the install path. The upload script does not use `release_identity.py` or a smoke receipt, so a published zip may not have passed the installed-app smoke. The round-trip check proves only that the zip holds the bundle that was verified. The `HEAD` gate does not prove `native/Onoats.app` was built from the tag either: the bundle records no commit, so the version match is the only binding.
- Process boundary (AGENTS.md checklist): argv only, no shell, absolute tool paths, a script-set `PATH`, loud failure with a non-zero exit. Runs are not bounded: macOS bash has no `timeout`, and `gh`, `codesign` and `ditto` run unbounded in an interactive script. This is an accepted bound.
- Accepted bounds: nothing triggers the upload step except one sentence in AGENTS.md (a release without assets is the silent default; `scripts/release_check.sh` does not warn), and the script is locked to the tag it uploads, so a script fix made after the tag cannot run against that tag. The hand-typed commands stay in the `native/README.md` publishing section as the fallback.

## Architecture & Call Flow

```text
maintainer's Mac (Phase 1 merged to main first)
  release commit (version on 3 surfaces) -> scripts/release_check.sh vX.Y.Z <commit> -> push tag vX.Y.Z
      -> release.yml (GitHub runner): suite, wheel, PyPI after `pypi` approval
  /release X.Y.Z -> GitHub release created from CHANGELOG, no assets
build Mac (holds the first Mac's "Code Signing" identity, detached at vX.Y.Z)
  make -C native rebuild -> native/Onoats.app
  native/release_upload.sh vX.Y.Z [--dry-run]
      gates 1-6 -> ditto zip -> round trip (ditto -x, codesign, cdhash, zipinfo) -> shasum
      -> gh release list assets again -> gh release upload (zip + .sha256)
downloader Mac (clean account)
  gh release download | curl | browser -> shasum -c -> ditto -x -> Gatekeeper open steps
  uv tool install 'onoats[macos]==X.Y.Z' -> onoats init --stt local
  ~/Applications/Onoats.app -> spawns ~/.local/bin/onoats bot (AUDIO_SOURCE=socket, capturer bin set by the app)
```

## Implementation Checklist

Order: Phase 1 (driven by `/conduct`, run without `--autonomous` so it hands back after the phase) → merge its PR to `main` → the 1.8.1 release (release commit, pre-tag gate, tag, PyPI approval, `/release 1.8.1`) → the manual step, whose Findings are committed on a new branch `docs/release-upload-signed-app` cut from `main` (this branch is merged by then) → Phase 2 on that same branch. The manual step is not a `### Phase` heading because `/conduct` walks `### Phase N` headings in document order and has no phase selector.

### Phase 1: `native/release_upload.sh` and tests

**Impl files:** `native/release_upload.sh`
**Test files:** `tests/test_release_upload_script.py`
**Test command:** `uv run pytest tests/test_release_upload_script.py -v`
**Goal:** Every refusal in Requirements fails before anything is uploaded, an upload is reachable only when all gates pass, and no test can reach the real `gh`.

- Write the script in the style of `native/release_install.sh`: `#!/bin/bash`, `set -euo pipefail`, `die()` prefixed `release_upload:`, `script_dir`/`repo_root`, an EXIT trap that removes the failure-path output directory and the round-trip directory, and INT/TERM/HUP exits 130/143/143. Read the version with PlistBuddy as `release_install.sh` L276 does.
- Tests follow `tests/test_release_install_script.py`: `SCRIPT` path, `pytestmark = skipif(not SCRIPT.exists())`, a minimal `_env()`, a `short_tmp` fixture, `subprocess.run(["bash", SCRIPT, ...])`. There is no module-wide Darwin skip: the argument, tag, git and `--selftest` gates run before any macOS tool, and tools are stubbed through the `--selftest` overrides, so they run on the ubuntu CI. Only the cases that need the real `ditto` or `codesign` skip off Darwin. `repo_root` derives from the script's own location, so a test that needs its own repo copies the script into `<tmp>/native/`.
- Argument and override cases: bad tag formats (leading `V`, missing `v`, four components, `-rc1`); no argument; unknown argument and wrong argument order; `--selftest` with every override but one set, once per variable (parametrized over the nine names in Requirements), asserting the stub `gh` log stays empty; an override naming a missing file and one naming a non-executable file (gate 2 under `--selftest`); gate 2 on a normal run on ubuntu (`/usr/bin/ditto` is absent) asserting its message.
- Normal-run isolation: a static check that the script has no bare `gh`, `codesign`, `ditto`, `shasum`, `git` or `zipinfo` call and no `command -v`, that every tool variable comes only from its absolute literal, and that every `ONOATS_UPLOAD_` reference sits inside the `--selftest` block (runs on every platform). One Darwin case copies the script into a temp repo, sets the override variables and a hostile `PATH` entry (recording fakes first), runs a normal `v0.0.0 --dry-run` against an unsigned fixture app, and asserts the run dies at gate 5 and that no fake ran. That form never reaches the real `gh` (gate 6 comes after gate 5), so the proof that a normal run ignores the overrides and `PATH` rests on the static checks plus this case. A normal run with `ONOATS_UPLOAD_APP` pointing at a valid fixture still reports the missing `native/Onoats.app`.
- Gate cases, each failing against a script that lacks the gate: missing app; empty app directory with no `Info.plist`; `Info.plist` without `CFBundleShortVersionString`; version mismatch, including app `1.8.1` against tag `v1.8.01`; `codesign` failing. Gate 4 runs against the real `git` on a temp repo (works on the ubuntu CI) for an annotated tag, a lightweight tag, `HEAD` one commit after the tag, an untracked file, a modified tracked file and no tag; if a stub `git` is used instead, assert its recorded argv contains `vX.Y.Z^{commit}`. Gate 6: `gh auth status` failing; `gh release view` failing for any reason (one message, no separate "missing" case); zip-only, sha256-only and both assets present; `--dry-run` with an asset present and with `gh auth status` failing (a dry run must still stop); assets appearing between the first check and the upload.
- Build and verify cases: a failing `ditto -c`; a failing `ditto -x`; a stub `codesign` that passes on the app and fails on the round-trip copy; round-trip cdhash mismatch; a `._*` entry alone and a `__MACOSX` entry alone in the stub zip listing; the checksum self-check failing. Each asserts no upload call, a non-zero exit and a removed output directory.
- Upload cases: a full run under `--selftest` calls the stub `gh release upload` once with exactly `--repo vr000m/onoats-bot`, the tag and the two asset paths, and every `gh release` call carries `--repo vr000m/onoats-bot`; stdout carries the zip path, its SHA-256, the cdhash and the designated requirement; the `.sha256` content is exactly `<64 hex>  Onoats-X.Y.Z.zip` and still verifies after both files are copied elsewhere and the output directory is deleted; a failing `gh release upload` gives a non-zero exit, no success message, a second asset listing, the delete command printed for any asset present, and the output directory kept; `--dry-run` uploads nothing, leaves the output directory and its zip passes `shasum -a 256 -c`; the app tree is byte-identical before and after (hash it); the round-trip directory is gone after every outcome; `scripts/release_check.sh` is never called.
- Script-set `PATH`: under `--selftest` a stub records its own `PATH`; assert it equals `/usr/bin:/bin` and excludes the hostile directory.
- Signals: INT, TERM and HUP exit 130, 143 and 143 and remove the failure-path directory. A stub tool writes a ready marker, waits for a release file, then exits 0 (bash runs a trap only after the foreground child exits, so a stub that blocks forever would hang the test); the test sends the signal after the marker appears, then writes the release file.
- Gate order: with two gates failing at once, the earlier gate's message is the one printed (one case per adjacent pair, including gates 1-2 and 2-3, and the override check before gate 1); the cheap gates run before the zip is built (a stub `ditto` that records being called is not called when a gate fails).
- Darwin-only cases with the real tools: the fixture app is ad-hoc signed (`codesign -s -`), because an unsigned fixture fails `codesign --verify` and never reaches the zip checks. The real `ditto -c -k --keepParent --norsrc --noextattr --noqtn` zip of a fixture carrying `_CodeSignature/CodeResources` and a user extended attribute unpacks to one `Onoats.app` with no `._*` entry, passes `codesign --verify --deep --strict` and has the source's cdhash; plain `ditto -c -k --keepParent` of the same fixture does write a `._*` entry (this pins why the flags exist).
- Merge: this phase ships as its own PR from this branch. It must be on `main` before the 1.8.1 release commit, so the script is inside the `v1.8.1` tag.

### Manual step: upload 1.8.1 and verify it on a clean Mac

Not a `/conduct` phase. Runs after Phase 1 is on `main` and 1.8.1 is released. The Mac that runs it commits all of its results to this plan's `## Findings` (see the last bullet).

Prerequisites, checked before anything else:

- 1.8.1 is released: the release commit (version on all three surfaces, `CFBundleVersion` incremented) passed `scripts/release_check.sh v1.8.1 <commit>`, `v1.8.1` is tagged and pushed, the `pypi` environment approval was given so `onoats==1.8.1` is on PyPI (the Bootstrap run installs it), and `/release 1.8.1` created the GitHub release. Phase 1 is on `main`, so `native/release_upload.sh` is in the `v1.8.1` tree.
- On the first Mac, before the build starts and before the 1.8.1 release commit: run `codesign -dr - ~/Applications/Onoats.app 2>&1 | grep '^designated =>'`, record the result in `## Findings` on this branch with the macOS version, and merge it with Phase 1's PR. The `v1.8.1` tree then carries it, so the build Mac reads it with `grep 'designated =>' docs/dev_plans/20261218-chore-release-upload-signed-app.md` while detached at the tag.
- On the build Mac: a clean clone of this repo; the "Code Signing" identity in the login keychain; `gh` logged in with write access to `vr000m/onoats-bot`. The certificate must be the first Mac's certificate, imported, not a new `make cert`, or the requirement will differ. No step in the repo exports or imports it (`native/make_cert.sh` only creates one), so record the exact export on the first Mac and `security import <file> -T /usr/bin/codesign` on the build Mac in `## Findings`. `security find-identity -p codesigning | grep -c '"Code Signing"'` must print `1` on the build Mac before the rebuild: two identities with that name make `codesign --sign "Code Signing"` ambiguous.
- A clean test environment for the Bootstrap run: a freshly created macOS user account on the first Mac, or a third Mac. It has no `~/.local/bin/onoats`, no `$XDG_CONFIG_HOME/onoats` and no TCC grants for the bundle id, and it leaves the first Mac's installed app, uv tool and config untouched. Record which one was used.

```sh
security find-identity -p codesigning | grep -c '"Code Signing"'   # must print 1
gh auth status --hostname github.com
git fetch --tags
git switch --detach v1.8.1
make -C native rebuild
native/release_upload.sh v1.8.1 --dry-run
```

- Always rebuild on the detached `v1.8.1` checkout. Do not reuse an existing app: its source cannot be checked.
- The dry run prints the zip path, the SHA-256, the cdhash and the designated requirement. Write the cdhash to `cdhash-build.txt` next to the zip and compare the requirement with the first Mac's line in `## Findings`. If they differ, stop. Either import the first Mac's certificate and rebuild, or explicitly accept the new identity and record that in `## Findings` (the CHANGELOG line waits for Phase 2). Nothing is uploaded before this passes.

```sh
native/release_upload.sh v1.8.1
git switch -c docs/release-upload-signed-app origin/main
```

- On `docs/release-upload-signed-app` (the branch Phase 2 continues on), record in `## Findings`: the printed requirement, the macOS version, the cdhash, and `lipo -archs` of the app's main executable.
- Rollback: if `shasum -a 256 -c`, `codesign --verify` or the cdhash comparison fails on the downloaded copy, delete both assets with `gh release delete-asset v1.8.1 Onoats-1.8.1.zip --repo vr000m/onoats-bot` and the same for the `.sha256`, then rebuild. A Gatekeeper or Bootstrap failure alone does not pull the assets; it is recorded and the docs say so.
- On a Mac that did not build the app, download both files with `gh release download v1.8.1 --repo vr000m/onoats-bot`, with `curl -LO` and (separately, once) in a browser. For each copy: run `shasum -a 256 -c`, unpack with `ditto -x -k` (or Archive Utility for the browser copy), run `codesign --verify --deep --strict`, compare the cdhash with `cdhash-build.txt`, and record `xattr -p com.apple.quarantine` on the zip and on the unpacked app, what Gatekeeper does on first open, the exact steps that open it, whether the browser kept the filename, and `sw_vers -productVersion`.
- In the clean test environment, run the Bootstrap steps above exactly as written, with `onoats[macos]==1.8.1` from PyPI and `init --stt local`. Pass condition: press Start, speak on both branches (mic and system audio), press Stop, and a session file with both `me` and `them` lines lands in `pending/`. That PyPI CLI plus a downloaded app has not been run together, so the docs state the steps only after this passes. Also record: whether `uv` was already installed (if not, how the docs say to get it); the output of `uv tool dir --bin`; the interpreter uv chose (`uv tool list --show-python --show-extras`); the resolved `pipecat-ai` version (`uv pip show pipecat-ai --python "$(uv tool dir)/onoats/bin/python"`; `uv tool list --show-with` lists only `--with` packages and would be empty); and the Gatekeeper steps that opened the app.
- Afterwards, on the same account, record what the app shows with no CLI (panel text, Start state, Diagnostics hint): run `uv tool uninstall onoats` or point `cliPath` at a missing file. This comes after the Bootstrap run because showing the app needs the download, the Gatekeeper steps and the first open, which are Bootstrap steps 1, 4 and 5.
- Record the real `gh release view v1.8.1 --repo vr000m/onoats-bot --json assets` output in `## Findings`; Phase 2 can use its shape as the test fixture.
- Order of writes: the first Mac pushes its Findings first (it is in the `v1.8.1` tree, above). After that, one Mac, the one that ran the upload, commits every later result to `docs/release-upload-signed-app` (the other Macs send it their notes), with `git pull --rebase` before each push. Commit and push the Findings; this is the gate for Phase 2.

### Phase 2: Documentation

Runs on `docs/release-upload-signed-app`, which the manual step created from `origin/main` after the 1.8.1 release, so it already holds the release commit. Before the first docs edit, confirm `## [Unreleased]` sits above `## [1.8.1]` in `CHANGELOG.md`. Locate every insertion point by content, not by the line numbers below, which drift once `main` moves.

**Impl files:** `AGENTS.md, native/README.md, docs/installation.md, README.md, CHANGELOG.md`
**Test files:** `tests/test_release_upload_script.py, tests/test_release_meta.py`
**Test command:** `uv run pytest tests/test_release_upload_script.py tests/test_release_meta.py -q`

- `AGENTS.md`, directly after the `/release` paragraph (L117-120 today): after `/release X.Y.Z` creates the release, run `native/release_upload.sh vX.Y.Z --dry-run` and then without the flag, from the tagged commit on the Mac that holds the signing certificate, after `make -C native rebuild` on that checkout, and compare the printed designated requirement with the one in the plan's `## Findings` before the real upload. The workflow cannot attach the app. State the accepted bounds from Review Focus (no smoke receipt, no commit stamp, unbounded tool runs, no trigger, locked to the tag).
- `docs/installation.md` owns install modes (its table, L7-11 today, and one section per mode). Add a row and a section "Downloaded app + PyPI CLI" that carries the Bootstrap steps (uv, verified download per path, CLI from PyPI at the matching version, `init` only when no config exists, Gatekeeper per path, open from `~/Applications`, keep app and CLI on one release and how to upgrade) in that order, as the manual step confirmed them, with the Apple Silicon and macOS 14.4+ prerequisites. A result the manual step did not confirm is written as "not tested", not as fact. It verifies downloads with `gh release download` or `curl -LO`, then `shasum -a 256 -c`, not a browser download folder. Update the sentence that says the app and capturer are built from source.
- `native/README.md`: a "Publishing the signed build" section next to the `release_install.sh` description (L219 today) for the maintainer side: what the script checks, the certificate (what Findings recorded about export and import, the requirement comparison), the hand-typed upload commands as the fallback if the script cannot run against a tag, and a pointer to the `docs/installation.md` section. Keep the L12-15 "self-signed only" callout accurate. In `README.md`, add a one-line pointer from the Quickstart to the new install row.
- `CHANGELOG.md` `## [Unreleased]` → `### Added`, in the AGENTS.md changelog shape: a one-line bold headline for the user, maintainer detail in indented sub-bullets, no hard wrap. Record any accepted new signing identity from the manual step here.
- Release page: after this phase merges, add one line to the `## [1.8.1]` CHANGELOG section pointing at the `docs/installation.md` install steps, and re-sync the release with `/release 1.8.1` (owner: the maintainer). The v1.8.1 page carries the zip but the install steps otherwise first appear in the next release's notes. Check afterwards that `gh release view v1.8.1 --json assets` still lists both assets, since it is not known that a re-sync keeps them.
- Add docs pin cases to `tests/test_release_upload_script.py`: AGENTS.md and `native/README.md` name `native/release_upload.sh`; the asset-name pattern in both and in `docs/installation.md` matches the one the script builds; the AGENTS.md text names the `--dry-run` first step and the requirement comparison. Pin the Bootstrap text in `docs/installation.md`: it contains the `uv tool install 'onoats[macos]==` line, the `defaults write net.varunsingh.onoats cliPath` line and `init --stt local`; every extra it names exists in `pyproject.toml`; the CLI path it names equals `onoats.app_view.DEFAULT_CLI_RELATIVE` and the key equals `onoats.app_view.CLI_PATH_KEY` (`tests/test_native_contract_parity.py` already pins those two to the Swift source, so this adds no second Swift parser); `README.md` links to the install row; and `native/README.md` points at the `docs/installation.md` section.
- Closing the plan: setting `**Status**: Shipped` and `**Completed**` edits text above the marker, and `scripts/check_review_markers.py` hashes every byte above it with no lifecycle mask (skein's tooling masks both lines, the CI step does not). In the same commit, recompute the hash with `head -n <marker_line-1> <plan> | git hash-object --stdin`, write it into the marker line and run `python3 scripts/check_review_markers.py`.

## Technical Specifications

### Files to Modify
- `AGENTS.md` - release note after the `/release` paragraph.
- `native/README.md` - maintainer publishing section; keep the L12-15 "self-signed only" callout accurate.
- `docs/installation.md` - the downloaded-app install mode (row and section) and the sentence on building from source.
- `README.md` - a Quickstart pointer to that row.
- `CHANGELOG.md` - Unreleased `### Added` entry, and one pointer line in the 1.8.1 section.

### New Files to Create
- `native/release_upload.sh` - the upload gate and uploader.
- `tests/test_release_upload_script.py` - stubbed-tool tests and docs pins.

### Architecture Decisions
- The script is local and not a CI job, because the signing certificate lives in a login keychain.
- It lives next to `release_install.sh` and reuses its conventions, but does not call it: upload needs no smoke, identity receipt or install. No tag argument is added to `release_install.sh`; the two scripts stay independent.
- Decision (grilled): script first. Phase 1 lands on `main` before the 1.8.1 release commit, so the script is inside the `v1.8.1` tag and its first real run is the 1.8.1 upload, after a `--dry-run`. This replaces the hand-typed upload commands of the earlier plan, which stay only as the documented fallback. The cost is that 1.8.1 waits for the script and its tests.
- Decision (grilled): zip contract. The zip is made with `ditto -c -k --keepParent --norsrc --noextattr --noqtn` and the script refuses any `._*` or `__MACOSX` entry. The code signature lives in `_CodeSignature` and the Mach-O files, so dropping extended attributes does not change the cdhash (measured on a real build: equal cdhash and a passing `codesign --verify` on the unpacked copy). The alternative, keeping attributes and gating only on `__MACOSX`, would leave loose `._*` files for anyone who unpacks with `unzip`.
- Decision (grilled): the downloaded-app install steps live in `docs/installation.md`, the owner of install modes. `native/README.md` keeps the maintainer side (publishing, certificate, fallback commands) and points at it.
- Decision (grilled): the 1.8.1 release page gets a one-line pointer added to the `## [1.8.1]` CHANGELOG section after Phase 2 merges, then a `/release 1.8.1` re-sync.
- Decision (grilled): tool resolution. The script uses absolute tool paths and a script-set `PATH` and finds `gh` only in `/opt/homebrew/bin` or `/usr/local/bin`. Tests replace tools only through `--selftest` overrides, and static checks plus a normal-run case pin that a normal run ignores the caller's `PATH` and the override variables. Runs are unbounded, an accepted bound for an interactive script. This follows `release_identity.py`, which pins `/usr/bin/codesign` and `/usr/bin/ditto`.
- Decision (grilled): identity. The script prints the app's cdhash and designated requirement via `codesign` as display only. It does not use `release_identity.py`, `install_staged.py release-identity` or a smoke receipt, because receipts live in `$TMPDIR` on the installing Mac and the upload takes no install step. The round-trip check proves the zip is the bundle that was verified.
- Decision (grilled): no `release_check.sh` in the script or in the manual step. It is the pre-tag gate and would need uv, mlx and Swift on the uploading Mac and would write build outputs. The script checks only what an upload can break: tag, `HEAD`, clean tree, version, signature, round trip and release state.
- Decision (grilled): certificate identity. The manual step compares the designated requirement with the first Mac's installed app before uploading, and stops on a mismatch until the first Mac's certificate is imported and the app rebuilt, or a new identity is explicitly accepted and recorded. The script only prints the requirement, because it has no reference value to compare against.
- The output directory is a fresh `mktemp -d` kept on success, on `--dry-run` and on an upload failure, and removed on every other failure; there is no `--out` argument.

### Dependencies
- `gh` (GitHub CLI) logged in with permission to upload release assets, installed at `/opt/homebrew/bin` or `/usr/local/bin`. Version not pinned or checked; the gate-6 behaviour above was observed with 2.108.0.
- macOS system tools `codesign`, `ditto`, `shasum`, `git`, `zipinfo` and PlistBuddy. No Python dependency changes (`pyproject.toml`: `requires-python >=3.12`, `hatchling>=1.27`, `pytest>=8`, `ruff>=0.15,<0.16`).

### Integration Seams

| Seam | Writer (task) | Caller (task) | Contract |
|------|---------------|---------------|----------|
| Asset names | `release_upload.sh` (Phase 1) | `docs/installation.md`, `native/README.md`, pin tests (Phase 2) | `Onoats-X.Y.Z.zip` and `.zip.sha256` in all of them |
| Version gate | `release_check.sh` (pre-tag, version surfaces at the commit) | `release_upload.sh` (built app's plist) | The tag passed the pre-tag gate; the script checks the built bundle's version equals the tag's |
| `/release` skill | `/release X.Y.Z` creates the release | `release_upload.sh` | The release must exist first; the script refuses otherwise |
| Phase 1 → release | Phase 1 PR merged to `main` | the 1.8.1 release commit and tag | The script and this plan, with the first Mac's requirement, are in the `v1.8.1` tree |
| Manual step → Phase 2 | Findings (committed on `docs/release-upload-signed-app`) | Phase 2 docs text | Phase 2 states only what the manual step recorded |
| Phase 2 → release page | CHANGELOG `## [1.8.1]` pointer line | `/release 1.8.1` re-sync | The re-synced release keeps both assets |

## Testing Notes

### Test Approach
- Stubbed `gh`, `codesign`, `ditto`, `git`, `zipinfo` and PlistBuddy through the `--selftest` overrides, with a fixture bundle, as in Phase 1. No test calls the network or the real certificate, and none can reach the real `gh`.
- Real-tool cases (Darwin only): the `ditto` round trip with the fixture's `_CodeSignature/CodeResources` and a user extended attribute, and gate 4 against the real `git` on a temp repo (any platform).
- Manual: the download and Gatekeeper check on a Mac that did not build the app, per download path. The script's first run against a real build is the 1.8.1 `--dry-run`, then the real upload.

### Edge Cases to Test
- Tag with a leading `V`, a missing `v`, four components, or a suffix such as `-rc1`; no argument.
- App version `1.8.1` against tag `v1.8.01`.
- A directory named `Onoats.app` that is empty, has no `Info.plist`, or has an `Info.plist` without `CFBundleShortVersionString`.
- One of the two assets already present, and assets appearing between the check and the upload.
- An annotated tag (every release tag in this repo is annotated) and a lightweight tag.

## Open Questions

- **Gatekeeper.** What does a browser-downloaded, self-signed, un-notarized `Onoats.app` do on the current macOS, what do the `gh` and `curl` copies do (quarantined or not), and what exact steps open each (`xattr -dr com.apple.quarantine`, or System Settings → Privacy & Security → Open Anyway)? The manual step answers it. Notarization needs a paid Developer ID and is out of scope (`native/README.md` L12-15), but this decides whether a download is usable by anyone but the maintainer.
- **Older releases (assumption).** The claim that a rebuilt old tag gives a different cdhash and app-tree hash is unverified. A check, optional and not blocking: rebuild `v1.8.0` on the first Mac and compare `make -C native cdhash` and `app-tree-hash` with `~/Applications/Onoats.app` (built from it). If they match, 1.8.0 could be backfilled.
- **Version-skew guard and Diagnostics hint.** The app does not check that the CLI version equals its own, and its Diagnostics hint names a checkout-only command. A Swift change (a version check, and a hint naming `uv tool install 'onoats[macos]'`) would fix both. Out of scope here, since it touches the signed bundle and its harness tests; the docs document the manual steps instead.
- **uv behaviour (unverified assumption).** The bin-directory order (`UV_TOOL_BIN_DIR`, `XDG_BIN_HOME`, `XDG_DATA_HOME`), whether `uv tool upgrade` honours an `==` pin and which Python `uv tool install` picks come from memory of uv's documentation or an unrecorded default, not from a check. The manual step records `uv tool dir --bin` and the interpreter, and the docs say to reinstall rather than upgrade.
- **Cdhash and requirement in the release.** The default is to print them and not upload them. Publishing them in a third asset would let a user compare, but it needs a trust story the self-signed setup does not have.
- **Stamping the source commit into the bundle** so the script can prove the app was built from the tag. Out of scope here; the version match is the accepted bound.
- **Release trigger.** A warning in `scripts/release_check.sh` when the previous release lacks the zip would remove the silent default. Out of scope here; the AGENTS.md sentence is the accepted bound.

## Acceptance Criteria

- The v1.8.1 release carries `Onoats-1.8.1.zip` and `Onoats-1.8.1.zip.sha256`, uploaded by `native/release_upload.sh v1.8.1` after a passing `--dry-run`. Evidence in `## Findings`: a copy fetched with `gh release download` passes `shasum -a 256 -c`, unpacks with `ditto -x -k`, passes `codesign --verify --deep --strict`, and has the cdhash recorded in `cdhash-build.txt` before the upload.
- `native/release_upload.sh` refuses each case in Requirements before uploading, and every refusal has a test that runs on the ubuntu CI unless it needs the real `ditto` or `codesign`.
- `uv run pytest tests/test_release_upload_script.py tests/test_release_meta.py -q` passes, with `uv run ruff format` and `uv run ruff check` clean.
- `python3 scripts/check_review_markers.py` passes.
- AGENTS.md, `native/README.md`, `docs/installation.md` and CHANGELOG describe the upload step and the accepted bounds. Any Gatekeeper or certificate result the manual step did not confirm is written as "not tested". The `docs/installation.md` wording matches the manual step's Findings, per download path.
- `## Findings` records a run of the Bootstrap steps in a clean environment (a fresh user account or a third Mac) with the downloaded 1.8.1 app and the PyPI `onoats[macos]==1.8.1` CLI. It passes when Start, speech on both branches and Stop leave a session file with `me` and `them` lines in `pending/`. `docs/installation.md` states only the steps that run confirmed.
- The 1.8.1 release notes carry the pointer line and both assets are still attached after the re-sync.
- Code reviewed and approved.

<!-- reviewed: 2026-12-19 @ 7bd1db0b94de1727c578f526e3cbaa616ccde641 -->

<!-- /review-plan writes the marker line above. Everything below is the workspace: edits here do NOT invalidate the marker. -->

## Progress

- [ ] Phase 1: `native/release_upload.sh` and tests (merge to `main` before the 1.8.1 release commit)
- [ ] Manual step: upload 1.8.1 and verify it on a clean Mac (not a `/conduct` phase)
- [ ] Phase 2: Documentation (new branch `docs/release-upload-signed-app` from `main`)

## Findings

- 2026-12-18 `/review-plan` (run 20261218T103253): 37 findings, none Critical, none waived. Four were grilled and accepted as proposed: tool resolution, identity source, no `release_check.sh` in the script, and gating on the designated requirement before upload. The rest were folded into the plan above.
- 2026-12-18 `/review-plan` (run 20261218T162726, lenses only: architecture, sequencing, spec-and-testing, assumptions, codebase-claims; 29 findings, none Critical; the Contradiction Pass and reconcile step were not run). All folded into the plan above: Bootstrap rewritten (uv, verified download, shim location and `cliPath`, `init --stt local` only without a config, Gatekeeper before first open, upgrade by reinstall), a named clean test environment, Phase 1 rollback and prerequisites, vacuous Phase 2 cases fixed, HUP and gate-order tests, `docs/installation.md` and the README pointer in Phase 3.
- 2026-12-19 `/review-plan` (run 20261219T021938, five lenses; the Contradiction Pass was not run): 42 raw findings, 3 Critical (one issue reported by three lenses: `ditto -c -k --keepParent` writes `._*` entries that the script's own gate refuses), 16 Important, 23 Minor. Triggered by the next version being 1.8.1, not 1.8.0. Four decisions were put to the maintainer and accepted as recommended: strip extended attributes from the zip (`--norsrc --noextattr --noqtn`), land the script before the 1.8.1 release commit and use it for the first upload, add a pointer to the 1.8.1 release notes after the docs merge, and put the install steps in `docs/installation.md`. The remaining findings were folded in without a separate decision: manual step out of the `### Phase N` numbering, Phase 2 on a fresh branch from `main`, one message for every failed `gh release view`, a named zip lister, an enumerated override list, tighter test cases (gate 2, gate 4 with real git, `.sha256` content, script-set `PATH`, post-build checks, signal hold point, dry-run failure paths), certificate export/import, per-path quarantine records, uv commands, an Architecture & Call Flow section, upload-failure handling and the marker refresh when closing.
- (append Phase 1 results here: designated requirement, macOS version, Gatekeeper outcome, filename kept by the browser)

## Issues & Solutions

## Final Results

### Summary
(fill when complete)
