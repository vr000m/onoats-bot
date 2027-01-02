# Task: Ship Onoats.app as a DMG and let it update itself

**Status**: In Progress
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
- The app keeps its self-signed certificate. A browser download may need **Open Anyway** in System Settings. Sparkle attempts to remove quarantine from the replacement. The clean-Mac smoke must verify whether a second override is needed.
- The managed recorder's release version must match the app's. When the app version changes and the recorder needs an update, Onoats offers the existing recorder setup. The user approves that update before Start becomes available.
- 1.9.0 has no updater, so its users download the next version by hand once.
- [`onoats start`](20261230-feature-onoats-start.md) is a separate feature. It owns the installer entry point for explicit terminal approval.

### Decisions made with the owner (2026-12-30)

| Topic | Decision |
|---|---|
| Signing | Keep the self-signed certificate and the designated requirement |
| Updater | Sparkle, not our own |
| Release files | `Onoats-X.Y.Z.dmg` and its `.sha256` replace the zip; Sparkle downloads the same DMG |
| Folder | The DMG shortcut and the user docs say `/Applications`; `make install` and `release_install.sh` stay on `~/Applications`; the updater updates the app where it is; the app says when a second copy exists |
| App updates | Daily check, on by default, with a switch in Settings and a line in the setup window; download and install only after a click |
| Recorder update | Install approves the app update. A managed recorder update uses the existing setup prompt after relaunch |
| Feed address | `https://onoats.dev/appcast.xml`, which redirects to the file attached to the latest GitHub release |
| Signing key | Login Keychain of the release Mac, and one backup in the owner's password manager. Never in the repository or in GitHub |

## Requirements

**DMG**

- R1. `native/release_upload.sh` builds `Onoats-X.Y.Z.dmg` with exactly `Onoats.app`, `Applications` (a symlink to `/Applications`) and the `.DS_Store` that places the two icons. It uploads the DMG, its `.sha256` and `appcast.xml` to the draft, and no zip.
- R2. The script mounts the finished DMG and checks the app in it: `codesign --verify --deep --strict`, the same cdhash as the built app, and nothing else on the volume. Every gate that exists today stays.
- R3. An app running from a read-only volume or a translocated path shows the move-to-Applications notice and disables scheduled and manual update entry points.

**Updater**

- R4. Sparkle is pinned by version and SHA-256, as `uv` is. The build needs no Xcode project and no Swift package.
- R5. With its persisted switch on, Sparkle schedules daily checks while idle. A pending update notice keeps its session open until the user acts. Sparkle sends no system profile. The user chooses Install before Sparkle downloads or prepares the update.
- R6. A scheduled check that finds a version shows a notice in the panel and opens no window. A click on it, or **Check for Updates…**, opens Sparkle's window.
- R7. A recorder in an app-tracked data directory, including one starting from a terminal before PID publication, blocks an update restart. Unknown recorder state, a waiting Start, recovery, an install, a model download or a permissions test also blocks it. The panel says what is holding it. Every app-controlled exit that can finish a staged update must hold the restart reservation through termination.
- R8. A Quit timeout leaves the app open and releases that attempt's work and recorder-lock reservations. The staged update stays pending for the next eligible exit. An ordinary Quit with no possible staged update uses the existing behavior.
- R9. After a Sparkle update, a managed recorder that needs `.update` offers its existing consent, progress and Retry flow. Downloads and installs start only after approval through recorder setup.
- R10. Manually replaced apps use the same recorder setup. An explicit `cliPath` keeps its current version checks and update guidance.
- R11. The mic and system-audio grants survive the update: the designated requirement does not change.

**Release**

- R12. The upload verifies the app's `SUPublicEDKey`, the Keychain account used to sign the DMG and the signature on the exact output bytes.
- R13. `scripts/release_check.sh` requires a numeric `CFBundleVersion` greater than the previous stable release tag's. The upload verifies both version fields on the mounted app against the target tag.
- R14. The stable feed advances only after the publication gate verifies all three GitHub-hosted draft assets and their draft smoke. Select Latest explicitly. A failed production smoke restores the previous verified feed or disables the first feed, with a live check of the result.

## Review Focus

- The order around the restart: who may still spawn, what Quit stops, and what is left if Quit gives up (R7, R8).
- The app and recorder consent boundary (R9–R10). Every replacement uses the existing runtime checks and consent flow.
- The trust chain: feed, DMG signature, code signature. See "What protects an update".
- Bundle signing: nested code in `Sparkle.framework`, and that only the capturer and the bundle carry the identifier that the grants key on.
- The release script: no asset is uploaded before all gates pass, and none is overwritten or deleted.

## Implementation Checklist

Run the phases in order on the release Mac. The feature branch includes the [PR #86 release documentation and upload tests](https://github.com/vr000m/onoats-bot/pull/86).

### Phase 1: Prove one update end to end

**Impl files:** none in the repository; a throwaway app in a scratch folder
**Test files:** none
**Test command:** `true`
**Goal:** Prove the signed macOS package and Sparkle termination behavior used by the app.

- Build two versions of a small `LSUIElement` app that links Sparkle, with the bundle id `net.varunsingh.onoats.spike`, signed with the "Code Signing" identity. Use a throwaway EdDSA key from a file, never the Keychain.
- Serve a local feed and DMG behind a 302. Record the test-only feed override for Phase 5. Keep it out of signed production settings.
- Record callback order for Install, ten minutes of postponement, a delayed or declined termination reply, retry and an eligible exit. Compare ordinary Quit and force-quit during postponement. Confirm the helper can finish a prepared update after process exit. Phase 3 uses this evidence to guard app-controlled exits.
- Verify both target folders with an administrator, the precise framework layout, designated requirement and quarantine outcome in the spike. Test same-certificate key rotation and rejection when both signatures fail. Exercise a standard user, browser download and logout in the release smoke on an isolated account.
- Stop before implementing if the stripped layout or the supported app termination reply and retry fail. Phase 4 verifies the product's Quit and recorder consent paths.

### Phase 2: The DMG

**Impl files:** `native/build_release_dmg.sh, native/dmg/DS_Store, native/README.md`
**Test files:** `tests/test_release_upload_script.py`
**Test command:** `uv run --extra portaudio pytest tests/test_release_upload_script.py -q`
**Goal:** Verify the DMG locally before the release uploader switches formats in Phase 5.

- Stage with `ditto --norsrc --noextattr --noqtn` into an empty folder, add the symlink and `.DS_Store`, and build with `hdiutil create -volname Onoats -fs APFS -format ULFO`.
- Attach read-only with `-nobrowse` at a private mount point. Check the exact entry names and types, the symlink target `/Applications`, the saved layout bytes, the app signature and cdhash. Detach on exit and report a failed detach without removing the mount point.
- Create `native/dmg/` and commit a genuine Finder layout as `DS_Store`. Stage it as `.DS_Store`. Use this layout in the real Darwin image test and verify both icon positions in Finder.
- Keep this builder local and independent of GitHub and release keys. Test a real Darwin mount, incorrect entries and symlink target, signature mismatch and detach failure.

### Phase 3: Embed Sparkle

**Impl files:** `native/sparkle-pin.txt, native/Makefile, native/onoats-menubar/Info.plist, native/onoats-menubar/Sources/SparkleUpdater.swift, native/onoats-menubar/Sources/UpdateModel.swift, native/onoats-menubar/Sources/OnoatsMenuBarApp.swift, native/onoats-menubar/Sources/SettingsPanelView.swift, native/onoats-menubar/Sources/RecordingPanelView.swift, native/onoats-menubar/Sources/RecorderModel.swift, native/onoats-menubar/Sources/SessionProcess.swift, native/onoats-menubar/Sources/CommandLineChecks.swift, native/onoats-menubar/Sources/FirstRunView.swift, native/update-hosts.txt, native/test_recorder_model.sh, native/test_panel_appearance.sh`
**Test files:** `native/onoats-menubar/Tests/RecorderModelHarness.swift, tests/test_release_meta.py, tests/test_native_contract_parity.py`
**Test command:** `bash native/test_recorder_model.sh && bash native/test_panel_appearance.sh && uv run --extra portaudio pytest tests/test_release_meta.py tests/test_native_contract_parity.py -q`
**Goal:** Isolate Sparkle candidate state in `UpdateModel` and recorder eligibility and admission in `RecorderModel`. Exercise both models without Sparkle in the harness.

- `make fetch-sparkle` verifies the cached or downloaded archive before unpacking. Test rejection of a correctly named archive with altered bytes, including a cached copy. Make the verified framework a dependency of the menu-bar link step so parallel builds cannot race it.
- Copy with `ditto` to preserve the framework symlinks. Strip `XPCServices`, headers and modules only after Phase 1 passes with that exact layout. Sign `Autoupdate`, `Updater.app` and the framework before the capturer, `uv` and the app. Preserve the Sparkle identifiers, add the licence to the resource allowlist and verify the exact framework contents, signatures and audio-grant designated requirement.
- Set `SUScheduledCheckInterval` to 86400 and `SUEnableAutomaticChecks` to true. Set `SUEnableSystemProfiling`, `SUAllowsAutomaticUpdates` and `SUAllowsPackageUpdates` to false. Set Sparkle's `sendsSystemProfile` to false before starting the controller, overriding a stored true `SUSendProfileInfo`. Use a test-only feed and public key in development builds. Activate normal builds when the production `SUFeedURL` and `SUPublicEDKey` land.
- `SparkleUpdater.swift` alone imports Sparkle and owns `SPUStandardUpdaterController`. The gentle-reminder delegates suppress scheduled windows. The controller action brings the existing offer forward. Keep Sparkle's persisted preferences and idle schedule, including its pause while the notice keeps the session open.
- `UpdateModel` tracks the current candidate and continuation on the main actor. The first **Install** can lead to preparation and an install on exit. A pre-extraction download failure or cancellation clears only that attempt when there is no previous prepared candidate. A resumed installing session comes in guarded. After extraction starts, retain the guard through the separate **Install and Relaunch** choice, dismissal, callback failure, Quit timeout and retry. Clear it only when the app exits or when a tested Sparkle event confirms discard of that exact candidate. Cycle completion alone leaves the guard in force.
- `RecorderModel` acquires the restart reservation described below. Invoke the continuation once after it holds. Route both Settings Quit and AppKit termination through the same check before any existing Stop or cancellation. Revalidate before answering yes. A timed-out or declined attempt releases only its own reservation. Start reports `.updating` while admission is reserved.
- Settings, General offers the automatic-check switch, **Check for Updates…**, and the last check time. First-run setup names the daily idle schedule, the hosts and the switch. When checking pauses, the pending offer remains accessible in the panel.
- Block updates and show the move notice on a read-only volume or a translocated path. Show a path-specific notice for a second `Onoats.app` with our bundle id in the other Applications folder.
- `native/update-hosts.txt` holds the hosts and is compared with the Swift list, as `runtime-hosts.txt` is.
- Prepare the Phase 4 scratch fixtures before closing this phase. Sign two updater-enabled development builds with different build and recorder versions. Serve the signed DMG and its appcast on the isolated fixture host using a disposable key. For an unpublished recorder, use `DEBUG_INSTALLER=1` and the existing local-wheel seam in the fixture only.

### Phase 4: Verify recorder setup after replacement

**Impl files:** none
**Test files:** `native/onoats-menubar/Tests/RecorderModelHarness.swift, native/onoats-menubar/Tests/RuntimeInstallerHarness.swift`
**Test command:** `bash native/test_recorder_model.sh && bash native/test_runtime_installer.sh`
**Goal:** Sparkle replaces the app while recorder setup keeps its own consent.

- Launch with an older managed recorder after a successful app replacement. Verify that Start reports the outdated runtime and offers the current setup. Assert zero recorder downloads before consent, then check progress, success and explicit Retry.
- Repeat with a manual replacement, a second installed copy, a current managed CLI and an explicit `cliPath`. A build-only app update keeps using a compatible recorder.
- Exercise delayed or declined Quit and an eligible retry through the real updater. Attempt ordinary Quit while a prepared candidate waits for **Install and Relaunch**, then again while the continuation is postponed. Use a real terminal recorder in the tracked folder, including a Start holding the instance lock before PID publication. Check that the app remains open, the recorder stays alive and the installed build stays unchanged. Finish the update once the recorder is idle.

### Phase 5: Build the release workflow

**Impl files:** `native/release_upload.sh, native/release_publish.sh, native/make_appcast.py, native/onoats-menubar/Info.plist, scripts/release_check.sh, site/public/_redirects, site/scripts/check_site.py, native/README.md, AGENTS.md, README.md, docs/installation.md, docs/menu-bar.md, CHANGELOG.md`
**Test files:** `tests/test_release_upload_script.py, tests/test_release_publish_script.py, tests/test_make_appcast.py, tests/test_release_meta.py, tests/test_site_contract.py`
**Test command:** `uv run --extra portaudio pytest tests/test_release_upload_script.py tests/test_release_publish_script.py tests/test_make_appcast.py tests/test_release_meta.py tests/test_site_contract.py -q`
**Validation cmd:** `just --justfile site/justfile check`
**Goal:** Gate the upload and Latest publication on independently verified assets.

- Generate the release-Mac key with `generate_keys --account onoats` and document the password-manager backup. Commit the public key and production feed settings. Keep the private key out of output and the repository.
- Switch the uploader to the Phase 2 builder alongside production key checks and appcast generation. Preserve gates 1–7 and interruption diagnostics for all assets. A normal run rechecks draft status and refuses existing asset names. An explicit resume from retained outputs verifies existing draft bytes and uploads only the missing originals. A mismatch leaves the release in draft. Neither mode overwrites or deletes assets.
- Add the builder, `hdiutil` and the pinned signing tools to the tool checks and selftest seams. Verify the mounted app's designated requirement, pinned framework, key and both version fields against the release inputs. Require a nonempty valid public key that matches `generate_keys --account onoats -p`. Run `sign_update --account onoats -p` on the verified DMG and verify the result with that same account before uploading.
- `make_appcast.py` writes and reads back one item against the verified app and DMG. Pin both version fields, minimum macOS version, `sparkle:hardwareRequirements` as `arm64`, the tag-specific HTTPS enclosure, its byte length and signature, and the release page link. Check that the checksum file also covers those DMG bytes.
- `release_check.sh` compares the checked commit with the preceding stable release tag, excluding the target tag when present. Fail on a missing baseline or malformed build field. The uploader separately compares the mounted candidate with the target tag.
- Make `native/release_publish.sh` the release-Mac entry point for selecting Latest. Record the tag, target commit and all three retained output hashes after the draft smoke passes. The publisher validates that record against authenticated downloads and rechecks the draft ID, tag and asset identities immediately before explicitly publishing it as Latest. Keep release notes in the established release workflow.
- Add the stable 302 rule for `/appcast.xml` while ZIP download guidance remains accurate. Document the post-merge release run below, app and recorder consent, both Applications folders, browser Gatekeeper, check preferences, the final manual copy for 1.9.0 users and the proven key-recovery paths.

### Release run after the feature merges

1. In the authorized release change, bump the release version in `pyproject.toml`, `uv.lock` and `Info.plist`. Increment `CFBundleVersion`, refresh runtime pins as needed, and add the changelog entry. Merge the release commit, run `scripts/release_check.sh` from that clean commit, then tag it. Confirm the exact wheel is available on PyPI before smoking the app.
2. Build and sign from the clean tag, create the GitHub draft and run the uploader. Retain the DMG, checksum and appcast. Retrieve all three draft assets with authenticated GitHub tooling and compare them byte for byte to the retained originals. Serve verified draft DMG bytes on the isolated fixture host without GitHub credentials in the app. Point the fixture feed at those bytes and keep the version, length and signature matched to them.
3. Use separate, fresh signed older baselines for the fixture and production smoke, both trusting the production public key. For the first Sparkle release, build the baselines with an older `CFBundleShortVersionString`, a lower build and the matching older recorder. The fixture baseline points to the isolated test feed. The production baseline points to `https://onoats.dev/appcast.xml`. Verify the draft replacement, recorder consent and installation, and a recording on the fixture baseline. Use a clean standard-user account for the two Applications folders, browser Gatekeeper and staged-update logout.
4. Deploy the 302 rule with the existing ZIP-compatible site copy. While the candidate is still draft, verify that the public route offers the previous verified appcast or, on the first cutover, no update. Record the previous Latest tag and tested feed recovery before advancing the slot.
5. Run the publication gate for the smoke-passed draft. Check the live redirect, appcast and enclosure bytes, then run the update and recording on the production baseline. After this passes, commit and deploy the DMG download instructions in `site/public/index.html` and `site/public/llms.txt`.
6. If the live feed or production smoke fails, restore the previous verified Latest and confirm the stable feed no longer offers the failed candidate. If the redirect itself fails, restore the previous working route. With no prior verified feed, disable the route and verify no update is offered. Retain the published release and its assets for diagnosis. For a notes-only release, explicitly set Latest false and verify that the stable feed still resolves to the previous verified appcast.

## Technical Specifications

### Files to Modify

- `native/release_upload.sh` preserves gates 1–7 and cuts over to the verified DMG, checksum and appcast together in Phase 5.
- `native/Makefile` owns the verified Sparkle dependency, framework resources, `-F` / `-framework Sparkle` / `-rpath @loader_path/../Frameworks` and nested signing order.
- `native/onoats-menubar/Info.plist` owns the updater settings and release build metadata. The baseline is 1.9.0, build 4, macOS 14.4.
- `RecorderModel.swift`, `SessionProcess.swift` and `OnoatsMenuBarApp.swift` share the existing work-admission and termination path with the updater. `CommandLineChecks.swift` adds `.updating`.
- `tests/test_release_meta.py` extends the exact signing-list test and the protection that only the capturer and app satisfy the app's audio-grant requirement.

### New Files to Create

- `native/sparkle-pin.txt` - `2.11.2 5bf1bedbee125ed4de7fa2499969976ba5bd8e2a5bd0c2e3a6ad8757178ac528`
- `native/build_release_dmg.sh`, `native/dmg/DS_Store`, `native/make_appcast.py`, `native/release_publish.sh`, `native/update-hosts.txt`
- `native/onoats-menubar/Sources/UpdateModel.swift`, `native/onoats-menubar/Sources/SparkleUpdater.swift`
- `site/public/_redirects`, `tests/test_make_appcast.py`, `tests/test_release_publish_script.py`

### What protects an update

Sparkle 2.11.2 first applies its basic update policy. For a regular app, its validator accepts a valid archive signature for the installed app's key or a valid code signature matching the installed app's designated requirement. When the old archive signature fails and the replacement declares a key, Sparkle also verifies against the replacement key. A valid archive signature still requires any code signature present on the replacement to be valid. [Pinned validator](https://github.com/sparkle-project/Sparkle/blob/2.11.2/Sparkle/SUUpdateValidator.m)

The same certificate is the planned recovery path for a lost EdDSA key. Require Phase 1 evidence for self-signed rotation before documenting recovery. Losing the certificate affects the existing audio grants. Losing both credentials requires a manual download.

### Architecture Decisions

- **Unsigned HTTPS feed.** Keep the post-extraction verification path for self-signed key recovery. A compromised feed can hide an update or misstate its metadata. The installer checks the signed app's actual build against the installed build. Disable package updates and keep JavaScript in release notes off. [Sparkle configuration](https://sparkle-project.org/documentation/customization/) · [Pinned plain installer](https://github.com/sparkle-project/Sparkle/blob/2.11.2/Autoupdate/SUPlainInstaller.m)
- **One full DMG per release.** The one-item appcast writer checks its explicit inputs. The app is code-signed and EdDSA covers the complete DMG.
- **Standard Sparkle UI.** Sparkle owns the check interval, update windows and download. The app shows the gentle reminder while Sparkle keeps that session active. It resumes automatic scheduling when the session finishes.
- **One exit owner.** Both Settings Quit and AppKit termination consult `RecorderModel` before doing work that can stop a recorder, cancel a child or allow exit. While a candidate can install, a blocked Quit leaves that work running. Phase 1 demonstrated that the prepared install can finish on exit while the continuation still waits. Force-quit and system-managed termination are outside the app's enforcement boundary.
- **Recorder consent stays in setup.** `RecorderModel` detects the version mismatch and the existing setup flow asks before the managed runtime changes. Sparkle's callbacks and preferences carry no recorder consent.

### Restart reservation

- The reservation combines the shared spawn admission gate and the recorder's existing per-directory advisory lock. Cover the app's configured or active data directories, including a tracked external recorder's directory. Resolve and deduplicate the paths before acquisition, and revalidate them at exit.
- Acquire `<data dir>/.active/onoats.lock` off the main actor with the recorder's nonblocking `flock` and safe leaf ownership and inode checks. Use the same create-or-open contract when a validated directory has yet to record. Pin the path against Python's `LOCK_FILENAME` and exercise contention with a real recorder. A held lock covers the time before PID publication. Check PID records too for legacy recorders without locks. An unavailable or changed directory, busy lock or uncertain identity defers exit.
- Evaluate eligibility before the usual Quit can cancel or stop anything. Close work admission, acquire the applicable locks and verify that admitted work has drained before continuing Sparkle or authorizing exit. Keep the reservation until termination. On a declined or timed-out Quit, abort or a stale attempt, release only that attempt's resources. A retry takes a fresh reservation.

### Dependencies

- Sparkle 2.11.2 (MIT), embedded. Its licence text goes into the bundle.

### Integration Seams

| Seam | Writer | Caller | Contract |
|------|--------|--------|----------|
| Candidate state | `UpdateModel` | `SparkleUpdater` and Quit path | Candidate may install on exit from preparation through confirmed discard. A timeout retires a Quit attempt and leaves the candidate pending |
| Restart gate | `RecorderModel` | `SparkleUpdater`, Settings Quit and AppDelegate | Hold shared admission and relevant recorder locks through exit. Reject a busy, stale or unproven reservation before any Stop, cancellation or successful Quit reply |
| Recorder consent | Existing `RecorderModel`, `SetupModel` and `RuntimeInstaller` | User after app replacement | An outdated managed runtime follows the existing consent flow for each requested install |
| Feed | `make_appcast.py` | Sparkle in installed apps | Versions match the tag and mounted bundle. Enclosure URL, byte length and signature point to the verified DMG |
| Feed address | `_redirects` and `release_publish.sh` | Sparkle in installed apps | Stable URL. Only a verified and smoke-passed draft takes the Latest slot through the publication gate |

## Architecture & Call Flow

```mermaid
graph LR
    U[User] -->|"click Update"| P[Onoats.app panel]
    P --> UM[UpdateModel]
    UM --> S[Sparkle in the app]
    S -->|"daily check while idle"| W["onoats.dev/appcast.xml"]
    W -->|302| G[GitHub release assets]
    S --> A[Sparkle Autoupdate helper]
    A -->|"successful replacement and launch"| N[New Onoats.app]
    N -->|"offers recorder update when needed"| C[Existing recorder setup]
    U -->|"approves recorder update"| C
    C --> R[RuntimeInstaller]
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
    O->>U: notice in the panel while Sparkle session stays open
    U->>O: Update
    O->>S: show the update window
    U->>S: Install
    S->>S: download and validate
    Note over O,H: Prepared candidate can install on ordinary Quit
    U->>S: Install and Relaunch
    S->>O: shouldPostponeRelaunchForUpdate
    O-->>O: wait for eligibility and reserve admission and recorder locks
    O->>S: invoke continuation once
    H->>O: Quit request
    O-->>O: revalidate before Stop, cancellation or exit
    alt eligible exit and successful replacement
        H->>N: replace and open
        N->>N: check existing recorder version
        opt managed recorder needs an update
            N->>U: offer recorder setup
            U->>N: approve recorder update
            N->>U: installation progress
        end
        N->>U: Start is available when the recorder is ready
    else Quit gives up
        O-->>O: release this reservation and keep the candidate guarded
    end
```

| Step | Trigger | Enters context | Cleared/persisted | Turn boundary |
|------|---------|----------------|-------------------|---------------|
| 1 | Daily check while idle | Feed item | Sparkle keeps the session active while the reminder waits | Session finishes after the user acts |
| 2 | User chooses Install | Download and candidate guard | Sparkle can prepare installation before Install and Relaunch | Candidate prepared or attempt ends |
| 3 | Install and Relaunch or ordinary Quit | Shared admission and recorder-lock reservation | Timeout releases the reservation. Candidate guard persists until discard or exit | Final termination check |
| 4 | Replacement launches | Existing app and recorder version check | Outdated managed recorder offers setup | First settled poll |
| 5 | User confirms recorder setup | Existing managed runtime install request | Progress, result and explicit Retry | Recorder ready or failure shown |

## Testing Notes

### Test Approach

- Harness the restart state space across ours, external, pre-PID, absent or unknown recorder state, a waiting Start, recovery, child admission and each auxiliary operation. Test lock contention, a directory change, legacy PID-only state and cleanup of a stale reservation. Exercise both Quit callers, early download cancellation, dismissal of a prepared candidate, a generic cycle completion, confirmed discard, timeout and an eligible retry.
- Exercise the existing recorder setup after Sparkle and manual replacement. Verify the question appears for an outdated managed runtime and that an install needs explicit consent. Check current runtime and explicit CLI, repeated launches, success, failure and Retry.
- Run the real updater against a controlled feed. Check read-only DMG and translocated launch, and preference persistence. Seed `SUSendProfileInfo=true` and assert that requests omit profile fields. Leave the notice open beyond the next due check, verify the pause and resumption, and exercise both manual entry points. Confirm that discovery opens no window and downloads no DMG before Install.
- Make each release gate fail alone and assert zero uploads. Cover cached and downloaded pin mismatch, invalid signature, wrong signing account, placeholder or absent key, stale mounted build, prior tag handling, wrong symlink/layout and detach failure. Confirm exactly three assets on success, the observed subset after interruption, and a resume that sends only missing verified originals.
- Test the publication entry point with missing, altered or replaced remote assets, a smoke result for another tag or file, and draft state changing between checks. Assert it selects Latest only after all matches. Exercise the two baselines, production feed restoration and notes-only publication without moving Latest. Verify clean-Mac first open, retained audio grants, recorder consent and recording after update.

### Test Results

- (fill in)

### Edge Cases Tested

- (fill in)

## Acceptance Criteria

- A clean Mac installs from the DMG by dragging, and records.
- The installed app updates through `https://onoats.dev/appcast.xml` to a higher build and retains both audio grants. When the managed recorder needs an update, existing setup asks for consent, installs the matching version, and recording works.
- An accepted update waits through recording and other R7 blockers. A timed-out Quit reopens work admission, and the next eligible exit finishes the pending update once.
- The uploader refuses an invalid key, framework, build, layout or signature and uploads exactly three verified draft assets after its gates pass. The publication gate checks their hosted bytes and the draft smoke. Verify the production feed, and verify live recovery if publication fails.
- `release_check.sh` rejects a build number that did not grow. The full suite, native harnesses, `ruff` and the site checks pass. The release and install docs describe the DMG and updater.

<!-- reviewed: 2026-12-31 @ 1cf53dc7a8ddb37df55f8c9c4aa4a2bb4c4630ed -->

## Progress

- [x] Phase 1: Prove one update end to end
- [x] Phase 2: The DMG
- [x] Phase 3: Embed Sparkle
- [x] Phase 4: Verify recorder setup after replacement
- [x] Phase 5: Build the release workflow

## Findings

- 2026-12-30, scratch folder: an app built with `swiftc -F … -framework Sparkle` and an rpath of `@loader_path/../Frameworks` starts and creates `SPUStandardUpdaterController`. The unpacked framework is 3.0 MB and universal; a ULFO DMG of that test app is 1.1 MB. The pinned SHA-256 matches the download.
- 2026-12-30, source only, not run: `Downloader/SPUDownloader.m` uses a default `NSURLSession` and does not handle redirects itself, so they are followed. Phase 1 has to show it.
- 2026-12-30, plan review `20261230T210619Z`: tied recorder consent to verified replacement, rechecked restart eligibility at Quit, moved upload cutover behind signing and appcast checks, and required an older recorder in the smoke. GitHub confirms PR #86 is the intended prerequisite. The new Finder layout directory is created in Phase 2.
- 2026-12-30, Phase 1 on arm64 macOS 27.2.1 (26B131). The pinned Sparkle 2.11.2 archive matched its checksum. A disposable `LSUIElement` used the release certificate and a file-only test key. The scripted standard driver supplied the Install choices. The loopback `SUFeedURL` in the test bundle returned 302, then the feed and ULFO DMG returned 200. Build 2 installed with XPC services, headers and modules stripped. Its CDHash matched the candidate, its designated requirement matched build 1 and its bundle had no quarantine attribute. This local feed did not exercise browser-download Gatekeeper.
- Restart trace, 17:14:52–17:24:57 local. Build 1 remained installed for the full 600-second postponement. The released continuation triggered `willInstallUpdate` and a delayed Quit. The app replied no and stayed open. A retry with a delayed yes installed and relaunched build 2. In separate trials, ordinary Quit and force-quit during postponement installed build 2 without the continuation or `willInstallUpdate`. The app-controlled Quit path must account for a prepared update even while the continuation still waits.
- Signing and location checks passed on the administrator account. Same-certificate EdDSA key rotation installed, and changing both signing identities caused Sparkle error 4005 and left build 1 running. Test copies updated and relaunched directly in `~/Applications` and `/Applications` without authentication interaction. Standard-user installation and logout remain untested.
- **Phase 1 blocked on R9.** After a declined Quit, the spike made its destination read-only and retried. Build 1 remained on disk after exit, but a manual copy of the exact target build at the same path launched with the pending approval. A second installed copy also saw the approval. Both Sparkle and manual launches used the new app itself as the sender of the opening Apple event. The in-process updater exposed no verified completion handoff. Keep Phase 1 open and stop before product changes. The detailed trace is in `/private/tmp/onoats-sparkle-phase1.dxvmwV`, with both disposable keys removed. [Sparkle relaunch source](https://github.com/sparkle-project/Sparkle/blob/2.11.2/Sparkle/InstallerProgress/InstallerProgressAppController.m)
- 2026-12-30, owner decision after the spike. Keep the existing recorder consent prompt after Sparkle or manual replacement. Phase 1 passed the app packaging and termination tests under the revised scope. The clean-account release smoke still covers the standard user, browser Gatekeeper and logout. This revision supersedes review marker `d47ea6fcd332ec5be18abd0f8cc4702a5727fb35`.
- 2026-12-30, re-review `20261231T030435Z`. Kept Sparkle's idle schedule and documented the open-notice pause. Pinned candidate and Quit reservation lifetimes, terminal recorder lock coverage, both Install choices, two smoke baselines and the publication and recovery gates. The direct ULFO probe preserved a genuine Finder layout, the exact three entries and the signed app's CDHash. Dummy layout bytes did not survive the same build.
- 2026-12-30, Phase 2. The standalone builder verified a signed fixture with Sparkle's nested helpers and framework symlinks. The read-only APFS/ULFO image retained the genuine Finder layout, the Applications link and the app's CDHash. On macOS 27.2.1, APFS cloning let `ditto` preserve extended attributes despite the copy flags. The builder clears attributes only on the staging tree and leaves symlink targets alone. The mounted-image regression also checks that the source attribute remains intact. macOS warns about the attach and detach commands. Both still passed on the release Mac. The release-upload test file passed 239 tests with three tool-availability skips.
- 2026-12-30, Phase 3. The signed local build embeds Sparkle 2.11.2 and retains the audio-grant designated requirement on the app and capturer. The signed fixture pair, local recorder wheels, appcast and verified candidate DMG are documented in `/private/tmp/onoats-f4.y6uKQX/README.md`. The baseline followed the feed redirect without profile fields or a DMG request, including with a stored profile preference set to true before launch. A read-only launch made no update requests. The visible notices, app replacement and recorder consent remain Phase 4 checks.
- The restart reservation records each acquired flock before checking the public paths. A deterministic probe reproduced the leak before the fix and confirmed that cancellation releases the lock during both pathname and legacy PID verification. A missing configured data root defers a prepared update. The app can create `.active/onoats.lock` inside an existing root before that directory has recorded.
- Phase 3 verification passed in separate runs. The Python contract and release suites passed 373 tests, the panel harness passed 9 checks, and the recorder harness completed 687,427 default-depth interleavings. The final source passed the recorder harness's other cases and the lock cancellation probe after the review fix. `SttChoicesHarness.swift` also needed a fixture correction because the shell temporarily reused the descriptor number under test. It now compares the child's descriptor to the original file's identity.
- 2026-12-31, fixture feedback. General now shows the pending version and **View Update…** as soon as Sparkle reports an offer. General and the recording panel use the same offer state. The native app built and the non-interleaving recorder harness passed.
- 2026-12-31, Phase 4. Real Sparkle refused ordinary Quit before and after **Install and Relaunch** while a scratch terminal recorder held the lock, both with a published PID and before publication. The pre-PID run suspended the exact terminal recorder after verifying the held lock, then resumed it for graceful cleanup. In both runs Sparkle automatically replaced build 101 with signed build 102 after the recorder stopped.
- The relaunched fixture blocked Start and asked separately before updating its managed recorder. With the local 1.9.1 wheel withheld, the approved install showed progress and failed with 1.9.0 still current. Restoring the wheel and pressing **Retry** installed a verified 1.9.1. The native harnesses passed, including 687,427 interleavings and cases for multiple copies, explicit `cliPath` and build-only replacements. The live second-copy test used scratch paths. Evidence is in `/private/tmp/onoats-f4.y6uKQX/phase4-smoke-receipt.md`.
- 2026-12-31, release decision. The first DMG release must include the tested and merged updater and [`onoats start`](20261230-feature-onoats-start.md) branches. Phase 5 develops and tests the workflow with disposable fixtures. Final signing and publication belong to the later release run from a commit that contains both merges.
- 2026-12-31, Phase 5. The uploader verifies and uploads the same private snapshot of the signed DMG, checksum, and appcast. It rejects extra draft assets, verifies existing bytes on resume, and never deletes an asset. The publisher binds the smoke receipt to the release ID, target, asset IDs, and verified bytes before selecting Latest. The production Sparkle public key matches the release Mac’s Keychain account. The first release still needs the private-key backup and both tested feature merges.
- The Phase 5 suite passed 944 tests with three host-availability skips. The real Darwin fixtures, offline GitHub cases, and site contract passed. The release and publication commands were exercised with fixtures. Published assets were accessed only for read-only CLI compatibility checks.
- 2026-12-31, branch review. Pre-tag verification, upload and publication use the two merge commits recorded by the first DMG release change. The pre-tag gate requires both commits on the target's history. The upload and publication gates also check the tag and main directly against GitHub. The release change fills the pending values only after both PRs pass and merge.
- The same review found stale Quit protection after Sparkle skipped a prepared build or rejected its archive, and repeated worker submissions after a lock check timed out. Both regressions reproduced on the Phase 5 checkpoint. The fixes passed the pinned Sparkle adapter check and the full recorder harness. The restart reservation still defers a prepared update when its configured recorder folder is unavailable.
- 2026-12-31, follow-up review. Sparkle 2.11.2 ends the cycle without waiting for its installer to acknowledge a skip. Onoats drops that relaunch continuation and keeps Quit guarded while the prepared update might still apply. When no folder was configured, the first guarded exit initializes the implicit default under the user's home before taking the normal recorder lock. An unavailable custom folder still defers exit. A timed-out check continues to occupy a slot for its folder set, and a changed set can run a new check up to four outstanding workers.

- 2026-12-31, follow-up review. The build seals production updater settings only for the pinned release signer. A guarded exit needs a verified recorder folder even when the default exists and is idle. The panel derives recorder activity messages from current state so they clear when the recording finishes.

## Promoted Decisions

## Issues & Solutions

## Final Results
