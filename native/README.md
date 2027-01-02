# onoats native (macOS) — build, sign, and TCC internals

This directory holds the native macOS half of the socket-audio path (dev plan
`docs/dev_plans/20260609-feature-milestone-b-macos-capture-menubar.md`). The pip
wheel ships **no** native code; it discovers the capturer via `ONOATS_CAPTURER_BIN`.

This README covers **build, signing, and TCC internals**. For the install
commands and day-to-day menu-bar usage, see the top-level
[README Quickstart](../README.md#quickstart) and
[Menu bar (macOS)](../README.md#menu-bar-macos).

> **Build-from-source + self-signed only.** No notarization, no Homebrew. The
> bundle is signed with a **stable self-signed "Code Signing" certificate** so the
> mic + system-audio TCC grants survive rebuilds. Public distribution (Developer ID
> + notarize) is out of scope here.

## Step 0 (one-time): create the stable self-signed "Code Signing" certificate

TCC persistence is keyed to the bundle's **designated requirement**, which derives
from the signing certificate. An **ad-hoc** signature (`codesign -s -`) gets a new
identity every build and re-prompts forever — so we use a stable self-signed cert.

**Scripted (recommended):**

```sh
make -C native cert     # idempotent; no-op if the identity already exists
```

This runs `make_cert.sh`: openssl generates a self-signed cert with the
code-signing EKU and imports it into your login keychain with codesign
pre-authorized — no password prompts (verified: codesign needs neither keychain
trust nor a partition-list fix). **Do not regenerate the cert once you have TCC
grants** — a new cert means a new designated requirement and macOS re-prompts
for everything; the script refuses to overwrite an existing identity for this
reason.

**Manual fallback (Keychain Access GUI):**

1. Open **Keychain Access** → menu **Keychain Access ▸ Certificate Assistant ▸
   Create a Certificate…**
2. Set:
   - **Name:** `Code Signing`  ← must match `IDENTITY` in the Makefile exactly
   - **Identity Type:** Self Signed Root
   - **Certificate Type:** **Code Signing**
   - (optional) tick *Let me override defaults* and extend validity to a few years.
3. Create it; it lands in the **login** keychain.
4. On the override pages, set **Certificate Type / Extended Key Usage = Code
   Signing** (the assistant defaults to *SSL Server* — if you leave it, the cert is
   not a codesigning identity). A long validity (e.g. 3650 days) saves re-doing it.
5. Verify the tool can see it — **without `-v`**:
   ```sh
   security find-identity -p codesigning
   ```
   You should see one line containing `"Code Signing"`. Note: `find-identity -v`
   (valid-only) will report `0 valid identities` for a self-signed cert because it
   is not in the system trust store — **that is expected and fine**. codesign signs
   with it regardless, and TCC keys on the cert *identity* (the designated
   requirement), not on keychain trust.

You only do this once. The same cert signs the capturer and the menu-bar `.app`.

## Install / update (the whole story)

```sh
make -C native setup     # fresh clone, one command: cert (no-op if the
                         # identity exists) → build + sign Onoats.app →
                         # ~/Applications + CLI → ~/.local/bin/onoats →
                         # `onoats init` (only when no config.toml yet)
```

`setup` is safe to re-run: the cert is never regenerated (that would
invalidate the TCC grants — `make_cert.sh` refuses), and an existing
`config.toml` is never touched. Updating after a `git pull` is
`make -C native install` (everything `setup` does minus cert + init).

For terminal-driven use without the menu-bar app there is
`make -C native setup-cli`: cert → build + sign the **bare** capturer
(`build/onoats-capturer`, signed with the same identity + identifier, so the
designated requirement matches the bundle's) → `install-cli` → guided init.
It prints the `AUDIO_SOURCE=socket ONOATS_CAPTURER_BIN=… onoats bot` run line
at the end. Same idempotency as `setup`. Caveat: launched from a terminal,
TCC grants attribute to the terminal app, not to onoats (see "Launch from
`~/Applications`" below); and a later `make build`/`make setup` recompile
drops the bare binary's signature — re-run `setup-cli` after updates.

`install-cli` (and so `install`, `setup`, `setup-cli`) installs the `macos`
extra by default. `uv tool install` replaces the environment's extras, so a
plain `make install` removes any other extra you added, such as
`diarization` or `portaudio` (PyAudio, for `onoats devices` and PortAudio
capture). Pass the full set to keep it:
`make -C native install EXTRAS=macos,portaudio,diarization`.

What each kind of change needs:

| Change                     | Needed action                                  |
|----------------------------|------------------------------------------------|
| Python source edits        | nothing (editable install picks them up)       |
| Python dependency changes  | `make -C native install-cli` (or full install) |
| Swift / bundle changes     | `make -C native install`                       |

The CLI is installed with `uv tool install --editable`, giving an isolated venv
under `~/.local/share/uv/tools/onoats/` and a stable shim at
`~/.local/bin/onoats`. The menu-bar app runs that CLI only because `install-cli` also
sets its `cliPath` default (a GUI app inherits no shell PATH, and the app never picks
the shim by itself). Without a `cliPath` it runs its own runtime
(`~/Library/Application Support/Onoats/runtime/current/venv/bin/onoats`); to go back to
that, run `defaults delete net.varunsingh.onoats cliPath`. Reinstalling the app
bundle does **not** re-prompt TCC: grants key on the designated requirement
(bundle id + cert), not the filesystem path or cdhash.

## Phase 5b: menu-bar launcher (`onoats-menubar/`)

`Onoats.app` is the single native bundle: the SwiftUI menu-bar app
(`Contents/MacOS/Onoats`, `LSUIElement` — no Dock icon) with the capturer
embedded at `Contents/MacOS/onoats-capturer`. One bundle id ⇒ one TCC identity;
both binaries are signed with the same identity + identifier (capturer first,
then the bundle), so the DR is unchanged from the capturer-only bundle and
existing TCC grants carry over.

Day-to-day usage (the window panel's Start/Stop/Seminar hierarchy, Flush,
Settings/Diagnostics, live display telemetry, per-run logs, and first-run TCC
prompts) lives in the [detailed menu-bar guide](../docs/menu-bar.md). The
internals behind that surface:

- **Launch from `~/Applications` via the GUI** — that's the point:
  LaunchServices makes `Onoats.app` its own TCC responsible process,
  restoring ~200 ms tap creation; terminal launches attribute grants to the
  terminal.
- **Start** runs `onoats bot` with `AUDIO_SOURCE=socket` and `ONOATS_CAPTURER_BIN`
  pointing at the embedded capturer. The CLI is the one that `cliPath` names
  (`defaults write net.varunsingh.onoats cliPath /abs/path`), else the app's own
  runtime.
- **Stop** asks the supervisor it spawned for a graceful drain — never the
  capturer directly. A verified external session routes Stop and Flush through
  the recorder-owned, generation-authenticated control socket; neither command
  falls back to PID signalling. Control requests and direct compatibility
  signals enter one Python `RecorderLifecycleController`; the control server and
  signal handlers are adapters, not independent locks or rotation owners.
- Quit requests the same owned graceful stop during startup and recording,
  then waits for the recorder and any in-flight Flush/Stop helper to exit.
  A 15-second timeout keeps the app open with a cleanup error and retained
  process handles. Quitting an external session leaves its recorder running.
  Log-out, Command-Q and AppleScript run this same Quit. Quit also waits for
  the last step of a runtime install.
- The Settings "Mic (me)" picker sets the macOS **default input device** because the
  capturer binds the system default at start — the only selection that
  actually applies. Named device+STT profiles are a follow-up (need capturer
  `--mic-uid`).
- The lifecycle model reads the Phase-5a status file
  (`<data_dir>/.active/onoats.status.json`, schema-guarded) with the pid file
  as liveness backstop. Display-only live data comes from the separate,
  versioned `<data_dir>/.active/onoats.ui.json`: fresh per-branch levels,
  branch/aggregate STT state, locked category, and the optional bounded
  transcript preview. The consumer rejects stale ownership, freshness, schema,
  numeric, and aggregate mismatches; missing telemetry degrades the panel and
  never changes recorder liveness or success. Snapshot writes and cleanup use
  one daemon I/O worker with bounded coalescing, so a slow data volume cannot
  block capture or app-requested recorder shutdown. If initial running-status
  publication fails after PID/control publication, recording and control remain
  live, UI telemetry is disabled for that run, and the app derives the result
  from the owned process exit and run log.
- Native liveness caches use the complete recorder generation: PID, stored
  command fingerprint, and positive start epoch. Incomplete or changed
  generations miss the cache. A requested Stop does not turn a non-zero owned
  process exit into success; diagnostic status is consumed only when its
  generation, spawn floor, and active directory match.
- The recorder captures one immutable `RecorderSessionConfig` per Start. Both
  STT arms, banner, telemetry, recovery/kickstart policy, diarization, and
  shutdown diagnostics retain that snapshot until exit; configuration edits
  are next-session changes.
- Data dir resolves from `~/.config/onoats/config.toml` `[storage].data_dir`,
  else `~/.local/share/onoats` (a GUI app sees no shell env, so
  `ONOATS_DATA_DIR`/XDG exports don't apply here). The model snapshots this path
  at Start and uses it for launch, status/PID/telemetry reads, Stop/Flush, and
  exit handling until that run ends. A mid-run config change is shown as the
  next recording directory rather than silently moving the active run.
- **First Start after a fresh install / permission reset:** the system-audio
  TCC prompt fires at tap creation. Since release-plan Phase 7 the capturer
  creates the tap **before** its sockets exist (announced by `ONOATS-EVENT
  waiting-for-permission`), so the supervisor extends its socket wait
  (+120 s) while the dialog is unanswered and the menu bar shows
  "waiting for the system-audio permission prompt". The microphone prompt, which
  comes first, is announced and waited for in the same way. Answer each prompt at
  human speed and the session proceeds — no restart needed.
- **All-zero watchdog:** if a branch's capture callbacks deliver only zero
  samples for 30 s, the capturer emits a machine-parseable
  `ONOATS-EVENT zero-run-warning` stderr line naming the likely cause
  (system → the Screen & System Audio Recording grant is denied — a denied
  tap still fires callbacks, all-zero; mic → hardware mute / wrong device).
  The supervisor's stderr reader reflects it into the status file's `warning`
  field, so it shows in the menu bar (badge icon + hint line) and
  `onoats status`; real audio re-arms the detector and clears it
  (`zero-run-clear`). Warning only, never a failure: an app rendering digital
  silence (paused player) triggers it benignly. Event format:
  `docs/audio-socket-contract.md` "Capturer event lines".
- **Pacer heartbeat failure:** a system-pacer wake gap greater than 2 s of
  process uptime invalidates the current tap generation independently of audio
  content. The capturer exits rc 14 (`capture-heartbeat-stalled`) within a
  separate 2 s fault deadline; ordered Core Audio teardown is best effort
  inside that bound. Exactly 2 s and host sleep do not trip this uptime clock.
  The menu-bar app automatically starts one fresh generation after it verifies
  the matching final status; direct CLI sessions require another Start. The app
  preserves the directory and category, shows recovery progress, and permits
  cancellation. A second stall within the replacement's first 60 s stays
  failed to prevent a restart loop. The capturer never rebuilds in-process.
- **Settings** writes go through a surgical single-key TOML editor — every
  other line of `config.toml`, comments included, stays byte-identical. The
  speech-to-text choices (service, WebSocket model, language, speaker labels)
  write only `[stt]` keys. The Deepgram key and the diarizer download run
  `onoats deepgram-key` and `onoats diarizer` as `SessionProcess` children, not
  through the TOML editor.
- **Diagnostics and logs:** every app-owned Start reserves one
  `~/Library/Logs/Onoats/onoats-bot-<spawnEpoch>.log` with exclusive creation;
  the recorder and app-owned Flush helpers receive duplicates of that retained
  append descriptor and the newest ten are kept. App-owned Stop terminates the
  retained supervisor and does not spawn a Stop writer. The descriptor, not the
  replaceable pathname, remains the output and diagnostic-read authority until
  the recorder and every duplicate writer have exited.
  Open Log resolves the current app process's latest run first; Show Logs Folder
  always reveals the containing directory. External-session Stop and Flush
  output is not written to an app-owned run log, and no log tail is displayed
  in the panel.
- **Brand resources:** `../assets/brand/` owns the canonical grain-wave SVG mark,
  wordmark, palette, spacing, and export map. `onoats-menubar/Resources/` contains
  only the required native exports: header art, `.icns`, and state-specific
  monochrome template icons. `make app` starts from a clean bundle and copies
  each named resource explicitly; `make verify-resources` equality-checks that
  allowlist before `make sign`. After the gauntlet, run
  `make -C native app-tree-hash`
  and smoke the already-signed staged bundle before installation.
  `native/release_install.sh` runs every step below in one command after
  `make -C native rebuild`: it creates the release identity, points
  `[storage].data_dir` at a fresh throwaway directory for the smoke, always
  restores your `data_dir` (also on failure or Ctrl-C, keeping any other edit
  you make meanwhile) and installs with the receipt. If the smoke does not
  finish, the throwaway directory is kept, because a recorder may still be
  using it. You still quit Onoats first and speak when the smoke prompts. Your
  `config.toml` needs exactly one `[storage].data_dir` line, and the script
  takes no arguments. If `install-staged` refuses over stale registered copies
  of the app, the script unregisters them (LaunchServices only, no files, and
  only bundles that are Onoats or no longer exist) and retries once. It
  installs with `ONOATS_INSTALL_ROLLBACK_APPROVED=0`, so it
  publishes no rollback record (and removes a previous one): use the
  rollback-capable command further down when you need `make -C native rollback`.
  The manual steps follow:

  The smoke watches `--data-dir` but does not tell the app where to record: it
  launches the app with a plain `open`, and the app writes to its configured
  `[storage].data_dir` (`~/.config/onoats/config.toml`). The two must be the same
  directory, and it must be empty of other files: before launch the smoke reads
  every `*.jsonl` under it and fails closed on anything that is not an onoats
  transcript (a real data directory with indexes or backups never passes). Use a
  short throwaway directory (at most 75 bytes, so the control socket fits) and
  point the app at it for the run:

  ```sh
  SMOKE_DATA_DIR="$HOME/onoats-smoke"; mkdir -p "$SMOKE_DATA_DIR"
  cp ~/.config/onoats/config.toml ~/.config/onoats/config.toml.bak-smoke
  # set data_dir = "<that path>" in ~/.config/onoats/config.toml (or Settings →
  # Data directory), and quit Onoats: the smoke refuses to start while it runs
  ```

  Restore the config afterwards
  (`cp ~/.config/onoats/config.toml.bak-smoke ~/.config/onoats/config.toml`).

  First create the mandatory release identity from the signed staged bundle and
  the clean CLI checkout revision:

  ```sh
  python3 native/install_staged.py release-identity native/Onoats.app \
    --cli-git-identity "$(git rev-parse HEAD)" \
    --output /tmp/onoats-release-identity.json
  ```

  `--output` is written privately (mode `0600`) and atomically, and the write
  refuses a symlinked or non-regular target instead of following it.

  Pass that same immutable record to smoke. It contains the canonical bundle
  identifier, designated requirement, cdhash, tree hash, main-executable hash,
  canonical CLI path, CLI entrypoint hash, interpreter path/hash, and clean CLI
  git identity. The smoke re-derives it before and after recording and
  verifies the running app PID's designated requirement and cdhash through
  Security.framework; static path/signature checks alone are insufficient.

  ```sh
  python3 native/installed_recording_smoke.py \
    --app native/Onoats.app --data-dir "$SMOKE_DATA_DIR" \
    --release-identity /tmp/onoats-release-identity.json \
    --smoke-receipt /tmp/onoats-smoke-receipt.json
  ```

  The smoke is interactive: speak when prompted. It passes only after fresh Me
  telemetry and a durable Me utterance from the attested recorder run. Its
  TERM/KILL cleanup rechecks the captured macOS process birth immediately before
  delivery, but the userspace check and signal are not generation-atomic; that
  residual race is accepted. Cleanup signals only identities the run captured
  itself: if `open` fails or times out before the app's pid is captured, a process
  found afterwards is never signalled, because a login item or the user could have
  launched it. It is asked to quit (AppleScript, addressed by the exact installed
  app path) only when no recorder is provably live, under a lock held until the app
  is gone so a Start racing the quit is refused: a pid record, a held
  single-instance lock, or an unreadable lock leaf all keep it running, and it is
  reported with its pid so you can quit it by hand. The CLI shim target is read through a
  bounded, non-blocking regular-file read, so a target replaced by a FIFO fails
  closed instead of hanging the installer or smoke. For an explicit clean install from the repository
  root, run:

  ```sh
  ONOATS_INSTALL_EXPECTED_IDENTITY=<app-tree-hash-output> \
    ONOATS_INSTALL_RELEASE_IDENTITY=/tmp/onoats-release-identity.json \
    ONOATS_INSTALL_SMOKE_RECEIPT=/tmp/onoats-smoke-receipt.json \
    ONOATS_INSTALL_ROLLBACK_APPROVED=0 \
    make -C native install-staged
  ```

  This installs an immutable verified snapshot without rebuilding or
  re-signing it. Every `make app sign` produces different bytes (a new
  signature), so build and sign once, then create the identity, smoke and install
  that same bundle; a later `make install` rebuilds and replaces it, voiding the
  receipt. The smoke's `open` leaves `native/Onoats.app` registered with
  LaunchServices; `install-staged` unregisters the verified staged bundle itself,
  but if it reports a duplicate registration, run
  `lsregister -u "$PWD/native/Onoats.app"` and retry. The canonical identity
  includes paths, entry types, executable modes, and file bytes. Private install
  and rollback copies reject unsupported entry types and group/other-writable
  modes, strip ACLs, retain code-signing metadata, and require every allowlisted
  resource to be a regular non-symlink file. Do not fix
  or otherwise mutate the bundle after signing; any fix requires rebuilding,
  re-running the gauntlet, and signing again.

Rollback-capable publication is a separate, fail-closed command. Before using
it, verify and record the prior app's designated-requirement hash and cdhash,
plus the prior CLI SHA, branch/detached state, exact `install-cli` command and
`EXTRAS`, shim path, and checkout-owned import path. Then, from the repository
root, run:

```sh
ONOATS_INSTALL_EXPECTED_IDENTITY=<smoked-app-tree-hash> \
  ONOATS_INSTALL_RELEASE_IDENTITY=/tmp/onoats-release-identity.json \
  ONOATS_INSTALL_SMOKE_RECEIPT=/tmp/onoats-smoke-receipt.json \
  ONOATS_INSTALL_ROLLBACK_APPROVED=1 \
  ONOATS_INSTALL_BASELINE_DR_HASH=<verified-sha256> \
  ONOATS_INSTALL_BASELINE_CDHASH=<verified-cdhash> \
  make -C native install-staged
```

Only that approved mode publishes a rollback record. Restore it with
`make -C native rollback`; rollback copies and extracts one immutable
descriptor-backed archive snapshot and verifies it before atomically publishing
the canonical `~/Applications/Onoats.app`. Restore verification uses the
archive's recorded tree hash, designated-requirement hash, cdhash, and archive
hash rather than the current checkout's resource allowlist, so an approved older
bundle remains restorable after the allowlist changes. Rollback eligibility is
run-specific: use it only when that release's pre-change record contains every
required app and CLI baseline field and passes preflight. When the release plan
records an incomplete baseline, use `ONOATS_INSTALL_ROLLBACK_APPROVED=0` and do
not invoke rollback for that run.

Publication is one transaction (`_replace_verified`, with its contract table in
the docstring). `install` and `rollback` each hold an exclusive lock on the install
directory for the whole transaction, so a second one started meanwhile fails with
"already running" instead of interleaving. The new bundle is swapped in atomically and verified; any
failure, including an interrupt, swaps the previous app back. Every installer
child process (`make`, `codesign`, `ditto`, `git`, `lsregister`) runs in its own
process group under a 300 s deadline; a timeout or interrupt kills that whole
group, so ordinary helpers do not outlive the failure (a descendant that
deliberately leaves the group with its own `setsid` is not reached), and a
timeout is an install error that takes the same swap-back path. Rollback additionally requires the archived
bundle's own `CFBundleIdentifier` to be the canonical one before it publishes.

If the swap-back itself fails or is interrupted, the previous app is the only
copy and the installer keeps it: the error names the retained
`.onoats-install-*` (or `.onoats-rollback-*`) directory inside the install
directory. Inspect both that directory's `candidate` and the installed
`Onoats.app`, then move the previous app back by hand. A failed *fresh* install
has no previous app; if its unverified bundle cannot be withdrawn the error says
so and the bundle at the install path must be removed manually. A failure after
the rollback record is published keeps the baseline archive the record names.

All staged-installer operator input is environment-only data read directly by
`install_staged.py`: `ONOATS_INSTALL_APP`, `ONOATS_INSTALL_DIR`,
`ONOATS_INSTALL_BACKUP_DIR`, `ONOATS_INSTALL_ROLLBACK_RECORD`,
`ONOATS_INSTALL_EXPECTED_IDENTITY`, `ONOATS_INSTALL_ROLLBACK_APPROVED`,
`ONOATS_INSTALL_BASELINE_DR_HASH`, `ONOATS_INSTALL_BASELINE_CDHASH`, and
`ONOATS_INSTALL_BUNDLE_ID`, plus mandatory
`ONOATS_INSTALL_RELEASE_IDENTITY` and mandatory
`ONOATS_INSTALL_SMOKE_RECEIPT`. The smoke invalidates any prior receipt before
launch and atomically publishes a receipt only after recording, identity
re-verification, and cleanup succeed. The installer binds that receipt to the
canonical release-identity digest before any LaunchServices query or mutation.
`ONOATS_INSTALL_BUNDLE_ID`, when supplied, may only redundantly name the
canonical identifier; it is rejected before any LaunchServices query or
installation mutation otherwise.
Python owns defaults and derives the app name. The former Make-variable names
are rejected for `app-tree-hash`, `install-staged`, and `rollback`; staged
inputs must use the `NAME=value make ...` environment-prefix form shown above.
Their values are never expanded by Make.
The build-local `APP` staging path is also fixed to `native/Onoats.app` and
cannot be overridden from the Make command line or environment; `app` removes
only that quoted repository-local path before assembly.

Release CI runs the full suite on Python 3.12 and a separate recorder-contract
lane on Python 3.13. PyPI publication depends on both jobs.

### The embedded uv and requirements files

The app carries what its in-app installer needs: `Contents/Helpers/uv` and four files in `Contents/Resources/`.

- `uv-pin.txt` is one line, the `uv` version and the SHA-256 of its arm64 tarball. `make fetch-uv` (run by `make app`) downloads the tarball into `build/uv-<version>/`, checks it and unpacks it; a mismatch stops the build. So the first build for each pinned version needs the network, also through `release_install.sh`. Later builds check and reuse the cached tarball. Offline, pass `UV_TARBALL_URL=file:///path/to/uv-aarch64-apple-darwin.tar.gz`.
- `requirements-runtime.txt` (the default set) and `requirements-whisper.txt` (the Whisper add-on) are exported from `uv.lock`. Never edit them. After a change of `uv.lock`, run `make fetch-uv` and then, from the repository root:

  ```sh
  uv=native/build/uv-$(cut -d ' ' -f 1 native/uv-pin.txt)/uv
  flags=(--no-dev --no-emit-project --hashes --format requirements-txt)
  $uv export --frozen --only-group runtime-base --only-group runtime-diarization "${flags[@]}" > native/requirements-runtime.txt
  $uv export --frozen --only-group runtime-whisper "${flags[@]}" > native/requirements-whisper.txt
  ```

- `runtime-sdist-allow.txt` names the packages that have no wheel for the oldest supported Mac, and `runtime-build-constraints.txt` pins the `setuptools` that builds them, with its hash.

Write `uv.lock` with the same pinned `uv`. To change the pin, edit `uv-pin.txt` and the `version:` of `setup-uv` in the four workflows together. `tests/test_runtime_requirements.py` and `tests/test_release_meta.py` check all of this.

### Building a local DMG

`native/build_release_dmg.sh` packages an already signed app into a drag-to-Applications image:

```sh
native/build_release_dmg.sh native/Onoats.app /tmp/Onoats-test.dmg
```

The builder checks the app signature and clears extended attributes from the
staging copy without following symlinks. It adds the Applications link and the
Finder layout, then mounts the APFS image read-only. It checks the exact
volume contents, link target, layout bytes, signature and CDHash before detaching
and creating the output. If detach cannot be confirmed, it reports the private
workspace and leaves it in place.

To refresh the layout, place `Onoats.app` and a symlink named `Applications`
pointing to `/Applications` in an empty folder. Open it in Finder, pick icon view
with no arrangement, place the app at (150, 140) and the link at (450, 140),
and size the window so both are visible. Close the window and wait for Finder
to save `.DS_Store`. Copy it to `native/dmg/DS_Store`, then build and open a
read-only image to check that Finder shows both icons in their intended places.

### Publishing the signed build

The [installation guide](../docs/installation.md#downloaded-app-installs-its-own-recorder) covers what a user sees when installing the app.

1. Verify the updater PR and the `feature/onoats-start` PR both passed their final checks and were merged. Refresh `origin/main` and the tags. In the first DMG release change, replace the two `pending` values in `native/first-dmg-release-merges.txt` with the corresponding merge commit SHAs from GitHub. Keep those first-release SHAs for future releases. The release gates confirm that each recorded merge brought in the expected feature commits and that both merges are ancestors of the intended release commit.
2. Bump the three release version fields and advance `CFBundleVersion` from the preceding stable tag. Refresh runtime pins as needed and add the changelog entry. Merge the release change and run `scripts/release_check.sh vX.Y.Z` from its clean checkout. Tag that commit and push the tag to `origin` to start PyPI publication. Verify that the exact version is available on PyPI. Prepare the GitHub release notes through the normal release workflow and create the draft with `gh release create vX.Y.Z --repo github.com/vr000m/onoats-bot --verify-tag --draft`.
3. Build on the Mac with the **Code Signing** certificate and the Sparkle `onoats` Keychain account. Detach at the exact tag. Rebuild the app, then run the uploader. The dry run checks the draft and produces verified outputs without uploading. Use those exact outputs for the upload with `--resume`.

   ```sh
   git fetch --tags origin
   git switch --detach vX.Y.Z
   make -C native rebuild
   native/release_upload.sh vX.Y.Z --dry-run
   native/release_upload.sh vX.Y.Z --resume /path/from/output-directory
   ```

   The build seals the production feed and Sparkle key only when its signer matches the designated requirement in `native/release-requirement.txt`. The uploader checks that requirement, the clean tag against canonical GitHub `main`, the bundled runtime pins, both app version fields and the embedded Sparkle build. It also checks the updater preferences that govern consent and profiling. It checks the mounted DMG against the signed build, compares its public key with the `onoats` account, and verifies the archive signature, checksum and versioned appcast. A standard upload requires a draft with no assets. Resume from the same clean tagged checkout with the original built app present. The uploader checks the retained originals, authenticates any hosted files under the three expected names and uploads only the missing originals. If any bytes differ or the draft has extra assets, leave the draft in place and investigate. Keep the output directory through publication.
4. Retrieve all three draft assets with authenticated `gh release download` and compare them byte for byte with the original DMG, checksum and appcast. Serve the verified draft DMG and a fixture appcast on an isolated host. Change the fixture enclosure URL to that host and keep the DMG's length, build, version and signature intact. Keep GitHub credentials on the release Mac.
5. Use separate signed older baseline apps with the production public key. For the first Sparkle release, build each with an older app version, lower build and matching older recorder. Configure the fixture baseline to use the isolated feed and the production baseline to use `https://onoats.dev/appcast.xml`. On a clean standard-user account, check the browser download and Gatekeeper first open, the two Applications folders, staged-update logout, and replacement of the fixture baseline. Verify both audio grants survive. Approve the recorder install separately, then verify a recording. The original production bundle keeps its production feed settings.
6. After the draft smoke passes, record the tested assets. Deploy the stable 302 while keeping the site's ZIP download guidance. With the candidate still draft, confirm the stable route serves the prior verified appcast or offers no update on the first cutover. Record the previous Latest tag and the Cloudflare Worker version that served the prior route. Verify the recovery procedure before moving the slot.

   ```sh
   native/release_publish.sh vX.Y.Z /path/to/retained-assets --record /path/to/draft-smoke.json
   native/release_publish.sh vX.Y.Z /path/to/retained-assets --publish /path/to/draft-smoke.json
   ```

   Running `--record` attests that the draft smoke passed. It records the tag, commit, draft ID, and asset IDs and hashes after checking the retained and downloaded bytes. The publisher re-verifies these identities and selects Latest explicitly. Keep the receipt outside the tagged checkout.
7. Verify the live redirect, appcast and enclosure against the retained originals. Update and record on the production baseline. After this passes, commit and deploy the DMG download instructions in `site/public/index.html` and `site/public/llms.txt`. Keep the originals and receipt with the release evidence.

For a failed live feed or production smoke, restore the previous verified release with
`gh release edit vPREVIOUS --repo github.com/vr000m/onoats-bot --latest=true` and
confirm the stable feed no longer offers the candidate. If the redirect failed, deploy
the previous working route using the recorded Worker version from the
[Cloudflare rollback procedure](https://developers.cloudflare.com/workers/versions-and-deployments/rollbacks/).
On the first cutover with no prior verified feed, roll back to the Worker version
before the route was enabled and verify that no update is offered. Keep the published release and assets
for diagnosis. For notes-only releases, use `--latest=false` and verify the stable feed
still reaches the previous verified appcast.

#### Sparkle signing key and recovery

On the release Mac, extract `bin/generate_keys` and `bin/sign_update` from the
SHA-256-checked Sparkle archive used by `make fetch-sparkle`. Use
`generate_keys --account onoats` to provision the login Keychain account if it does
not exist. `generate_keys --account onoats -p` prints its public key for the
committed `SUPublicEDKey` in `Info.plist`.

Before the first release, use `generate_keys --account onoats -x /path/to/private-file`
in a private temporary directory. Import the key into the maintainer's password
manager and remove the temporary export. Restore a backed-up key into the login
Keychain with `generate_keys --account onoats -f /path/to/private-file`; compare
the restored public key to the committed value before signing. Never put the private
key in logs, the repository or GitHub.

If the EdDSA key and its backup are lost, the same **Code Signing** certificate can
carry a newly generated Sparkle key. The signed replacement contains that public
key and its DMG is signed by the matching new key. Exercise the rotation from a
signed older baseline before release. We verified this path with the self-signed
certificate. If the certificate is lost while the EdDSA key is available, test
the update on both audio-grant paths and expect to grant permissions again. If
both credentials are lost, users must download and copy a fresh app manually.

## Phase 4: production capturer (`onoats-capturer/`)

Build + sign from `native/`:

```sh
cd native
make sign        # build → assemble Onoats.app → codesign (stable cert) → print DR
make print-bin   # the path to export as ONOATS_CAPTURER_BIN
```

Run the real session:

```sh
AUDIO_SOURCE=socket ONOATS_CAPTURER_BIN="$(make -s print-bin)" onoats bot
```

Design notes baked into the capturer (each learned the hard way — see the dev
plan `## Findings` for the evidence):

- **Startup order is load-bearing:** mic TCC grant → emit
  `waiting-for-permission` → start the mic engine → start the
  system-tap/aggregate/IOProc chain (the system-audio TCC-prompting call) →
  create both sockets → accept both → write both handshakes → attach both
  writers. Starting the mic before creating the process tap avoids a known
  `AudioDeviceStart` stall; pre-socket frames from either branch are dropped as
  pre-session audio.
- **Copy-only IOProc.** Doing AVAudioConverter work in the Core Audio realtime
  callback makes the HAL silently stop calling it after ~5 cycles. The IOProc
  memcpys into a bounded queue; a worker thread resamples and chunks.
- **The tap delivers data only while something renders audio.** Each branch
  runs a 20 ms silence pacer so a quiet system doesn't trip the recorder's
  read-idle watchdog and the me/them timeline stays continuous.
- **A stalled system pacer fails the generation.** A wake gap greater than 2 s
  stops emission and exits rc 14 behind an independent 2 s hard deadline. Test
  the deterministic state space and process boundary with
  `make -C native test-capturer-watchdog`.
- **`AudioHardwareCreateProcessTap` is intermittently flaky** (instant
  `noErr` + `kAudioObjectUnknown`) even signed — retried ×3, 500 ms apart, then with a doubling delay
  (capped at 4 s) until 45 s after the first attempt, because a lock-bound
  `coreaudiod` fails every attempt in the first second (`TapCreateRetry`).
- Full teardown on every exit path: `AudioDeviceStop` → IOProc → aggregate →
  tap; one socket closing (or `EPIPE`) tears down BOTH branches.

### Wire-contract checker

`wire_check.py` plays the recorder's role against a running capturer and
asserts the v1 contract (handshake incl. nonce echo, BE length prefix, 640-byte
whole-sample frames, monotonic `seq`/`captured_monotonic_ns`):

```sh
S=$(mktemp -d) && ./Onoats.app/Contents/MacOS/onoats-capturer \
  --mic-socket $S/mic.sock --system-socket $S/system.sock --nonce cafef00d &
python3 wire_check.py --mic-socket $S/mic.sock --system-socket $S/system.sock \
  --nonce cafef00d --seconds 10   # play audio + speak during this
```

The binary also has socket-less debug modes: `--selftest-tap` and
`--selftest-concurrent` (`--seconds N`).

### Residue check (manual-smoke step 8)

`residue_check.sh` automates the start → `kill -9` → ×3 loop against the
**production** binary with live socket clients (the tap + aggregate only exist
once a client connects), then asserts via the capturer's own maintenance
subcommands (`list-aggregates` / `list-taps`; `clean-taps` force-sweeps
leftover taps) that no `onoats-*` aggregate or process tap survived:

```sh
./residue_check.sh        # default 3 rounds; expect "residue check PASS"
```

(PASSED 2026-06-10 against the spike-based checker, re-PASSED 2026-06-11
against the production binary's own subcommands — see the dev plans'
manual-smoke checklists.)

### Live-run check (startup, rebind and stall paths)

The mic-startup tests (`tests/test_capturer_mic_liveness.py`) pin the source
shape; they cannot make `coreaudiod` slow. `live_run_check.sh` is the manual
evidence step, run from a local terminal:

```sh
./live_run_check.sh run                 # sign-cli, run `onoats bot` with this capturer, tee a log
./live_run_check.sh report <logfile>    # which paths did that log exercise?
```

`run` builds only the capturer (never `setup-cli`, which re-points the installed
`onoats` at this checkout). Speak, play audio, switch the default input a few
times, then Ctrl-C. `report` prints the quiet-start offsets, then a HIT / `--`
line for each path: bind, default-input rebind, slow bind steps, the 5 s stall
WARNING, the slow first CoreAudio call, the retry hold, stall retries, the
exhaustion ERROR, the 60 s cap, the no-listener retry, the slow-start status
note and a clean shutdown, then lists any ERROR, Traceback or unexpected-exit
lines under "problems" (the exhaustion ERROR also appears there when that path
is hit). The slow paths only fire when the Start takes more
than 5 s (connect AirPods, or play audio from several apps while starting); a
`--` there means the path was not exercised, not that it passed. Last run
2026-12-15: quiet start (0.35-0.79 s) and four input switches HIT; every slow
path not exercised.

## History: Phase-4 Pre-req spikes (archived)

A throwaway spike kit in `native/spike/` de-risked Phase 4 before any
production Swift was written: it proved TCC grant persistence across rebuilds
(byte-stable designated requirement from the stable self-signed cert) and the
Core Audio process-tap recipe, including kill-residue behavior. The tree was
deleted in Phase 6 of the 0.9→1.0 plan after its residue-enumeration commands
were ported into the production capturer (`Maintenance.swift`); the full kit —
sources, Makefile, and run-books — is preserved at the `spike-archive` git
tag, and the outcomes are recorded in the `## Findings` of
`docs/dev_plans/20260609-feature-milestone-b-macos-capture-menubar.md`.

Durable conclusions baked into this directory:

- A stable self-signed cert ⇒ byte-stable DR ⇒ mic + system-audio TCC grants
  survive rebuilds (Step 0; the whole reason `make cert` exists).
- **Microphone** and **Screen & System Audio Recording** are two distinct TCC
  services; only the mic prompt is interactive (confirmed by spike 3).
- Private aggregate devices are auto-reclaimed on process death, but process
  taps **survive SIGKILL** — the reason `residue_check.sh` exists.
- Unsigned binaries block ~4 s per `AudioHardwareCreateProcessTap` call in
  security verification; signed builds take ~200 ms.
