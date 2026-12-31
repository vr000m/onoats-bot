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
- The app keeps its self-signed certificate. A browser download may need **Open Anyway** in System Settings. Sparkle attempts to remove quarantine from the replacement. The clean-Mac smoke must verify whether a second override is needed.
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
- R3. An app running from a read-only volume or a translocated path shows the move-to-Applications notice and disables scheduled and manual update entry points.

**Updater**

- R4. Sparkle is pinned by version and SHA-256, as `uv` is. The build needs no Xcode project and no Swift package.
- R5. Sparkle schedules daily checks while its persisted switch is on and sends no system profile. The app requires an explicit Install choice before downloading an update or preparing its installation.
- R6. A scheduled check that finds a version shows a notice in the panel and opens no window. A click on it, or **Check for Updates…**, opens Sparkle's window.
- R7. A visible recorder, including one started in a terminal, unknown recorder state, a waiting Start, recovery, an install, a model download or a permissions test blocks an update restart. The panel says what is holding it. Before releasing Sparkle, close shared work admission and verify that admitted work has drained. Every app-controlled exit that can finish a staged update rechecks eligibility.
- R8. A Quit timeout leaves the app open and restores work admission. An accepted pending update can install at the next eligible exit. An ordinary Quit with no staged update keeps its current behavior.
- R9. A verified Sparkle replacement can update the managed recorder without a second question when the app needs `.update` and recording is idle. The panel shows progress and offers an explicit Retry after failure. Phase 1 must prove a completion handoff before implementing this path.
- R10. An app that the user replaced by hand, and one with an explicit `cliPath`, behave as today.
- R11. The mic and system-audio grants survive the update: the designated requirement does not change.

**Release**

- R12. The upload verifies the app's `SUPublicEDKey`, the Keychain account used to sign the DMG and the signature on the exact output bytes.
- R13. `scripts/release_check.sh` requires a numeric `CFBundleVersion` greater than the previous stable release tag's. The upload verifies both version fields on the mounted app against the target tag.
- R14. The draft's appcast becomes public when the verified release is published and selected as Latest. Later releases can become Latest only after their updater assets pass the same gates.

## Review Focus

- The order around the restart: who may still spawn, what Quit stops, and what is left if Quit gives up (R7, R8).
- The one-time approval for the recorder (R9): it must never install after a manual replacement, for another version, or twice.
- The trust chain: feed, DMG signature, code signature. See "What protects an update".
- Bundle signing: nested code in `Sparkle.framework`, and that only the capturer and the bundle carry the identifier that the grants key on.
- The release script: no asset is uploaded before all gates pass, and none is overwritten or deleted.

## Implementation Checklist

Run the phases in order on the release Mac. Start implementation after [PR #86, the 1.9.0 release documentation](https://github.com/vr000m/onoats-bot/pull/86), merges and the branch includes its changes to the docs and upload tests.

### Phase 1: Prove one update end to end

**Impl files:** none in the repository; a throwaway app in a scratch folder
**Test files:** none
**Test command:** `true`
**Goal:** Prove the self-signed update, restart control and recorder approval handoff before product changes.

- Build two versions of a small `LSUIElement` app that links Sparkle, with the bundle id `net.varunsingh.onoats.spike`, signed with the "Code Signing" identity. Use a throwaway EdDSA key from a file, never the Keychain.
- Serve a local feed and DMG behind a 302. Record the test-only feed override for Phase 5. Keep it out of signed production settings.
- Record callback order and outcomes for Install, ten minutes of postponement, a normal Quit during postponement, a delayed or declined termination reply, retry and an eligible exit. Exercise logout and force quit separately. A helper may finish a prepared update on exit without the continuation. Identify the supported seam that controls preparation or every eligible app-controlled exit. Verify that timeout recovery preserves R7 and R8.
- Identify and demonstrate evidence observable at launch that ties this Sparkle transaction's successful replacement to the exact bundle path and build. Test interrupted install, manual replacement with the identical target build, another installed copy and replay. A callback fired before replacement and a version, path or signature match are insufficient evidence of completion.
- Verify both target folders with an administrator and a standard user. Record prompts, designated requirement, quarantine and whether an override is needed. Verify the precise framework layout intended for Phase 3. Test same-certificate key rotation and rejection when the archive signature and replacement identity both fail.
- Stop before implementing if the shipped layout, restart control or completion handoff fails. Return to the owner with the observed constraints before changing R7–R11 or the signing policy.

### Phase 2: The DMG

**Impl files:** `native/build_release_dmg.sh, native/dmg/DS_Store, native/README.md`
**Test files:** `tests/test_release_upload_script.py`
**Test command:** `uv run --extra portaudio pytest tests/test_release_upload_script.py -q`
**Goal:** Verify the DMG locally before the release uploader switches formats in Phase 5.

- Stage with `ditto --norsrc --noextattr --noqtn` into an empty folder, add the symlink and `.DS_Store`, and build with `hdiutil create -volname Onoats -fs APFS -format ULFO`.
- Attach read-only with `-nobrowse` at a private mount point. Check the exact entry names and types, the symlink target `/Applications`, the saved layout bytes, the app signature and cdhash. Detach on exit and report a failed detach without removing the mount point.
- Create `native/dmg/` and commit the Finder layout as `DS_Store`. Stage it as `.DS_Store`. Document how to make it and verify both icon positions in Finder.
- Keep this builder local and independent of GitHub and release keys. Test a real Darwin mount, incorrect entries and symlink target, signature mismatch and detach failure.

### Phase 3: Embed Sparkle

**Impl files:** `native/sparkle-pin.txt, native/Makefile, native/onoats-menubar/Info.plist, native/onoats-menubar/Sources/SparkleUpdater.swift, native/onoats-menubar/Sources/UpdateModel.swift, native/onoats-menubar/Sources/OnoatsMenuBarApp.swift, native/onoats-menubar/Sources/SettingsPanelView.swift, native/onoats-menubar/Sources/RecordingPanelView.swift, native/onoats-menubar/Sources/RecorderModel.swift, native/onoats-menubar/Sources/SessionProcess.swift, native/onoats-menubar/Sources/CommandLineChecks.swift, native/onoats-menubar/Sources/FirstRunView.swift, native/update-hosts.txt, native/test_recorder_model.sh, native/test_panel_appearance.sh`
**Test files:** `native/onoats-menubar/Tests/RecorderModelHarness.swift, tests/test_release_meta.py, tests/test_native_contract_parity.py`
**Test command:** `bash native/test_recorder_model.sh && bash native/test_panel_appearance.sh && uv run --extra portaudio pytest tests/test_release_meta.py tests/test_native_contract_parity.py -q`
**Goal:** Sparkle is reached from one file. Everything that decides something is in `UpdateModel`, which the harness runs without Sparkle.

- `make fetch-sparkle` verifies the cached or downloaded archive before unpacking. Test rejection of a correctly named archive with altered bytes, including a cached copy. Make the verified framework a dependency of the menu-bar link step so parallel builds cannot race it.
- Copy with `ditto` to preserve the framework symlinks. Strip `XPCServices`, headers and modules only after Phase 1 passes with that exact layout. Sign `Autoupdate`, `Updater.app` and the framework before the capturer, `uv` and the app. Preserve the Sparkle identifiers, add the licence to the resource allowlist and verify the exact framework contents, signatures and audio-grant designated requirement.
- Set `SUScheduledCheckInterval` to 86400 and `SUEnableAutomaticChecks` to true. Set `SUEnableSystemProfiling`, `SUAllowsAutomaticUpdates` and `SUAllowsPackageUpdates` to false. Use a test-only feed and public key in development builds. Leave the updater inactive in normal builds until the production `SUFeedURL` and `SUPublicEDKey` land with the upload cutover.
- `SparkleUpdater.swift` alone imports Sparkle and owns `SPUStandardUpdaterController`. Use the standard driver's gentle-reminder delegates to suppress scheduled windows and the controller action to bring the update forward. Read and write Sparkle's own check preference and last-check time.
- `UpdateModel` owns the staged update and its continuation on the main actor. `RecorderModel` owns the shared `AdmissionGate` reservation and eligibility. Wait until R7 allows reservation, close admission, then confirm that no admitted spawn or work remains before calling the continuation once. Start reports `.updating`. Recheck R7 at the actual termination boundary, including later attempts after a timed-out Quit. Match teardown and reopening to the reservation that owns the current attempt.
- Settings, General: "Check for updates automatically", **Check for Updates…**, and the time of the last check. The setup window's first page says that the app asks onoats.dev and GitHub once a day, and where to turn it off.
- Block updates and show the move notice on a read-only volume or a translocated path. Show a path-specific notice for a second `Onoats.app` with our bundle id in the other Applications folder.
- `native/update-hosts.txt` holds the hosts and is compared with the Swift list, as `runtime-hosts.txt` is.

### Phase 4: The recorder follows the app

**Impl files:** `native/onoats-menubar/Sources/SetupModel.swift, native/onoats-menubar/Sources/SparkleUpdater.swift, native/onoats-menubar/Sources/UpdateModel.swift, native/onoats-menubar/Sources/RuntimeInstaller.swift, native/onoats-menubar/Sources/RecorderModel.swift, native/onoats-menubar/Sources/RecordingPanelView.swift`
**Test files:** `native/onoats-menubar/Tests/RecorderModelHarness.swift, native/onoats-menubar/Tests/RuntimeInstallerHarness.swift`
**Test command:** `bash native/test_recorder_model.sh && bash native/test_runtime_installer.sh`
**Goal:** One verified app replacement can authorize one matching managed recorder update.

- Capture user consent for the specific Install choice. Use the Phase 1 completion handoff to bind it to the installed bundle path, the exact `CFBundleVersion` and its `CFBundleShortVersionString`. `willInstallUpdate` reports intent before installation. An ordinary Quit, abort or failed replacement supplies no completion proof on its own.
- After the first settled poll, route only verified approval, the managed CLI and `neededInstall == .update` through `SetupModel.installApproved`. Retain a matching approval while recorder eligibility is temporarily busy or unknown. Discard stale, mismatched, unverifiable or already-used approval. Offer ordinary setup when consent is needed.
- `RuntimeInstaller` owns preflight and the admission transition. Revalidate the build, managed CLI, exact `.update` request and work admission after asynchronous preflight. Claim and durably consume the approval in a serialized transition before launching work, including across app copies. When consumption cannot be persisted, take the ordinary consent path. Bind every deferred result to the originating request.
- Show progress in the panel without opening setup. On preflight or install failure, expose the existing explicit Retry path and retire the automatic attempt. An unrelated install, a manual replacement or an explicit `cliPath` gets the usual consent flow.

### Phase 5: Publish

**Impl files:** `native/release_upload.sh, native/make_appcast.py, native/onoats-menubar/Info.plist, scripts/release_check.sh, site/public/_redirects, site/scripts/check_site.py, native/README.md, AGENTS.md, README.md, docs/installation.md, docs/menu-bar.md, site/public/index.html, site/public/llms.txt, CHANGELOG.md`
**Test files:** `tests/test_release_upload_script.py, tests/test_make_appcast.py, tests/test_release_meta.py, tests/test_site_contract.py`
**Test command:** `uv run --extra portaudio pytest tests/test_release_upload_script.py tests/test_make_appcast.py tests/test_release_meta.py tests/test_site_contract.py -q`
**Validation cmd:** `just --justfile site/justfile check`
**Goal:** A release without a working update path cannot be uploaded by accident.

- Generate the release-Mac key with `generate_keys --account onoats` and document the password-manager backup. Commit the public key and production feed settings in the source before tagging. Build and sign from that clean tag. Keep the private key out of output and the repository.
- Switch the uploader to the Phase 2 builder in the same change as the production key, appcast generation and all three asset gates. Preserve gates 1–7 and interruption diagnostics for all assets. Recheck the draft just before uploading and refuse existing asset names. Never overwrite or delete assets during recovery.
- Add the builder, `hdiutil` and the pinned signing tools to the tool checks and selftest seams. Verify the mounted app's designated requirement, pinned framework, key and both version fields against the release inputs. Require a nonempty valid public key that matches `generate_keys --account onoats -p`. Run `sign_update --account onoats -p` on the verified DMG and verify the result with that same account before uploading.
- `make_appcast.py` writes and reads back one item against the verified app and DMG. Pin both version fields, minimum macOS version, `sparkle:hardwareRequirements` as `arm64`, the tag-specific HTTPS enclosure, its byte length and signature, and the release page link. Check that the checksum file also covers those DMG bytes.
- `release_check.sh` compares the checked commit with the preceding stable release tag, excluding the target tag when present. Fail on a missing baseline or malformed build field. The uploader separately compares the mounted candidate with the target tag.
- Publish and verify availability of the exact matching recorder wheel on PyPI before the draft smoke. For the first Sparkle release, make a disposable updater-enabled baseline with an older `CFBundleShortVersionString`, a lower build and that older version's installed recorder. Serve an isolated fixture feed pointing at the unchanged, verified draft DMG. Verify the app replacement, actual recorder update, progress and first recording before publishing.
- Deploy the 302 rule for `/appcast.xml` before publishing. Check publicly while the target is still a draft that it cannot be selected. On the first cutover there may be no feed yet. For later releases the prior verified feed stays live. Publish the verified release as Latest, then check the production redirect, feed, enclosure bytes and an update from the older baseline. If the check fails, stop and report the release state.
- Document the rule for later releases: keep notes-only or incomplete releases out of Latest. Document clean-browser DMG install, both Applications folders, update preferences, the final manual step for 1.9.0 users and the proven key-recovery paths.

## Technical Specifications

### Files to Modify

- `native/release_upload.sh` preserves gates 1–7 and cuts over to the verified DMG, checksum and appcast together in Phase 5.
- `native/Makefile` owns the verified Sparkle dependency, framework resources, `-F` / `-framework Sparkle` / `-rpath @loader_path/../Frameworks` and nested signing order.
- `native/onoats-menubar/Info.plist` owns the updater settings and release build metadata. The baseline is 1.9.0, build 4, macOS 14.4.
- `RecorderModel.swift`, `SessionProcess.swift` and `OnoatsMenuBarApp.swift` share the existing work-admission and termination path with the updater. `CommandLineChecks.swift` adds `.updating`.
- `SetupModel.swift` routes an approved `.update` request to `RuntimeInstaller.swift`, which owns preflight, revalidation and the claim.
- `tests/test_release_meta.py` extends the exact signing-list test and the protection that only the capturer and app satisfy the app's audio-grant requirement.

### New Files to Create

- `native/sparkle-pin.txt` - `2.11.2 5bf1bedbee125ed4de7fa2499969976ba5bd8e2a5bd0c2e3a6ad8757178ac528`
- `native/build_release_dmg.sh`, `native/dmg/DS_Store`, `native/make_appcast.py`, `native/update-hosts.txt`
- `native/onoats-menubar/Sources/UpdateModel.swift`, `native/onoats-menubar/Sources/SparkleUpdater.swift`
- `site/public/_redirects`, `tests/test_make_appcast.py`

### What protects an update

Sparkle 2.11.2 first applies its basic update policy. For a regular app, its validator accepts a valid archive signature for the installed app's key or a valid code signature matching the installed app's designated requirement. When the old archive signature fails and the replacement declares a key, Sparkle also verifies against the replacement key. A valid archive signature still requires any code signature present on the replacement to be valid. [Pinned validator](https://github.com/sparkle-project/Sparkle/blob/2.11.2/Sparkle/SUUpdateValidator.m)

The same certificate is the planned recovery path for a lost EdDSA key. Require Phase 1 evidence for self-signed rotation before documenting recovery. Losing the certificate affects the existing audio grants. Losing both credentials requires a manual download.

### Architecture Decisions

- **Unsigned HTTPS feed.** Keep the post-extraction verification path for self-signed key recovery. A compromised feed can hide an update or misstate its metadata. The installer checks the signed app's actual build against the installed build. Disable package updates and keep JavaScript in release notes off. [Sparkle configuration](https://sparkle-project.org/documentation/customization/) · [Pinned plain installer](https://github.com/sparkle-project/Sparkle/blob/2.11.2/Autoupdate/SUPlainInstaller.m)
- **One full DMG per release.** The one-item appcast writer checks its explicit inputs. The app is code-signed and EdDSA covers the complete DMG.
- **Standard Sparkle UI.** Sparkle owns the version, download and errors. The app owns the scheduled notice and decides when Sparkle may request a restart.
- **One exit owner.** The existing Quit path handles all app-controlled termination. While a staged update might install on exit, revalidate externally observed recorder state and work admission before allowing it. Phase 1 must show that the Sparkle handoff can enforce this boundary.
- **One runtime owner.** `RuntimeStore` remains the owner of runtime changes. `SetupModel.installApproved` accepts an approved `.update` request. Sparkle callers need verified completion and one-time consent. The later `onoats start` caller must supply its own explicit user approval.

### Dependencies

- Sparkle 2.11.2 (MIT), embedded. Its licence text goes into the bundle.

### Integration Seams

| Seam | Writer | Caller | Contract |
|------|--------|--------|----------|
| Restart gate | `RecorderModel` and `UpdateModel` | `SparkleUpdater` and AppDelegate | Reserve shared admission before continuing Sparkle, recheck on every app-controlled termination that can install, and release the matching reservation on timeout or abort |
| Recorder approval | Phase 1 completion handoff and `UpdateModel` | `SetupModel.installApproved` and `RuntimeInstaller` | Exact installed path and both version fields, consumed once when the installer admits a matching managed `.update` |
| Feed | `make_appcast.py` | Sparkle in installed apps | Versions match the tag and mounted bundle. Enclosure URL, byte length and signature point to the verified DMG |
| Feed address | `_redirects` and release publication | Sparkle in installed apps | Stable URL. Only releases with verified updater assets can take the Latest slot |

## Architecture & Call Flow

```mermaid
graph LR
    U[User] -->|"click Update"| P[Onoats.app panel]
    P --> UM[UpdateModel]
    UM --> S[Sparkle in the app]
    S -->|"daily check"| W["onoats.dev/appcast.xml"]
    W -->|302| G[GitHub release assets]
    S --> A[Sparkle Autoupdate helper]
    A -->|"successful replacement and launch"| N[New Onoats.app]
    N -->|"verified completion and one-time consent"| R[RuntimeInstaller]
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
    S->>S: download and validate
    S->>O: shouldPostponeRelaunchForUpdate
    O-->>O: wait for eligibility and reserve shared admission
    O->>S: invoke continuation once
    S->>O: willInstallUpdate reports intent
    H->>O: Quit request
    O-->>O: revalidate before allowing exit
    alt eligible exit and successful replacement
        H->>N: replace and open
        N->>N: verify completion and claim one managed update
        N->>U: progress, then Start
    else Quit gives up
        O-->>O: reopen admission and keep the update pending
    end
```

| Step | Trigger | Enters context | Cleared/persisted | Turn boundary |
|------|---------|----------------|-------------------|---------------|
| 1 | Daily check | Feed item | Notice in memory; last check time in Sparkle's defaults | Check ends |
| 2 | User chooses Install | Candidate DMG and consent for that attempt | Sparkle owns the downloaded app | Validation and preparation |
| 3 | Restart or eligible exit | Shared reservation and staged update | Reopen admission on timeout or abort | Final termination check |
| 4 | Replacement launches | Completion evidence, exact bundle and recorder status | Wait for settled state and discard unmatched approval | Installer revalidates after preflight |
| 5 | Installer claims request | Consumed one-time approval | Progress, result and explicit Retry in the panel | Managed recorder ready or failure shown |

## Testing Notes

### Test Approach

- Harness the restart state space across ours, external, absent or unknown recorder state, a waiting Start, recovery, child admission and each auxiliary operation. Exercise Sparkle abort, delayed Quit, timeout, stale callback and another exit. Check ordinary Quit separately. Confirm the real Sparkle flow in Onoats with a timed-out Quit, an external recorder arriving before another exit and an eventual eligible exit.
- Harness approval across install success, failure or cancellation, matching or different bundle and build, a manual copy of the identical build, two app instances and another launch. Change the CLI selection, work admission or recorder state during preflight. Assert one claim and one install, visible progress, failure and Retry that requires explicit action.
- Run the real updater against a controlled feed. Check pre-copy launch from a browser-downloaded read-only DMG, translocation, automatic-check preference persistence, no system profile or unrequested DMG, notice-only discovery and both manual entry points. Verify clean-Mac first open, audio grants and recording after update.
- Make each release gate fail alone and assert zero uploads. Cover cached and downloaded pin mismatch, invalid signature, wrong signing account, placeholder or absent key, stale mounted build, prior tag handling, wrong symlink/layout and detach failure. Confirm exactly three assets on success and the observed subset after an interrupted upload.
- Check the public feed during the draft and after publication. Verify the first-release baseline uses a different recorder version and the final smoke exercises an actual recorder update.

### Test Results

- (fill in)

### Edge Cases Tested

- (fill in)

## Acceptance Criteria

- A clean Mac installs from the DMG by dragging, and records.
- The installed app updates through `https://onoats.dev/appcast.xml` to a higher build, retains both audio grants and records with the actual updated recorder. The verified Sparkle path uses the original approval once. An identical manual replacement still requires consent.
- An accepted update waits through recording and other R7 blockers. A timed-out Quit reopens work admission, and the next eligible exit finishes the pending update once.
- The uploader refuses an invalid key, framework, build, layout or signature and uploads exactly three verified draft assets after its gates pass. The public feed selects the verified build only after it becomes Latest.
- `release_check.sh` rejects a build number that did not grow. The full suite, native harnesses, `ruff` and the site checks pass. The release and install docs describe the DMG and updater.

<!-- reviewed: 2026-12-31 @ d47ea6fcd332ec5be18abd0f8cc4702a5727fb35 -->

## Progress

- [ ] Phase 1: Prove one update end to end
- [ ] Phase 2: The DMG
- [ ] Phase 3: Embed Sparkle
- [ ] Phase 4: The recorder follows the app
- [ ] Phase 5: Publish

## Findings

- 2026-12-30, scratch folder: an app built with `swiftc -F … -framework Sparkle` and an rpath of `@loader_path/../Frameworks` starts and creates `SPUStandardUpdaterController`. The unpacked framework is 3.0 MB and universal; a ULFO DMG of that test app is 1.1 MB. The pinned SHA-256 matches the download.
- 2026-12-30, source only, not run: `Downloader/SPUDownloader.m` uses a default `NSURLSession` and does not handle redirects itself, so they are followed. Phase 1 has to show it.
- 2026-12-30, plan review `20261230T210619Z`: tied recorder consent to verified replacement, rechecked restart eligibility at Quit, moved upload cutover behind signing and appcast checks, and required an older recorder in the smoke. GitHub confirms PR #86 is the intended prerequisite. The new Finder layout directory is created in Phase 2.
- 2026-12-30, Phase 1 on arm64 macOS 27.2.1 (26B131). The pinned Sparkle 2.11.2 archive matched its checksum. A disposable `LSUIElement` used the release certificate and a file-only test key. The scripted standard driver supplied the Install choices. The loopback `SUFeedURL` in the test bundle returned 302, then the feed and ULFO DMG returned 200. Build 2 installed with XPC services, headers and modules stripped. Its CDHash matched the candidate, its designated requirement matched build 1 and its bundle had no quarantine attribute. This local feed did not exercise browser-download Gatekeeper.
- Restart trace, 17:14:52–17:24:57 local. Build 1 remained installed for the full 600-second postponement. The released continuation triggered `willInstallUpdate` and a delayed Quit. The app replied no and stayed open. A retry with a delayed yes installed and relaunched build 2. In separate trials, ordinary Quit and force-quit during postponement installed build 2 without the continuation or `willInstallUpdate`. The app-controlled Quit path must account for a prepared update even while the continuation still waits.
- Signing and location checks passed on the administrator account. Same-certificate EdDSA key rotation installed, and changing both signing identities caused Sparkle error 4005 and left build 1 running. Test copies updated and relaunched directly in `~/Applications` and `/Applications` without authentication interaction. Standard-user installation and logout remain untested.
- **Phase 1 blocked on R9.** After a declined Quit, the spike made its destination read-only and retried. Build 1 remained on disk after exit, but a manual copy of the exact target build at the same path launched with the pending approval. A second installed copy also saw the approval. Both Sparkle and manual launches used the new app itself as the sender of the opening Apple event. The in-process updater exposed no verified completion handoff. Keep Phase 1 open and stop before product changes. The detailed trace is in `/private/tmp/onoats-sparkle-phase1.dxvmwV`, with both disposable keys removed. [Sparkle relaunch source](https://github.com/sparkle-project/Sparkle/blob/2.11.2/Sparkle/InstallerProgress/InstallerProgressAppController.m)

## Promoted Decisions

## Issues & Solutions

## Final Results
