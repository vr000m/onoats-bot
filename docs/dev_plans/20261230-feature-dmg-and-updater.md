# Task: Ship Onoats.app as a DMG and let it update itself

**Status**: Not Started
**Component**: release, macos, packaging, swift
**Plan format**: 2
**Assigned to**: Claude
**Priority**: High
**Branch**: feature/dmg-and-updater
**Created**: 2026-12-30
**Completed**: YYYY-MM-DD (fill when done)
**Review Gates**: full

## Objective

Replace the release zip with a DMG that people drag to Applications, and give the app a Sparkle updater, so that the next release is the last one that anybody has to download and copy by hand.

## Context

- 1.9.0 is the first release with a downloadable app. It is a zip: people unpack it and move the app themselves, and each later version means the same again.
- The app is signed with a self-signed certificate. The owner decided to keep that (2026-12-30), so the first open still needs **Open Anyway** in System Settings. Later versions that the updater installs do not, because Sparkle removes the quarantine attribute from what it installs (`Autoupdate/SUPlainInstaller.m`).
- The app runs its own recorder (the managed runtime), whose version must equal the app's. Today an app update leads to `StartRefusal.outdated` and a question in the setup window. An updater that stops there would leave every user with an app that refuses to record.
- 1.9.0 has no updater, so its users download the next version by hand once.
- `onoats start` is a separate plan, `20261230-feature-onoats-start.md`. It uses `SetupModel.installApproved` from Phase 4 of this one.

### Decisions made with the owner (2026-12-30)

| Topic | Decision |
|---|---|
| Signing | Keep the self-signed certificate and the designated requirement |
| Updater | Sparkle, not our own |
| Release files | `Onoats-X.Y.Z.dmg` and its `.sha256` replace the zip; Sparkle downloads the same DMG |
| Folder | The DMG shortcut and the user docs say `/Applications`; `make install` and `release_install.sh` stay on `~/Applications`; the updater updates the app where it is; the app says when a second copy exists |
| App updates | Daily check, on by default, with a switch in Settings and a line in the setup window; download and install only after a click |
| Recorder update | The click on Update covers the recorder, and the notice says so. An app that was replaced by hand still asks |
| Feed address | `https://onoats.dev/appcast.xml`, which redirects to the file attached to the latest GitHub release |
| Signing key | Login Keychain of the release Mac, and one backup in the owner's password manager. Never in the repository or in GitHub |

## Requirements

**DMG**

- R1. `native/release_upload.sh` builds `Onoats-X.Y.Z.dmg` with exactly `Onoats.app`, `Applications` (a symlink to `/Applications`) and the `.DS_Store` that places the two icons. It uploads the DMG, its `.sha256` and `appcast.xml` to the draft, and no zip.
- R2. The script mounts the finished DMG and checks the app in it: `codesign --verify --deep --strict`, the same cdhash as the built app, and nothing else on the volume. Every gate that exists today stays.
- R3. An app that runs from a read-only volume or from a translocated path says that it must be moved to Applications first. Sparkle cannot update such an app.

**Updater**

- R4. Sparkle is pinned by version and SHA-256, as `uv` is. The build needs no Xcode project and no Swift package.
- R5. The app checks once a day when the switch is on. It sends no system profile. It never downloads or installs without a click (`SUAllowsAutomaticUpdates` is false).
- R6. A scheduled check that finds a version shows a notice in the panel and opens no window. A click on it, or **Check for Updates…**, opens Sparkle's window.
- R7. The app never restarts for an update while a recorder is shown (also one that a terminal started), a Start waits, a recovery is active, an install or a model download runs, or the permissions test runs. The update waits and the panel says so. From the moment the restart is allowed, Start is refused.
- R8. If Quit times out, the app stays, Start works again, and the update installs at the next exit.
- R9. After an update that came through Sparkle, the recorder installs without another question, with progress in the panel. It waits until no recorder runs. On failure the panel offers Retry, as today.
- R10. An app that the user replaced by hand, and one with an explicit `cliPath`, behave as today.
- R11. The mic and system-audio grants survive the update: the designated requirement does not change.

**Release**

- R12. The upload refuses unless the Keychain key belongs to the app's `SUPublicEDKey`.
- R13. `scripts/release_check.sh` refuses a `CFBundleVersion` that is not greater than the previous release tag's. Sparkle compares that number and would otherwise never offer the release.
- R14. The appcast becomes public only with the release: it is an asset of the draft, and `releases/latest` ignores drafts.

## Review Focus

- The order around the restart: who may still spawn, what Quit stops, and what is left if Quit gives up (R7, R8).
- The one-time approval for the recorder (R9): it must never install after a manual replacement, for another version, or twice.
- The trust chain: feed, DMG signature, code signature. See "What protects an update".
- Bundle signing: nested code in `Sparkle.framework`, and that only the capturer and the bundle carry the identifier that the grants key on.
- The release script: no asset is uploaded before all gates pass, and none is overwritten or deleted.

## Implementation Checklist

Native Swift is not `/conduct`-runnable here (each phase needs a Mac with the certificate and by-hand checks). Run the phases in order by hand. Start only after PR #86 is merged, because it edits the same docs and `tests/test_release_upload_script.py`.

### Phase 1: Prove one update end to end

**Impl files:** none in the repository; a throwaway app in a scratch folder
**Test files:** none
**Test command:** `true`
**Goal:** No product code is written before a self-signed app has updated itself through a redirect.

- Build two versions of a small `LSUIElement` app that links Sparkle, with the bundle id `net.varunsingh.onoats.spike`, signed with the "Code Signing" identity. Use a throwaway EdDSA key from a file, never the Keychain.
- Serve the feed and the DMG from this Mac, with a 302 in front of the feed. Record how a build is pointed at a local feed (the `SUFeedURL` default, or a test build), because the smoke in Phase 5 needs the same.
- Check and write down, each with its evidence:
  1. The redirect is followed and the update installs.
  2. The designated requirement is unchanged, and the new copy has no quarantine attribute.
  3. `shouldPostponeRelaunchForUpdate` holds the restart until its block is called, also for 10 minutes.
  4. `applicationShouldTerminate` answering later, and answering no: the installer waits, and installs at the next exit.
  5. A log-out, and a force-quit, while an update waits.
  6. A key change: the old app, a new `SUPublicEDKey`, the same certificate. Sparkle's source says this is accepted.
  7. The app in `/Applications` and in `~/Applications`, as an administrator and as a standard user. Note what each user is asked.
  8. Sparkle works with both XPC services removed.
- If 1 to 4 do not hold, stop and go back to the owner.

### Phase 2: The DMG

**Impl files:** `native/release_upload.sh, native/dmg/DS_Store, native/README.md`
**Test files:** `tests/test_release_upload_script.py`
**Test command:** `uv run --extra portaudio pytest tests/test_release_upload_script.py -q`
**Goal:** What is uploaded is bit for bit the app that was verified, in one file.

- Stage with `ditto --norsrc --noextattr --noqtn` into an empty folder, add the symlink and `.DS_Store`, and build with `hdiutil create -volname Onoats -fs APFS -format ULFO`.
- Replace the zip round trip: attach read-only with `-nobrowse` at a private mount point, compare the listing with the exact set, verify the signature and the cdhash, and detach. Detach in the `cleanup` trap too, and never delete a folder that is still mounted.
- `native/dmg/DS_Store` is made once in Finder and committed: icon view, two positions, a window size, no background picture. The README says how it was made.
- Add `hdiutil` to the tool list, the selftest seams and gate 2; remove `zipinfo`.
- The Darwin-only tests build a real DMG.

### Phase 3: Embed Sparkle

**Impl files:** `native/sparkle-pin.txt, native/Makefile, native/onoats-menubar/Info.plist, native/onoats-menubar/Sources/SparkleUpdater.swift, native/onoats-menubar/Sources/UpdateModel.swift, native/onoats-menubar/Sources/OnoatsMenuBarApp.swift, native/onoats-menubar/Sources/SettingsPanelView.swift, native/onoats-menubar/Sources/RecordingPanelView.swift, native/onoats-menubar/Sources/RecorderModel.swift, native/onoats-menubar/Sources/CommandLineChecks.swift, native/onoats-menubar/Sources/SetupModel.swift, native/onoats-menubar/Sources/FirstRunView.swift, native/update-hosts.txt, native/test_recorder_model.sh, native/test_panel_appearance.sh`
**Test files:** `native/onoats-menubar/Tests/RecorderModelHarness.swift, tests/test_release_meta.py, tests/test_native_contract_parity.py`
**Test command:** `bash native/test_recorder_model.sh`
**Goal:** Sparkle is reached from one file. Everything that decides something is in `UpdateModel`, which the harness runs without Sparkle.

- `make fetch-sparkle` downloads, checks and unpacks the pinned tarball the way `fetch-uv` does. `make app` copies `Sparkle.framework` with `ditto` (its symlinks must survive) and removes `XPCServices`, the headers and the module maps.
- Sign from the inside out: `Autoupdate`, `Updater.app`, the framework, then the capturer, `uv` and the bundle. Sparkle's parts keep their own identifiers. Extend `verify-resources` with an exact list for `Contents/Frameworks`.
- Info.plist: `SUFeedURL`, `SUPublicEDKey`, `SUEnableAutomaticChecks` true, `SUScheduledCheckInterval` 86400, `SUAllowsAutomaticUpdates` false. The public key comes from the owner's run of `generate_keys --account onoats` (see Phase 5); until then a placeholder makes `release_upload.sh` refuse.
- `SparkleUpdater.swift` is the only file that imports Sparkle. It owns `SPUStandardUpdaterController`, forwards both delegates to `UpdateModel`, and is compiled into no harness.
- `UpdateModel`: the notice, the switch, **Check for Updates…**, and the restart gate of R7. A new `StartRefusal.updating` closes Start from the moment the restart is allowed; a Quit that gives up opens it again.
- Settings, General: "Check for updates automatically", **Check for Updates…**, and the time of the last check. The setup window's first page says that the app asks onoats.dev and GitHub once a day, and where to turn it off.
- The panel shows a notice for an app on a read-only volume or a translocated path (R3), and for a second `Onoats.app` with our bundle id in the other Applications folder. It names the paths and deletes nothing.
- `native/update-hosts.txt` holds the hosts and is compared with the Swift list, as `runtime-hosts.txt` is.

### Phase 4: The recorder follows the app

**Impl files:** `native/onoats-menubar/Sources/SetupModel.swift, native/onoats-menubar/Sources/UpdateModel.swift, native/onoats-menubar/Sources/RecorderModel.swift, native/onoats-menubar/Sources/RecordingPanelView.swift`
**Test files:** `native/onoats-menubar/Tests/RecorderModelHarness.swift, native/onoats-menubar/Tests/RuntimeInstallerHarness.swift`
**Test command:** `bash native/test_recorder_model.sh && bash native/test_runtime_installer.sh`
**Goal:** One click on Update leads to an app that records, and nothing else ever installs without a question.

- `updater(_:willInstallUpdate:)` stores the version of the update in the default `recorderUpdateApprovedFor`.
- After launch, once the first poll is settled: if that version is the app's own, the CLI is the managed one and `neededInstall` is `.update`, call `SetupModel.installApproved`. In every other case, except while a recorder runs, delete the approval.
- `installApproved` is the one way to install without the question: the preflight, then `RuntimeInstaller.consent` for an `.update` request only. It opens no window; the panel shows the progress, a failure and Retry. The approval is deleted when the install begins, so a second attempt is the user's.
- While a recorder runs, the approval waits for `isRecorderFree`.

### Phase 5: Publish

**Impl files:** `native/release_upload.sh, native/make_appcast.py, scripts/release_check.sh, site/public/_redirects, site/scripts/check_site.py, native/README.md, AGENTS.md, README.md, docs/installation.md, docs/menu-bar.md, site/public/index.html, site/public/llms.txt, CHANGELOG.md`
**Test files:** `tests/test_release_upload_script.py, tests/test_make_appcast.py, tests/test_release_meta.py, tests/test_site_contract.py`
**Test command:** `uv run --extra portaudio pytest tests/test_release_upload_script.py tests/test_make_appcast.py tests/test_release_meta.py tests/test_site_contract.py -q`
**Validation cmd:** `just --justfile site/justfile check`
**Goal:** A release without a working update path cannot be uploaded by accident.

- The owner runs `generate_keys --account onoats` once, puts the exported key in the password manager and deletes the export. The steps are in `native/README.md`. The private key is never printed by a script.
- New gates: `generate_keys --account onoats -p` equals the app's `SUPublicEDKey`; the app holds the framework with the pinned version.
- `native/make_appcast.py` (standard library only) writes the one-item feed: `sparkle:version`, `sparkle:shortVersionString`, the minimum macOS version, the arm64 requirement, the asset's URL, its length and the signature from `sign_update -p`, and a link to the release page. The script reads the file back and compares every value with the app and the DMG.
- `release_check.sh` compares `CFBundleVersion` with the previous release tag (R13).
- `site/public/_redirects` sends `/appcast.xml` to `https://github.com/vr000m/onoats-bot/releases/latest/download/appcast.xml` with a 302. `check_site.py` pins that line. The site is deployed before the release is published.
- The smoke before publishing: install the previous release, serve the draft's files locally, update, and record. For the first release with the updater, the previous version is a build of the same commit with a lower `CFBundleVersion`.
- Docs: the DMG and `/Applications`, how updates work and how to turn the check off, the last manual step for 1.9.0 users, the release sequence, and what to do if a key is lost.

## Technical Specifications

### Files to Modify

- `native/release_upload.sh` - gates 1-7 stay; lines 126-127 name the files, and the `ditto` archive, `zipinfo` listing and upload become the DMG, the appcast and three assets.
- `native/Makefile` - `fetch-sparkle`, framework copy, `-F`/`-framework Sparkle`/`-rpath @loader_path/../Frameworks`, signing order. The file has no archive target today.
- `native/onoats-menubar/Info.plist` - 1.9.0, build 4, macOS 14.4 today.
- `native/onoats-menubar/Sources/RecorderModel.swift` - `startRefusal(waiting:)`, `answerQuit`, `isRecorderFree`.
- `native/onoats-menubar/Sources/CommandLineChecks.swift` - `StartRefusal.updating`.
- `native/onoats-menubar/Sources/SetupModel.swift` - `installApproved`, the line about update checks.
- `tests/test_release_meta.py` - `test_only_the_capturer_and_the_bundle_carry_the_app_identifier` pins the exact signing list and must be extended, not loosened.

### New Files to Create

- `native/sparkle-pin.txt` - `2.11.2 5bf1bedbee125ed4de7fa2499969976ba5bd8e2a5bd0c2e3a6ad8757178ac528`
- `native/dmg/DS_Store`, `native/make_appcast.py`, `native/update-hosts.txt`
- `native/onoats-menubar/Sources/UpdateModel.swift`, `native/onoats-menubar/Sources/SparkleUpdater.swift`
- `site/public/_redirects`, `tests/test_make_appcast.py`

### What protects an update

Read in Sparkle 2.11.2's source on 2026-12-30 (`Sparkle/SUUpdateValidator.m`, `validateUpdateForHost`):

- An update is accepted if the DMG has a valid EdDSA signature for the **installed** app's key, **or** if the new app satisfies the installed app's designated requirement. A new `SUPublicEDKey` must also match the DMG's signature.
- So a lost EdDSA key can be replaced as long as the certificate is there, and a lost certificate as long as the key is there (but then macOS asks for the grants again). Losing both means a manual download for everybody.
- Whoever has the certificate can also sign an update. Both secrets are on the same Mac.

### Architecture Decisions

- **The feed is not signed.** `SURequireSignedFeed` needs `SUVerifyUpdateBeforeExtraction`, and with that a lost key can be replaced only through a notarized Developer ID DMG, which we do not have. The feed comes over HTTPS. Somebody who controls onoats.dev or the GitHub release can hide an update or offer an older signed build under a higher number, but cannot get code installed that we did not sign.
- **Our own appcast writer, not `generate_appcast`.** We publish one item. That tool keeps a cache in the home folder, prunes files and infers values that we want to check.
- **Sparkle's standard window** for the version, the download and the errors. Only the scheduled notice is ours.
- **No delta updates.** The app is a few MB; the size is in the recorder, which `uv` updates.
- **No signature on the DMG itself.** The app inside is signed, and EdDSA covers the file.
- **The updater never touches the managed runtime.** `RuntimeStore` stays the only code that changes it.

### Dependencies

- Sparkle 2.11.2 (MIT), embedded. Its licence text goes into the bundle.

### Integration Seams

| Seam | Writer | Caller | Contract |
|------|--------|--------|----------|
| Restart gate | `UpdateModel` | `SparkleUpdater` | Calls Sparkle's block once, on the main actor, only when R7 allows it |
| Start while restarting | `UpdateModel` | `RecorderModel.startRefusal` | `.updating` from the allowed restart until the exit or a Quit that gave up |
| Recorder approval | `UpdateModel` | `SetupModel.installApproved` | One version, used once, for `.update` only |
| Feed | `make_appcast.py` | Sparkle in installed apps | `sparkle:version` equals `CFBundleVersion`; the URL is the asset of the same tag |
| Feed address | `_redirects` | Sparkle in installed apps | Never changes; installed copies cannot learn a new one except through an update |

## Architecture & Call Flow

```mermaid
graph LR
    U[User] -->|"click Update"| P[Onoats.app panel]
    P --> UM[UpdateModel]
    UM --> S[Sparkle in the app]
    S -->|"daily check"| W["onoats.dev/appcast.xml"]
    W -->|302| G[GitHub release assets]
    S --> A[Sparkle Autoupdate helper]
    A -->|"replaces and reopens"| N[New Onoats.app]
    N -->|"installApproved"| R[RuntimeInstaller]
    R -->|"embedded uv"| M[Managed recorder]
```

```mermaid
sequenceDiagram
    participant U as User
    participant O as Old app
    participant S as Sparkle
    participant H as Autoupdate helper
    participant N as New app
    S->>O: scheduled check found a version
    O->>U: notice in the panel
    U->>O: Update
    O->>S: show the update window
    U->>S: Install
    S->>S: download the DMG, check signatures
    S->>O: willInstallUpdate (store approval)
    S->>O: shouldPostponeRelaunch
    O-->>O: wait until nothing records or installs
    O->>S: continue, Start is closed
    H->>O: quit request (the app's normal Quit)
    H->>N: replace and open
    N->>N: approval fits this version, install the recorder
    N->>U: Start works
```

| Step | Trigger | Enters context | Cleared/persisted | Turn boundary |
|------|---------|----------------|-------------------|---------------|
| 1 | Daily check | Feed item | Notice in memory; last check time in Sparkle's defaults | Check ends |
| 2 | Click on Install | DMG in Sparkle's cache | Deleted by Sparkle after the install | Signatures valid |
| 3 | `willInstallUpdate` | `recorderUpdateApprovedFor` | Persisted in the app's defaults | Restart allowed |
| 4 | New app starts | Approval, runtime status | Approval deleted when the install begins or does not fit | First settled poll |
| 5 | Recorder install ends | New `current` link | Old runtime pruned as today | Version check passes |

## Testing Notes

### Test Approach

- Harness, as a state space: (ours, external or no recorder) x (waiting Start) x (recovery) x (install, model download, permissions test) x (update asked, allowed) x (Quit ends or gives up). After each step: no restart while R7 forbids it, no spawn after it is allowed, and Start works again after a Quit that gave up.
- Harness, approval: (stored version equal, other or none) x (managed or explicit CLI) x (needed install) x (recorder running) x (install ends well, fails or is cancelled) x (next launch). An install without a question happens only in the one allowed case.
- Script tests: each new gate refuses alone and uploads nothing; a mount that cannot be detached is reported.
- By hand on the release Mac and on a clean Mac: drag to Applications, first open, setup, update, grants kept, recording.

### Test Results

- (fill in)

### Edge Cases Tested

- (fill in)

## Acceptance Criteria

- A clean Mac installs from the DMG by dragging, and records.
- That app updates itself to a higher build through `https://onoats.dev/appcast.xml`, keeps its microphone and system-audio grants, installs its recorder without a second question, and records.
- An update that is accepted during a recording waits until the recording is over.
- `release_upload.sh` refuses a key that does not match, a missing framework and a wrong DMG, and uploads exactly three files.
- `release_check.sh` refuses a build number that did not grow.
- The full suite, both native harnesses, `ruff` and `just check` pass; the docs describe the DMG and no zip.

<!-- /review-plan writes the marker line here. Everything below is the workspace: edits here do NOT invalidate the marker. -->

## Progress

- [ ] Phase 1: Prove one update end to end
- [ ] Phase 2: The DMG
- [ ] Phase 3: Embed Sparkle
- [ ] Phase 4: The recorder follows the app
- [ ] Phase 5: Publish

## Findings

- 2026-12-30, scratch folder: an app built with `swiftc -F … -framework Sparkle` and an rpath of `@loader_path/../Frameworks` starts and creates `SPUStandardUpdaterController`. The unpacked framework is 3.0 MB and universal; a ULFO DMG of that test app is 1.1 MB. The pinned SHA-256 matches the download.
- 2026-12-30, source only, not run: `Downloader/SPUDownloader.m` uses a default `NSURLSession` and does not handle redirects itself, so they are followed. Phase 1 has to show it.

## Promoted Decisions

## Issues & Solutions

## Final Results
