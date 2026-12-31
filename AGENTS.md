# AGENTS.md — onoats maintainer & agent guide

Conventions an agent (or human) needs before changing onoats. Scoped to the
non-obvious parts; the code and `docs/` cover the rest.

## Tooling

- Package manager is **`uv`**. Install: `uv sync --extra portaudio`
  (a plain `uv sync` has no PyAudio). Run: `uv run <cmd>`.
- Tests: `uv run --extra portaudio pytest`, with `ONOATS_REQUIRE_PORTAUDIO=1` set
  (PyAudio is the `portaudio` extra, not a base dependency; the variable turns
  the PortAudio cases' skip into a failure, as the four CI workflows do). Needs
  the system PortAudio headers (`portaudio19-dev`, or Homebrew `portaudio`).
  Lint/format before every push: `uv run ruff format`
  **and** `uv run ruff check` (a PostToolUse hook formats on edit, but verify).
  On Apple Silicon, run
  `uv run --locked --extra portaudio --extra macos --extra diarization pytest`
  to include the Whisper and diarization checks.
  Run the whole suite with `-n 8 --dist worksteal` (pytest-xdist): most tests wait for
  timers and child processes, so it takes a fraction of the time. Do not start it with
  `nohup` or a shell's `&`: both make the tests ignore signals, and the Ctrl+C tests fail.
  CI, the release and the drift job pass `-n 4`. So a test must not need another test to
  run before it, must not look for files or processes that another test can make (all of
  `/tmp`), and must wait for what it expects, not for a fixed short time. One test
  cannot be shared between processes: split a slow one with `parametrize`.
- **CI runs the suite as three shards** (`ci.yml` job `tests`; beside it the `lint` job
  and the Python 3.13 job). `scripts/ci_shard.py` lists the slowest files for shards 1 and
  2; shard 3 runs every file not listed, so a new test file runs by default.
  `tests/test_ci_shards.py` pins that each file runs in exactly one shard, and that
  `ci.yml` runs every shard and reports its failure. It also runs in the Python 3.13 job,
  because a dropped shard would take its own check along. The shards are balanced from the
  `Tests` step on CI (measured times are in the script's docstring; the job's setup adds
  anything from 30 s to 6 minutes, because the apt mirror varies): when one file grows
  slow, move it in that script. The step prints the 25 slowest test phases (setup, call or
  teardown; `--durations=25`). The `lint` job installs neither PortAudio nor the
  `portaudio` extra. `ci.yml` must not name the test files of the Python 3.13 job
  (`test_python313_contract_lane_has_one_reusable_workflow_owner`). `release.yml` still
  runs the whole suite in one job before it publishes.
- Prefer the **pipecat-context-hub MCP** tools for Pipecat framework questions
  over reading `.venv` source.
- **Dev-plan review markers are CI-gated.** `python3 scripts/check_review_markers.py`
  (a CI step, stdlib + git only) fails if a reviewed plan's contract section —
  everything above its `<!-- reviewed: YYYY-MM-DD @ <sha1> -->` marker — was edited
  without refreshing the hash. The marker hashes only the above-marker bytes
  (same convention as the skein `/review-plan` + `/conduct` tooling), so editing
  the `## Progress` / `## Findings` workspace below it is free. Enable the same
  check locally with `git config core.hooksPath .githooks`. To clear a failure:
  re-run `/review-plan`, or recompute the hash for a purely administrative
  above-marker edit (`head -n <marker_line-1> plan.md | git hash-object --stdin`).
- **The landing site lives in `site/`** and shares no runtime code with the
  package. Use Node 24, npm 11.19 and `just`; `just deps` installs the locked
  Wrangler graph in a deny-by-default environment, and `just deploy` loads
  Cloudflare credentials only after installation, then clears every exported
  variable but `HOME`/`PATH` and `export`s `TMPDIR` plus the token and account
  id before `exec`ing Wrangler, so the token never sits on an argv (`env -i`
  would show it in `ps`). The prompt text in `site/public/prompts/*.txt` is
  canonical. Two scripts own the site contracts and their module docstrings
  hold the rule values; do not restate them here. `build_prompts.py` owns the
  generated prompts page, the untrusted-data fences and the claim tables
  (`FACTS`, `CAPTION_FACTS`, `UNBACKED_WORDS`, `CAPTION_UNBACKED`,
  `AGENT_FACTS`, `AGENT_RETURNS`) that bind what the page says about the
  prompts to both the page text and the prompts; `build_workflow.txt`, the
  coding-agent task, is checked against the same tables but is not a
  `str.format` template. Its Input section describes onoats's own files, and
  its claims are the `AGENT_INPUT` table in `tests/test_site_contract.py`,
  each checked by recording and converting a session with onoats's code.
  `check_site.py` owns shared chrome and `aria-current`, copied assets,
  versioned image names and references, `#fragment` links, the social card
  named by `og:image`, `public/.assetsignore` and the `_headers` rules
  (security headers and CSP, cache scope). Each check covers the whole set
  (every page, tag, link, image and rule), not "some match exists".
  `just check` and CI run both. Files in `site/public/img/` are immutable and
  therefore versioned and quantized with `pngquant`; regenerate the social PNG
  with `swift scripts/render_social_card.swift` from `site/` (needs
  `pngquant`). `site/` is excluded from the sdist, and its tests skip when it
  is absent.

## Audio capture: PortAudio vs socket (`AUDIO_SOURCE`)

`onoats bot` has two capture backends, selected by `AUDIO_SOURCE` (env /
`config.toml [audio].source`), branched in exactly one place each:

- **`portaudio`** (default) — today's `LocalAudioTransport` path, unchanged. It
  needs PyAudio, which only the **`portaudio` extra** installs
  (`uv tool install 'onoats[portaudio]'`); a plain or `[macos]` install has none.
  `dual._build_portaudio_transports` and `__main__._record_single` call
  `audio_devices.require_portaudio()` first, which fails loudly with a message
  naming `onoats[portaudio]`, and `onoats devices` reports it the same way. It
  raises `PortAudioMissingError` (printed as one line at each entrypoint; the status
  file stores its fixed `STATUS_TEXT`, never the import error's text), and each
  entrypoint's `start()` calls it BEFORE `check_stt`, which can download a model.
  `onoats init` writes the file's `[audio]` text back exactly (`init._saved_audio`), never
  the environment's: an empty `capturer_nonce` is a nonce the capturer must send. Its last
  line suggests `onoats bot` only if that can open the next Start's audio source;
  `init._next_step` owns that and names what each source needs, so add a new source
  there. It skips its device step with one line when `portaudio_available()` is false
  and still writes the config, with device names unvalidated: a flag's name, else the
  file's, never one that only `MIC_INPUT_DEVICE` or `SYSTEM_INPUT_DEVICE` gives. Two
  equal saved names leave Them unset; equal names are an error only if `--mic` or
  `--system` gave one. A saved index is written back as a number, unchecked and never
  compared, not even with the same index as text; a saved value of any other type is
  dropped with a note, and a blank one without. With PyAudio, `onoats init` compares the
  two devices by the index that `validate_audio_device` returns, because `0`, `"0"` and
  the device's name are one device. A device that is chosen by its number is saved by
  name if the name leads back to it (`audio_devices.name_leads_to`), which it does not for
  the second of two inputs with one name. Otherwise the guided setup, which lists only
  inputs that can be recorded, writes the number, with a note, and the last-used file stays empty: the number can be another
  microphone's at the next Start. A guided setup that finds no input device
  follows the rules without PyAudio. A refusal names the two settings that gave them;
  `init._given_device` owns that and the note, for all three ways to run the step. A device
  that cannot be used now is left unset without a terminal, and written with a note in the
  guided setup, because it may only be unplugged. When `MIC_INPUT_DEVICE` or
  `SYSTEM_INPUT_DEVICE` is set, a device chosen in `init` gets a note that the recorder
  reads the variable first. `uv sync`, `uv tool install` and
  `make install-cli` remove the extras they do not name, a plain
  `uv tool install 'onoats[...]'` replaces a tool installed from a checkout with the
  PyPI release, and PyAudio is built from source except on Windows.
  `_install_advice.install_advice` owns all of this. A message uses
  its text whole and adds no install command of its own; the tests scan `src/` for one.
  A test that stubs the PortAudio transport must stub `require_portaudio` too:
  `tests/conftest.py` fails any test that leaves `pyaudio` imported.
  `import onoats.cli` and `import onoats.dual` must keep working with PyAudio
  absent, and importing `audio_devices` must resolve no folder of the user
  (`tests/test_portaudio_extra.py`).
- **`socket`** — reads framed PCM16 from two per-branch unix sockets via
  `onoats.transports.socket_audio.UnixSocketAudioTransport`.

Load-bearing invariants — do not break these without updating the tests that
pin them (`tests/test_dual_socket_source.py`, `tests/test_socket_audio_transport.py`,
`tests/test_socket_supervisor.py`, `tests/test_status_file.py`,
`tests/test_native_contract_parity.py` — the last pins Swift literals to their
Python contract constants):

- **Never-mix.** One socket → one branch → one STT session → one `SourceTagger`.
  Nothing fans a socket to both branches. `_build_socket_transports` refuses to
  start if the two socket paths resolve (`Path.expanduser().resolve()`) to the
  same file.
- **No PortAudio on the socket path.** `AUDIO_SOURCE=socket` must neither import
  nor invoke the PyAudio device-enumeration path (`select_dual_input_devices`).
  `import onoats.dual` must succeed with **no native binary present** (CI is
  native-free).
- **EOF / read-idle is fatal, no self-reconnect.** The transport surfaces a
  **fatal `ErrorFrame`** (`push_error(..., fatal=True)`, which goes *upstream* —
  that's what cancels the pipeline) on EOF, a framing error, a read-idle timeout,
  a BLOCK consumer-stall, or a staging-pump failure. The supervisor owns restart;
  the transport never reconnects itself.
- **Bounded staging + downstream gate.** The reader stages into a buffer bounded by
  **both** a frame count (`max_buffered_frames`) and total bytes
  (`max_buffered_bytes`); the drop policy (default `drop-oldest`, with a WARNING)
  keeps memory capped under a faster-than-consumer writer. Because pipecat's
  `_audio_in_queue` is unbounded, the pump also **gates on the base queue's depth**
  (`_await_downstream_room`, high-water = `max_buffered_frames`) so a *stalled
  consumer* can't grow it without limit — the frame cap bounds both queues (~2×
  worst case). Don't reintroduce an unconditional `push_audio_frame` drain in the
  pump; that's the bug Codex caught (re-verified via the integrated reader+pump
  regression tests in `tests/test_socket_audio_transport.py`).

`onoats --version` prints exactly `onoats X.Y.Z` and a newline (from
`importlib.metadata`, before any config or heavy import): the menu-bar app's
installer parses that one line (`^onoats [0-9]+\.[0-9]+\.[0-9]+$`). Any other line
that holds it is a usage error (exit 2), never a silent exit, except that `--help` still
prints help and exits 0.
`onoats model status [--json]` and `onoats model download` are for the Whisper
service only (`STT_SERVICE` over `[stt].service`, unset counts as Whisper; any other
service exits 2, empty stdout). `status --json` is one line with exactly the keys
`schema`, `service`, `repo_id` and `cached`; the app parses it. They call
`whisper_download.model_folder` and `ensure_whisper_model`, so the recorder's start
check, the status and the download share one file-set check and one download
environment (`whisper_download._download_env`, with `HF_HUB_DISABLE_XET=1` unless the
caller set it). They and `onoats diarizer` load a checkout's `src/.env` first, as `dual`
and `__main__` do at import (`config.load_dev_env`, its one owner; a command calls it
through `load_dev_env_for_command`, so a file that cannot be read is one line). Unlike
the recorder, which warns and uses the defaults, they exit 1 with one line on a
`config.toml` that cannot be read (`cli._model_config`, through
`effective.read_bounded_text`, as `status --json` reads it). Only a file that does not
exist means no config.
A section that is not a table (`stt = "deepgram"`) stops what reads it, in one line. The
recorder refuses the Start for `[stt]`, `[audio]` and `[storage]`, and for `[categories]`
only with `--category`. `[speakers]` stops only `onoats convert`; any other command stops
only for a section it reads. Two that do read them go on: `onoats init` replaces the
section, with a note, and `onoats status --json` lists in `errors` what it could not read
(its contract page has the entries).
Read the five through `OnoatsConfig.table()`, never through `raw.get`, because the
defaults would record with another service, source or folder. `[devices]` and `[tuning]`
read as unset instead. `config.TABLE_SECTIONS` is the one list of the five; `table()`
raises `KeyError` for any other name.
For `[stt]` and `[audio]` the refusal comes from `RecorderSessionConfig.capture`, with the
lock held, so the status file has the reason: `cli._cmd_bot` leaves a broken `[audio]` to
it. For `[storage]` that is so only when the caller passes the folder in
`ONOATS_DATA_DIR`, as the app does. Without it `cli.main` refuses first and writes no
record, because the broken setting is the one that names the folder. The commands in
`cli._NO_DATA_DIR_COMMANDS` use no data folder, so a broken `[storage]` does not stop
them. A broken `[categories]` with `--category` prints the invalid-category tag, which
the app reads.
A service or audio source that is not known is refused the same way, by
`config.require_known_stt_service` (in `RecorderSessionConfig.capture`, for every
entrypoint) and `require_known_audio_source` (in `dual`'s Start; `bot-single` reads no
source and always records with PortAudio). Both come before the STT check, which can
download, and before the capturer. They raise `ConfigError`, the base of
`ConfigTableError`: its text never holds the value, which can be a pasted key, so the
entrypoints print it and the status file stores it. The status file's `audio_source` is
empty for an unknown source. What only reports the service (`onoats status --json`,
`onoats init`) shows `config.shown_stt_service`: the name, or `unknown`. A warning in `config` or `runtime` that a setting is
ignored, and a note of `onoats init` that a setting is not carried over, name the
setting and never show text typed there. The same holds for a device name in
`audio_devices` that matches nothing: the warning names what really gave it (a flag of
`onoats init`, the environment or `[devices]`), and says only that it is not used. The
last used device's name is shown, because onoats saved it from PortAudio's list. A
PortAudio device's name in a message, a list or a prompt goes through `_shown_name`, on
one line; what is matched, returned and saved is the name as it is.
`config.device_or_none` is the one test for whether a value names a device: any text that
is not blank, or any index. Never use the value's truth, because index 0 is a device. A
boolean in `[devices]`, which is an `int` in Python, is none. `mic_device` and
`system_device` pass on what is written, of any type, so that `validate_audio_device` can
warn; any other reader calls `device_or_none` itself. `validate_audio_device`
warns about that and about an index that no device has, a negative one too, but not about
an unset or blank value. A device
problem that the user can fix is a `ConfigError`, in `bot` and `bot-single`. `int()` quotes what it was given, so a port
(`runtime._resolve_stt_ws_target`) or `INPUT_DEVICE` that is no number is a
`ConfigError` too.
Neither imports pipecat, `onoats.runtime`, `mlx` or `mlx_whisper` (MLX is
detected with `find_spec`). On Apple Silicon without `mlx_whisper` both exit 1 with one
line and touch no model, because the recorder refuses that Start
(`whisper_model.mlx_required`, shared with `runtime._whisper_packages_missing`). They
never print a configured value that is not a known
name: off MLX, `repo_id` comes from `CPU_REPO_IDS` and any other model name exits 2
with a fixed line; a service name outside `KNOWN_STT_SERVICES` is not echoed; a failure
writes one stderr line and no progress line. Nothing that `huggingface_hub` prints or
raises is shown, only the type of its error, and `onoats diarizer` follows the same rule
(`stt/hf_hub.py`). A folder in the working directory with the
model's name (on MLX the repo id) is what the recorder loads, so that exits 2 too.
Ctrl+C is one line and exit 130, also while the settings are read; the same holds for
`onoats diarizer`. The recorder's log, banner, status file and errors show a model name
only if it is published (`runtime._shown_model`, `whisper_model.published_or` and
`described`), because a key can be pasted there. The model name table lives in the leaf
`stt/whisper_model.py` (see "Leaf modules"); the dependency groups `runtime-base`,
`runtime-diarization` and `runtime-whisper` in `pyproject.toml` are the package
sets of the app's managed runtime and are not part of the wheel.

Release metadata (canonical BSD-2-Clause LICENSE body, pyproject SPDX
`license` field, `hatchling>=1.27` pin for PEP 639) is pinned by
`tests/test_release_meta.py` — don't weaken those without touching the
licensing decision in the release plan. The version lives on **three
surfaces** that must agree — `pyproject.toml`, the `uv.lock` onoats entry
(regenerate via `uv lock`), and the menu-bar Info.plist
`CFBundleShortVersionString` — pinned by the same test file and gated at
tag time by `scripts/release_check.sh vX.Y.Z <commit>` (run before pushing
any release tag). That pre-tag gate also runs the macOS-only capturer heartbeat
suite, including real STOP/CONT against the production `FrameChunker`; it fails
on non-macOS rather than silently skipping the native contract.
It also builds the wheel, installs it over the app's default set as the app does, and
imports every onoats module (`scripts/check_runtime_imports.py`; only
`onoats.stt.whisper_service` may fail, on `faster_whisper`). This is the one check that
sees an import of a pipecat extra the managed runtime drops. It needs the network.
Increment the numeric `CFBundleVersion` in the same release commit for each
distributed macOS build. Settings shows this build number alongside the release
version.

Releasing to PyPI (v1.1.0+): pushing a `v*` tag triggers
`.github/workflows/release.yml` — full suite + two guards (tag must equal
the pyproject version; wheel metadata must carry no direct-URL deps), then
publish via PyPI **trusted publishing** (OIDC, no stored token) gated behind
the GitHub `pypi` environment. One-time prerequisites: a PyPI trusted
publisher (project `onoats`, repo `vr000m/onoats-bot`, workflow
`release.yml`, environment `pypi`) and the GitHub `pypi` environment itself.
PyPI rejects direct-URL `Requires-Dist` entries — dependencies must come
from PyPI (this is why `pipecat-local-stt-server` is a `>=0.7.0,<0.8`
registry dep, not a git pin).

The workflow does not create the GitHub release. After it goes green, run
`/release X.Y.Z` (skein) from `main`: it derives the title and notes from the
`CHANGELOG.md` section and owns the release-note shape. Stop before its create
confirmation: the skill's create path publishes at once, and that would put a
release without the app in public before the smoke. Create the draft with
`gh release create vX.Y.Z --repo github.com/vr000m/onoats-bot --verify-tag --draft`
and the title and notes the skill prepared. v1.7.2 shipped to PyPI without a
release for that reason.

The signed app is a manual step on the Mac that holds the "Code Signing"
certificate (`native/README.md`, "Publishing the signed build"): in a clean clone
detached at the tag, run `make -C native rebuild`, then
`native/release_upload.sh vX.Y.Z --dry-run`, then the same without `--dry-run`. It
attaches `Onoats-X.Y.Z.zip` and `Onoats-X.Y.Z.zip.sha256` to the draft, and gate 6
refuses an app whose designated requirement differs from
`native/release-requirement.txt`. Publish only after the clean-machine smoke of the
draft's assets passes (or the maintainer waives it and the Findings say so), then
verify the public downloads against the retained originals. A release that is
published first, for example through the skill's create path, is refused by gate 7,
so the app ships with the next version; never convert a published release back to a
draft. Nothing triggers this sequence and `scripts/release_check.sh` does not warn
when it is missing, so a release without the app is the silent default. The
script is locked to the tag it uploads, and its Darwin-only test cases have no CI
runner: the first Mac runs them by hand before the PR merges. The install steps for
users are in `docs/installation.md`.

## Changelog entries

Release notes are cut from the `CHANGELOG.md` section (`/release X.Y.Z`), and
GitHub renders a newline inside a release body as a line break. So new entries:

- **Lead with the user.** Each `###` bullet is one bold headline plus one or two
  plain sentences on what a menu-bar-app user sees (what was wrong, what is
  different now). That lead is what a release digest keeps; keep it short.
- **Put maintainer detail in indented sub-bullets** under the lead (internals,
  thresholds, review-round reasoning, test names). They are the first thing a
  digest drops, so a release body stays near 3,000 characters or less.
- **Do not hard-wrap.** One bullet or sub-bullet per line, however long.
  Sections up to 1.7.2 are wrapped at 80 columns; leave them be.

## Supervisor ↔ capturer lifecycle (`cli._run_socket_supervisor`)

- The **supervisor owns the capturer process.** It mints a private `0700` socket
  dir + a fresh generation **nonce**, exports `ONOATS_MIC_SOCKET` /
  `ONOATS_SYSTEM_SOCKET` / `ONOATS_CAPTURER_NONCE`, spawns `ONOATS_CAPTURER_BIN`
  (paths + nonce via **both** argv and env), waits (bounded) for both sockets,
  then runs the recorder. The capturer's tap preflight (release-plan Phase 7)
  makes the TCC-prompting tap call **before** binding sockets, announced by
  `ONOATS-EVENT waiting-for-permission`; if the base socket wait expires with
  that event seen, the supervisor extends the wait (+120 s) and surfaces
  the pending prompt in the status file. The microphone request before it can block on a
  prompt too, so it sends the same event (`branch=mic`), only when macOS is about to ask.
  Each announced prompt gets its own extension.
- **Startup signals are owned before spawn.** Until the recorder installs its
  normal drain handlers, `start_record.run_start` owns SIGINT/SIGTERM and cancels
  startup through the supervisor's authoritative `finally`. Cancellation during spawn
  first retains the child handle, so the capturer group is still reaped. A signal that lands while that
  `finally` is already tearing down is deferred
  (`CancellationLedger.run_to_completion` in `onoats._closing`): every teardown
  step still runs — including when the signal lands in the same event-loop turn
  a step finishes, whose result is kept — and a start failure, non-zero rc, or
  surviving capturer group is never masked as a clean stop. A step's OWN
  exception or self-cancellation is handled by one owner (`cli._run_teardown_step`,
  whose docstring holds the step × outcome contract table): an exception is
  logged with redacted text, a self-cancellation is logged as `cancelled`, and
  neither skips a later step; within that `finally` the socket-dir removal and
  env restore always run, a failed capturer stop counts as a surviving group
  (`capturer-teardown-failed` in the status file, unless a failure is on record
  already), and a failed stderr-reader retirement is logged only. One path never reaches
  that `finally`: if a startup cancellation finds the recorder still running
  past its drain grace, `_run_recorder_with_capturer` stamps
  `recorder-drain-timeout`, stops the capturer group, then hard-exits (rc=1).
  The process environment dies with it, and the leftover socket dir is a
  private `0700` temp dir whose sockets are nonce-gated to that dead
  generation (every Start mints a new dir and nonce), so it is harmless. The app waits for owned child
  exit on Quit; its bounded timeout keeps the app alive with an error rather
  than killing the supervisor before capturer cleanup.
- **Nonce gating end-to-end:** supervisor mints → `cfg.capturer_nonce` →
  transport `expected_nonce`. A capturer presenting a missing/stale nonce on the
  supervisor's paths is rejected at handshake. Ungated (None) when socket mode is
  driven manually without the supervisor.
- **Fail-loud is the contract.** Every failure path (missing/unspawnable capturer,
  sockets that never appear, capturer death mid-session, STT preflight) yields a
  non-zero exit + a WARNING/ERROR log, and a partial session still rotates into
  `pending/` — never a hang. The same holds for transcript writes: a flush whose
  buffered entries did not all reach disk (`TranscriptBuffer.unpersisted_on_last_flush`
  > 0, or no session file ever created) makes `flush_and_rotate` return `False` and
  log the lost count at ERROR. A partial file is still queued; it is never reported
  as a clean flush (`tests/test_flush_write_failure.py`).
- **A native heartbeat stall invalidates the whole generation.** The system
  branch's 20 ms pacer samples `mach_absolute_time`; a wake gap strictly greater
  than 2 s stops that pacer and admits `capture-heartbeat-stalled` (rc 14).
  Audio content, absent tap callbacks, exactly 2 s, and host sleep do not decide
  this. The first terminal event wins: graceful SIGINT/SIGTERM admitted first
  stays rc 0; the heartbeat fault admitted first arms an independent 2 s hard
  exit before best-effort ordered Core Audio cleanup. Terminal admission
  quiesces both branch chunkers and disables both writer sockets before either
  branch enters blocking Core Audio cleanup. This clears queued frames and
  prevents successful sends after `shutdown(2)` takes effect. Bytes a writer
  handed to the kernel before that point may still arrive.
  Never rebuild the tap or
  reconnect sockets in-process; only a later supervisor-owned Start creates a
  fresh generation. For an app-owned session, `RecorderModel` waits 0.5 s after
  supervisor rc 1, re-reads the exact failed generation's status, and starts a
  fresh generation only for `capture-heartbeat-stalled`. One restart is allowed
  per failure cluster; the exact replacement must remain authoritative for 60 s
  to rearm it. Missing or replaced PID publication cancels that stability
  window and requires a fresh full 60 s; a live external successor cancels the
  app replacement. A manual Start resets the cluster. Stop, Cancel Recovery,
  Quit, stale timers, missing replacement prerequisites (what `startRefusal` refuses, an answer
  that is still open or a version check that timed out aside), generic failures, and
  external sessions never auto-restart. If recorder EOF wins the process-exit
  race, the supervisor waits within the native hard-exit bound for a mapped
  capturer rc, preserving `capture-heartbeat-stalled` instead of flattening it
  to `fatal_error_frame`.
  Direct CLI sessions remain stopped. Pinned by
  `native/test_capturer_watchdog.sh`, `native/test_recorder_model.sh`,
  `tests/test_capturer_mic_liveness.py`, and contract-parity tests.
- **Capturer-exit-before-recorder is always fail-loud, even on `rc=0`** — the
  recording is truncated regardless of exit code. The one exemption is a stop
  the recorder itself asked for: once `runtime.graceful_shutdown_requested()`
  (set by the first SIGINT/SIGTERM), an `rc=0` capturer exit is the sockets
  closing during the drain, not a crash, and the supervisor waits for the recorder
  and returns its rc (bounded by the drain grace; an overrun force-cancels,
  stamps `recorder-drain-timeout`, rc=1). A non-zero exit, or any exit before a
  signal, stays fail-loud (`tests/test_socket_supervisor.py`, `…graceful_stop…`).
  Only signals set the flag today; any NEW trigger of `shutdown_event` must also
  call `runtime._mark_graceful_shutdown_requested()`, or a clean stop would read
  as a crash again (loud, not silent). The supervisor resets the flag when a
  session begins. Default-input-device changes (e.g. AirPods removal) are the **capturer's** job
  to absorb by re-binding and continuing to stream; see
  `docs/audio-socket-contract.md`.
- **The capturer adds no avoidable load to a slow `coreaudiod` at Start.** Start
  time is dominated by `coreaudiod` (observed in live runs on the maintainer's
  machine, 2026-12-14/15 capturer logs, not guaranteed: requests waiting on one
  global client lock; about 7 s when quiet, 12-40 s when loaded), so
  `MicCapture` must not multiply requests or hide stalls. The first CoreAudio
  call (the device-change listener install, which pays for HAL client
  initialisation) runs on the first-bind thread and
  `start()` waits for it, logging every 5 s and failing the Start loudly at
  60 s, BEFORE the 5 s bind bound starts. The system tap is created only after
  `start()` returns; `start()` waits up to 60 s for the first CoreAudio call,
  then up to 5 s for the first bind to commit or time out, so a slow HAL init
  cannot put the tap ahead of the mic's `AudioDeviceStart` (2026-09-26 bisect). A bind still
  short of `AudioDeviceStart` at the 5 s bound lets `start()` continue on paced
  silence, as before.
  A retry bind is held while the youngest bind is under `stuckBindSec` (12 s):
  a slow bind is left to finish, a stuck one (40-60 s) is still retried. Since
  that exceeds the 10 s retry interval, retries land at about 15, 35 and 55 s
  after the first bind starts (once the first CoreAudio call returned, not from
  Start), and the "still not bound" ERROR at about 75 s after it. That schedule
  holds while each retry is still running at the next tick; if retries fail fast
  and the first bind stays stuck, they land at about 15, 25 and 35 s and the
  ERROR at about 45 s. The ERROR is not final: a bind still stuck in flight may
  commit later. A retry counts as in flight from the tick that queues it, and
  the first bind from before `start()`'s 5 s bind bound begins, so no tick can
  miss a bind that has not started running yet. A bind
  launched while another has already committed returns before any HAL call.
  A first bind discarded as stale
  with no listener installed starts that retry loop at once (nothing else would
  rebind). The post-start "default input unchanged" check is a notification
  counter (`defaultChangeCount`, read BEFORE the device lookup and compared
  under the commit lock): a changed count discards the bind in favour of the
  rebind its notification queued, and only a bind with no installed listener
  pays for the synchronous lookup. The listener
  block runs on `rebindQueue`, so a long rebind delays the count: a bind that
  commits meanwhile may bind the old device, and the queued notification then
  rebinds it (one extra bind cycle, no lasting wrong state). Device name and UID
  are read once per bind, on `announceQueue` after the commit (dropped if a
  newer bind or an unbind bumped `bindGeneration` meanwhile), so a slow
  `coreaudiod` holds neither `bind()` nor the tap start. Do not restore
  unconditional retries at 5 s, read the counter after the lookup, compare it
  outside the commit lock, or let the
  tap start while the first call is pending. `MicCapture` has no executable
  harness: the source-shape pins in `tests/test_capturer_mic_liveness.py` guard
  these orderings, and the evidence for timing is the timestamped capturer log
  (`startup:` lines per stage; `native/live_run_check.sh report <log>` shows
  which startup, rebind and stall paths a log exercised). The supervisor's
  permission-wait extension (+120 s after the 10 s base socket wait,
  `cli._PERMISSION_WAIT_EXTRA_SEC`) also covers the mic-start hold of up to 65 s
  (`halInitCapSec` + `startTimeoutSec`) before the sockets exist, and a parity
  test pins that the hold fits inside the wait. Capturer stderr lines are
  scrubbed of control characters and written with `write(2)` after SIGPIPE is
  ignored; do not reintroduce `FileHandle` stderr writes.
- **Failure stamps are floor-guarded.** `StartRecord.floor` is minted right after the
  lock, before this Start's first status write, so both waiting records (a model
  download at Start, the permission prompt) count as its own, and it is the
  `not_before` of `status.stamp_supervisor_failure`. A record older than the floor
  belongs to a previous generation and is never rewritten: a Start that fails gets a
  fresh record of its own instead. The recorder's `session_floor` (device apply) is
  later and deliberately separate. Pinned by `tests/test_socket_supervisor.py`
  (`capturer_death_before_write_running`) and `tests/test_status_file.py`.
- **One Start, one owner of its signals and its status.** The supervisor, `dual` and
  `bot-single` all run their Start through `start_record.run_start`. From just before
  the instance lock until the recorder installs its own handlers, SIGINT/SIGTERM
  cancel the Start and it exits 0. Every status write in that time goes through
  `StartRecord`, and the table in the module docstring says what is left: a failure
  always leaves a stopped record of this Start with its reason, whether or not it
  waited first; a lock that was not obtained leaves nothing; a clean stop without a
  wait leaves the last session's record alone. The text of an unknown exception is
  never stored, only its type. The supervisor's own verdict on a finished recorder
  (`add_verdict`) is the one thing that goes on top of a recorder's record. The note of
  a wait can name a folder of the user's, so `status.write_prestart_waiting` takes the
  warning grammar's delimiters out of it; with them it would read as a branch warning
  and stay for the whole recording. If the
  recorder's running record could not be written, none is made up later
  (`runtime.recorder_wrote_status_since`), and the record of a wait ends as
  `recording-failed`, not `start-failed`. `--category` is checked before the lock,
  so it leaves no record. Do not write a prestart record anywhere else. What can be
  refused without a download (diarization, a missing capturer path) comes before the
  STT check, which can download. Pinned by `tests/test_start_record.py`: every
  entrypoint x phase x waited or not x outcome.
- `onoats flush` and `onoats stop` share `cli._send_generation_bound_command`, so
  argument checks, generation verification and stale-pid cleanup cannot drift.
- Shared recorder arg handling lives in `dual._apply_recorder_args` — both
  `dual.main` and the supervisor route through it, so interactive/category
  handling can't drift.

## Recorder-owned control (`onoats flush` / `onoats stop`)

Normal CLI control uses `.active/onoats-control.sock`; it never sends a PID
signal. Every bounded v1 JSON request carries the complete expected
PID/start-epoch generation, and the server requires same-UID Darwin
`LOCAL_PEERCRED`, Linux `SO_PEERCRED`, or another proved kernel credential.
Windows AF_UNIX exposes no peer credential through Python, and `chmod` does not
establish a restrictive Windows DACL, so Windows control requests fail closed.
Direct SIGUSR1/SIGTERM remain
compatibility inputs for terminals and service managers. See
`docs/control-socket-contract.md`.

Load-bearing invariants (pinned by `tests/test_cli.py`):

- **One lifecycle owner.** `RecorderLifecycleController` is the sole session
  state machine for both recorder entrypoints. Control requests, SIGUSR1,
  SIGINT/SIGTERM, and pipeline-finally paths are adapters into its one async
  lock; they do not set the shutdown event or rotate buffers independently. A
  Flush admitted first completes its continuation rotation before Stop; once
  Stop or terminal rotation is admitted — or a termination signal has latched
  or set `shutdown_event`/`force_exit_event` before its Stop reached the lock —
  every later Flush is rejected (admission table in the controller docstring).
  The second termination signal retains the force-exit escape without reopening
  lifecycle admission.
- **Never target an unverified, replaced, or recycled generation.** The CLI
  verifies one complete PID record, then sends that record's PID/start epoch to
  the socket. A missing, legacy, replaced endpoint or dropped acknowledgement
  fails closed. Stale cleanup compares PID, cmdline, and start epoch, so a
  same-PID successor survives.
- **A captured UI action is generation-bound.** The menu bar passes the pid and
  start epoch it observed as `--expected-pid` / `--expected-start-epoch`; both
  commands reject the action if the pid file now names another
  generation. Direct CLI calls without those optional arguments still target
  the currently verified recorder in the selected data directory.
- Both return on **command acceptance**, not confirmed exit — a consumer must derive
  "stopped" from the process actually exiting, never from the CLI exit code.
- **Force exit bounds admitted work.** Ordinary client cancellation cannot revoke
  a Flush after lifecycle admission, but a second SIGINT/SIGTERM cancels its
  stuck continuation or terminal rotation and bounds accepted-handler/server
  settlement before exact endpoint cleanup. Deadline expiry never joins a
  cancellation-resistant task again; direct recorders and the socket supervisor
  enforce a final hard process boundary. Internal callback exceptions retain
  server-side diagnostics while clients receive only a generic error.
- **`onoats stop --help` resolves without booting a service** (local argparse +
  lazy resolver import), like `flush`.
- **One bounded event-loop cleanup owner.** Direct recorder entrypoints and the
  socket supervisor both delegate pending-task cancellation plus async-generator
  and default-executor finalization to `onoats._event_loop.run_bounded_event_loop`.
  Teardown is ordered stages (pending-task cancellation, then
  `shutdown_asyncgens`, then `shutdown_default_executor`, then a check that no task is left pending) and the **first failed
  stage ends it**: no later finalizer runs and no abandoned task gets another
  loop turn, then `on_cleanup_failure()` + `hard_exit(1)` (`os._exit` in both
  callers). A zero cancel timeout means no grace for pending work — a task
  cancelled under it never runs again. Each finalizer has its **own**
  `FINALIZER_TIMEOUT_SECONDS` budget, so neither cancellation grace nor a slow
  async-generator shutdown can starve the executor; a clean run is never turned
  into rc=1. Worst case to `hard_exit`: grace + 2 × finalizer budget. The
  contract table is the function docstring; `tests/test_event_loop.py` pins it.
- **A blocking call left running does not hold the process.** A call that a Stop may
  abandon (the import of Whisper, its model load, each cache lookup, the choice of a
  PortAudio device, `launchctl`, a desktop notification, and
  every host name lookup, through the loop's `getaddrinfo`) runs through
  `_event_loop.run_in_own_thread`, and every process that may record ends through
  `_event_loop.exit_code_of`: the `onoats` command for `bot` and `bot-single`, and the
  two `if __name__ == "__main__"` blocks. `onoats diarizer` does both too, for its
  download: huggingface_hub fetches in threads that Python waits for, so Ctrl+C would
  otherwise take effect only once the file is complete. `onoats model` does both too: its
  download looks for the model, and waits for the download's child process, in such threads.
  If such a call is still running
  the process waits `OWN_CALL_GRACE_SECONDS`, flushes the logs and ends the process with the code it
  already had; stop signals are ignored in that time. Do not use a plain daemon thread instead: a daemon in MLX aborted the
  interpreter's own shutdown (rc 134) in 1 of 45 stops. Nor a non-daemon one: Python
  waits for it, and the app gives up on Quit after 15 s. Two calls of onoats's own stay in
  the default executor on purpose: a transcript line's write, because leaving one behind is a lost
  line and must fail the exit, and the diarizer's join, which only a forced exit
  abandons. Pinned by `tests/test_start_record.py`.

Single-instance + pid-file ownership (`runtime.py`, pinned by
`tests/test_status_file.py` + `tests/test_socket_supervisor.py`):

- **Start is gated by an atomic `flock` single-instance lock, acquired before any
  capture side effect.** `_acquire_instance_lock` takes an exclusive
  `flock(LOCK_EX|LOCK_NB)` on `.active/onoats.lock`. It is hoisted to the EARLIEST
  point in each entrypoint — the socket supervisor takes it *before spawning the
  capturer* (`_supervise_socket_session`), `run_onoats_dual` *before opening
  PortAudio*, and `run_onoats` (`bot-single` / `python -m onoats`) *before even
  importing the native deps* — so a losing concurrent start raises
  `RecorderAlreadyRunningError` (clean rc=1 at all CLI boundaries) **before** it
  touches CoreAudio/TCC/a device, never after. Acquisition is **idempotent**
  (already-held → no-op), so the later `_write_pid_file` call (a backstop) is a
  no-op in the hoisted paths. This is the primary gate and the only *atomic* one: of N
  racing starts exactly one wins. The lock is held for the **whole process
  lifetime**; the kernel releases it on exit (graceful OR crash/SIGKILL) — there is
  no stale lock to reclaim and **no teardown release call** (releasing during
  shutdown would free the slot while the supervisor is still tearing down its
  capturer). POSIX-only (no-op on Windows; macOS product).
- **The lock descriptor and public leaf are one authority.** The lock opens with
  `O_NOFOLLOW`, must be a safe owner-held regular file, and its device/inode must
  still match `.active/onoats.lock` after `flock` and after the legacy identity
  preflight. A pathname replacement discards that descriptor and retries; a
  nested acquire fails closed if the held public identity was replaced.
- **Identity preflight is the secondary guard, and it runs INSIDE the lock.**
  `_acquire_instance_lock` calls `_refuse_if_live_recorder` (`resolve_flush_target`
  + the indeterminate-but-live refusal) immediately after taking the `flock`, so
  both guards fire at the same hoisted, before-capture point. This catches a live
  legacy/cross-version recorder that holds no `flock` (an older build) — without
  it, such a start would acquire the `flock` and spawn the capturer before
  refusing late in `_write_pid_file`. A stale/recycled/foreign pid does NOT block a
  legitimate start. The `flock` catches concurrent same-version starts the
  read-then-act identity check cannot; the identity preflight catches the legacy
  recorder the `flock` cannot. On Windows (no `flock`) the preflight is the only
  guard.
- **Pid writes are atomic.** `_write_pid_file` writes to a temp file and
  `os.replace`s it into place (same dir → atomic rename), never truncating in
  place — mirrors `onoats.status.write_status`. A concurrent reader (a draining
  recorder's owner-checked removal) sees either the complete old record or the
  complete new one, never an empty/partial file mid-write.
- **The installer's rollback record has one line-format owner.**
  `install_staged._record_line` is used by `_write_record` and by
  `_record_names_archive`, which keeps a baseline archive the record may name. A
  record that is missing is the only "not named" answer besides a regular file
  that is fully read and does not contain the archive line; unreadable, non-regular
  and oversized (larger than the read prefix) records all retain the archive.
- **Pid removal is exact-record checked and fails closed.**
  `compare_and_unlink_pid_record` removes **only** when the file still records
  the captured PID, cmdline, and start epoch. It atomically moves the public
  entry to a private same-directory quarantine and verifies the moved inode
  before removal, so a check-to-unlink successor race cannot delete the new
  record; an inode it cannot prove (mismatch or unprovable identity) is
  restored with a no-replace primitive or retained in quarantine, never
  deleted. `control_socket._quarantine_and_remove` is the twin of this policy
  (neither may import a shared helper: `pid` is vendored, `control_socket` is
  an import-free leaf); `tests/test_quarantine_contract_parity.py` drives both
  through one state space, so change them together. If it reads back as `None` (unreadable/foreign/already
  gone) it is left in place — it must never be assumed to be our own benign
  mid-write. Because `stop` returns on command acceptance (not exit), a
  `stop`-then-immediate-`bot` could otherwise let a draining recorder delete a
  NEWER recorder's pid file. Recorder teardown passes its immutable `PidRecord`; the
  GUI's menu gating (Start only in `.stopped`) already prevents this from the app,
  so the guard protects the CLI/scripted path. A leftover invalid pid file is
  self-healing: `status` reports no valid recorder and the next start atomically
  replaces it.

Running-status publication is a fail-open display boundary after the fail-loud
PID/control authority has been published. If the initial running-status write
raises `OSError` or returns false, the recorder logs one redacted warning,
creates no UI telemetry publisher for that run, and continues capture, STT,
control, transcript persistence, and cleanup with unchanged return semantics.
The owned process exit and run log are then the failure authority; do not invent
a later status record or make rich status a prerequisite for recording.
Native status and PID polling are display consumers of recorder authority, so
both use the same bounded, no-follow, owner-only regular-file reader with a
pathname/inode recheck. Never reintroduce an unbounded `Data(contentsOf:)` read
in the menu bar. The 1 s lifecycle poll makes these reads (and the `ps` identity
probe) off the main actor: `refreshInBackground()` runs `gatherRefresh` on
`SystemOps.backgroundRunner` (a concurrent queue in production) through
`SystemOps.backgroundReader`; only the inline `refresh()` used by action paths
still reads on the main actor (see the CoreAudio bullet under "Per-run
configuration and native/release identity").

Direct-recorder shutdown has two separate bounds. `wait_or_force` propagates a
normally completed task's exception, but after a force event it cancels and
waits only for `SHUTDOWN_CANCEL_TIMEOUT_SEC`; resistant work is left to the
process boundary. `_event_loop.run_bounded_event_loop` then gives pending-task
cancellation and each loop-owned finalizer separate deadlines, so cancellation
grace cannot consume the async-generator/default-executor finalizer budgets.
Once pending-task cancellation fails (a survivor, a raising wait, or zero grace
with pending work) no finalizer runs — finalizing needs `run_until_complete`,
which would hand the abandoned task more turns — and the process hard-exits.

## Per-run configuration and native/release identity

- **Menu-bar preferences are app-owned.** The shared panel applies the saved
  appearance to all destinations through the panel's SwiftUI environment.
  `native/test_panel_appearance.sh` exercises live changes in one host.
  `LaunchState` runs login-item work off the main actor and serializes its
  requests. A service lookup error leaves registration unknown. Only a
  confirmed change saves the handoff. In-app Quit waits for a pending
  change and closes Start admission while it waits. The Settings host window
  refreshes registration when it becomes visible or key, including on return
  from approval. `native/test_recorder_model.sh` covers the handoff ordering
  and refocus paths with a fake login service. Until the first
  successful Settings change, startup accepts the legacy `[app].launch_at_login`
  fallback. After that, macOS owns the registration and external Login Items
  changes persist across Onoats launches.
- **The menu-bar badge and accessibility description share a state mapping.**
  `MenuBarStatus` reads `RecorderModel.displayState` and gives each transition
  its own label, including external Stop while the recorder drains. Keep the
  description on the native `NSImage` and the template treatment. The
  [brand guide](assets/brand/README.md) documents the badge exports.
- **The menu bar edits `config.toml` by line, not as TOML.** `ConfigStore` knows
  `[section]` headers (a trailing comment allowed) and bare dotted keys at the top
  of the file: it adds `stt.service = ...` beside `stt.language = ...`, because a
  `[stt]` header there is invalid TOML. It refuses `stt = { ... }`. A quoted key
  (`"service"`, also with an escape in it) is the bare one, because a second `service`
  beside it is invalid too.
  `effective.read_app_config_value` mirrors the reader; `tests/test_native_contract_parity.py`
  runs both Swift directions over shared vectors.
- **Status stamps are additive and first-terminal-wins.** `StatusRecord.warning_at`
  (branch -> epoch of the last set or change) and `stopped_at` ride the existing
  schema 2: no bump, `read_status` parses both tolerantly (a malformed value reads
  as empty/`None`, never rejects the record), and the Swift mirror carries them in
  Python's field order, each wrapped in `Lenient` so a wrongly typed stamp decodes
  as `nil` there too. `set_warning_branch` and `write_running` stamp through one
  helper, `status._restamp`: a branch is stamped only when its **sanitized**
  message is new or changed, and loses its time when it clears; `write_stopped` and `write_prestart_failure` stamp `stopped_at`;
  `stamp_supervisor_failure` keeps an existing one. `warning` survives a stop, so
  consumers compare the two times. Pinned by `tests/test_status_file.py`.
- **The heartbeat threshold has one resolver.** `runtime.resolve_heartbeat_sec`
  runs in `RecorderSessionConfig.capture()` and feeds `heartbeat_sec`, which
  `dual._record_dual` hands to `DualSilenceDetector`; the detector never reads
  the environment. Layers: `ONOATS_AUDIO_HEARTBEAT_SEC` > `AUDIO_HEARTBEAT_SEC` >
  `[tuning].audio_heartbeat_sec` > 120 s, each used only when finite and `> 0`.
  **`0` means "default", never "off"**: `onoats init` writes `0.0` into new
  configs and keeps a numeric value already in the file on rerun (a
  non-numeric one becomes `0.0`; never the environment's).
  `OnoatsConfig.audio_heartbeat_sec` is not the recorder's source; do not
  route a reader through it. Pinned by `tests/test_heartbeat_threshold.py`.
  The silence timeout and the segment-hint gap follow the same shape:
  `runtime.resolve_silence_timeout_sec` / `resolve_segment_hint_threshold` feed
  `RecorderSessionConfig.silence_timeout_sec` / `.segment_hint_threshold`
  (`SILENCE_TIMEOUT_SEC` > `[tuning].silence_timeout_sec` > 300 s, and
  `SEGMENT_HINT_THRESHOLD` > `[tuning].segment_hint_threshold` > 120 s; a
  non-finite or non-positive value warns and uses that key's own default; text,
  a boolean, a non-table `[tuning]` or an integer `float()` cannot hold reads as
  unset, quietly, in `OnoatsConfig._tuning_float`).
  An unusable higher layer does not fall through to a lower one. Neither
  entrypoint reads the environment itself, and `onoats init` carries only the
  FILE's value across a rerun (`init._file_tuning_seconds`, as for the
  heartbeat). Pinned by `tests/test_tuning_config.py` and
  `tests/test_init.py`.

- **Each STT service has its own model.** `OnoatsConfig.stt_model` resolves
  `STT_MODEL` > `[stt.<service>].model` > the older shared `[stt].model` > default
  (`DEEPGRAM_DEFAULT_MODEL` for Deepgram). The menu bar writes only
  `[stt].service`, so `onoats.config.file_stt_model` skips a shared name that
  belongs to another service (`onoats.config.stt_model_owner`). Only published
  names have an owner, plus any name with a `/`, which is Whisper's; a custom name
  or a bare directory name has none, however it starts (`nova-3-ct2`), and every
  service reads it. `onoats init` replaces the shared key by writing each service's
  `file_stt_model` to its own table, so a rerun changes no service's model. A model
  that is not a string is unset. Do not read `[stt].model` directly. Pinned by
  `tests/test_config.py` and `tests/test_init.py`.
- **Deepgram's languages depend on the model.** `DEEPGRAM_LANGUAGES`
  in `onoats.stt.deepgram_models` is the one table, `multi` included. Its keys are
  also the names `stt_model_owner` recognises, so a new model is added once. A language the model does not list gets English and a WARNING without the
  value; a model that is not in the table takes any language in it. pipecat's
  `Language` enum is not a check: it lacks languages Deepgram has. The services share
  one `[stt].language`, so a value only Deepgram takes must not reach the others:
  `_resolve_stt_language` turns `multi` into detection for them, and
  `_whisper_language` gives local Whisper a code from `_WHISPER_LANGUAGES` or none
  (none for Cantonese on a model older than large-v3, or for anything but English on an
  English-only CPU model, which faster-whisper would refuse to load). Pinned by
  `tests/test_stt_config_wiring.py`.
- **Deepgram reconnects for as long as the recording runs.** pipecat 1.19 gives up
  after 3 reconnects, 4 handshakes or 3 quick drops and ends its receive loop.
  `onoats.stt.deepgram_service.RecorderDeepgramSTTService` overrides three private
  names, all needed: `_report_error` drops the "out of attempts" flag,
  `_receive_task_handler` starts the loop again after `RETRY_PAUSE_SEC`, and
  `_connect_max_failures` is infinite, because at its limit pipecat stops recording
  the wait (backoff or `Retry-After`) before the next handshake. The next attempt
  starts at most 10 s after a failed one, or 30 s (pipecat's cap) after a
  `Retry-After` given in seconds; pipecat ignores one given as a date. An error with
  a permanent category (a refused key or model) still makes the service unusable and ends the retries. `runtime` maps each
  `SttConnectionEvent` to the panel's STT row and to the instance's `stt-mic` /
  `stt-system` warning, with fixed text, because a connection error can quote the
  request. A drop is reported before the first reconnect attempt, which can hang for
  10 s, and every failed attempt writes the warning again. Ready is reported only once
  the connection has lasted `SETTLE_SEC`, because a server can accept a connection and
  close it at once, and never after a newer drop. A refusal for lack of credit (HTTP
  402) is retried too, since added credit ends it, but has its own warning; pipecat's
  retry loop repeats each failure without its cause, so `_report_error` keeps that
  report from replacing the cause. An event names a cause in its typed `reason`; its
  `detail` is display text, never a key. Only ready clears a warning. `bot-single`
  writes its warnings to the plain `stt` branch, once its own status record is on
  disk. The panel's STT row begins at "starting" only for a service that reports its
  state (`runtime._initial_stt_state`: websocket, Whisper, which reports its model load
  and each decode, and streaming Deepgram); otherwise no event would ever end it.
  `tests/test_dual_socket_source.py` pins that. The stamped `them` arm of a diarized
  Deepgram recording works per request instead (see "Them-channel diarization
  invariants"): it has no connection to keep up, sends nothing until its first
  segment, and so begins at "unknown". The pipecat floor is 1.19.0, so
  `deepgram_models.pipecat_connects_to_deepgram` is true on every supported install.
  The tests never look for a private name to decide whether to skip, so a rename
  fails them (`tests/_deepgram.py`). Pinned by `tests/test_deepgram_reconnect.py` and
  `tests/test_bot_single_warnings.py`.
- **Speech that is open at Stop is ended, not dropped.** pipecat's segmented services
  throw away a segment that has no VAD stop when the `EndFrame` arrives. So every arm
  uses `onoats.processors.recorder_vad.RecorderVADProcessor`, never pipecat's
  `VADProcessor`: on `EndFrame` with speech open it broadcasts the VAD stop first, and
  after that it lets no audio and no VAD frame through. Each start gets exactly one
  stop, so the STT services, the span queue, the labeler and the silence detectors need
  nothing of their own. A `CancelFrame` ends no speech. Speech the VAD has not confirmed
  (`start_secs`, 0.2 s) stays untranscribed. The streaming Deepgram service needs one
  thing more: at `stop()` pipecat cancels its receive task before the answer to
  `Finalize` is here, so `RecorderDeepgramSTTService.stop` first waits until every request
  on the current connection is answered, at most until `LAST_WORDS_SEC` after the last
  one was sent. The limit starts after the send, which can take up to 5 s, and not in
  `request_finalize`, which pipecat calls before it. `stop()` cannot begin during that
  send: the VAD stop is a system frame, which pipecat handles to its end before it
  hands on the `EndFrame` behind it. A send that failed starts no limit.
  Requests and answers are counted, because an answer does not name its request.
  Never let time close a request: a late answer looks like a missing one, and a Stop
  that ends too early loses words, while one that waits costs 2 s. Deepgram does not
  promise an answer, so after a missing one each Stop soon after speech waits until the
  limit, until the next connection. pipecat marks at most one answer to several open
  requests as final; only `--live-terminal` reads that mark. Do not mark the others by
  hand: a late one can then be marked after new speech has begun. Pinned by
  `tests/test_speech_open_at_stop.py` (service x pipeline x speech x end, both arms; and
  requests x send x answers x connection x Stop time on a fast clock).
- **A Start that could never transcribe is refused before capture.** `runtime.check_stt_at_start`
  runs right after the instance lock: in the socket supervisor before it spawns the
  capturer, in `run_onoats_dual` when no supervisor passed a session config, and in
  `bot-single`. Deepgram: only a refusal pipecat classes as permanent stops the Start;
  an outage, no credit or a check that cannot run (a renamed pipecat private name)
  starts the recording, whose own retries and warning take over. An error from an HTTP
  proxy is not Deepgram's answer and never stops it. Every message and the download
  note go through `_mask_log_text`, because the key can be pasted as the model name.
  Whisper: only that its packages import (on the CPU path `faster_whisper` also by name,
  because pipecat's module may import it only to load the model) and that the model's
  required files are here, looked for again after a download, because huggingface_hub offline returns a partial
  folder without an error. The service then loads that folder, not the model name: given
  a name, `mlx_whisper` contacts Hugging Face at every load. No error text from the
  download is shown, only its type, since it can hold part of a proxy password.
  Do not load the model there: a cold 1.6 GB model
  took 21 s once, and speech in that time would not be captured, whereas segments wait
  for `RecorderWhisperSTTServiceMLX`'s load. The download is a child process so that Stop
  can kill it. Pinned by `tests/test_stt_start_check.py`; what the status file says
  meanwhile is `onoats.start_record`'s (see "One Start, one owner of its signals and its
  status").
- **The Deepgram key is masked in every log sink.** pipecat logs connection
  errors. pipecat 1.19, the floor, connects without the Deepgram SDK, but the
  masking stays: pipecat's own redaction catches only a labelled key
  (`Authorization: ...`).
  `RecorderSessionConfig.capture` registers the key before it reads any other setting,
  whichever service is chosen, because the key can be pasted into another setting; the
  STT label, every text `StartRecord` writes and the refusal that each entrypoint prints
  are masked with it too. The user and password of a
  malformed proxy URL are registered there as well, for every service, as urllib quotes
  them and not only whole. Secrets can
  overlap, so `_mask_log_text` replaces the longest first, and each is also registered
  as `repr()` writes it.
  `runtime._clean_every_log_record` sets loguru's one global patcher.
  `logger.configure(patcher=...)` anywhere else would replace it. It masks
  the message and `record["extra"]` (keyword arguments, `bind()`,
  `contextualize()`) in a copy, never the caller's objects, and renders tracebacks
  itself, without loguru's local variable values. loguru does not catch a patcher's
  exception, so it must never raise. `config.looks_like_bearer_token`
  refuses a key holding characters that are escaped when printed. Pinned by `tests/test_stt_config_wiring.py`.
- **What is said stays out of the run log.** The app keeps a recorder's output as a run
  log. pipecat logs the text after each decode at DEBUG, and each transcription frame at
  TRACE. The patcher from the entry above, `runtime._mask_log_secrets`, puts a character
  count in place of the words, for every service and sink, and leaves the record.
  `RecorderSessionConfig.capture` installs it for every recorder, also with no key to
  mask. `runtime._LOGGED_WORDS` lists the wordings of pipecat's records. When pipecat
  changes one, `test_no_log_record_holds_what_was_said` in
  `tests/test_speech_open_at_stop.py` fails: it runs each service's own `run_stt` and
  looks for the words in every record. `--live-terminal` still prints the lines to
  stdout, as asked.
- **One immutable recorder configuration per Start.** Both entrypoints capture
  `RecorderSessionConfig` once after the instance lock and initial config read.
  STT construction for both arms, banner/display text, telemetry, diarization
  preflight, reconnect/kickstart authority, and shutdown RSS diagnostics consume
  that same snapshot. Recorder paths must not reload configuration on demand;
  only explicitly standalone diagnostics may omit the snapshot.
- **Native caches are generation-complete.** Menu-bar liveness cache keys contain
  PID, the stored command fingerprint, and a positive start epoch. Missing or
  malformed epochs and changed commands/epochs invalidate the entry. An owned
  process exit is clean only at status `0`; a requested Stop never masks a
  non-zero exit, and status diagnostics are accepted only from the matching
  generation, spawn floor, and active data directory. A child that exits before it
  published a PID has no generation: its stopped record is accepted when it has the
  child's PID and is not older than the spawn, for display only, and never admits
  automatic recovery (`testExitDiagnosticIdentityStateSpace`). While such a child waits
  for something it named, the panel offers Cancel (`RecorderModel.canCancelStart`).
- **The menu bar never calls CoreAudio on the main actor.** Every CoreAudio
  read there is a round trip to `coreaudiod` and can stall for seconds.
  `AudioDeviceMonitor` (in `AudioDevices.swift`) owns the device snapshot: one
  serial read queue, coalesced requests, notification-driven refresh. Do not
  call `AudioDevices.*` from `RecorderModel.refresh()` or any other main-actor
  path. Pinned by `testAudioDeviceMonitorNeverBlocksCallers` and
  `testModelReadsAudioDevicesOffTheMainActor` in `RecorderModelHarness.swift`.
  The model takes the monitor from an injected factory (`makeAudioMonitor`);
  production builds the real one, and tests build one with a fake read/set and
  `observeSystem: false`, so shipped code holds no test setter.
  A picked mic shows at once and is pinned in the monitor against reads that
  were queued ahead of the set (the pin is derived from the pick record: the
  picked ID and name until that pick's own set returns; pinned reads publish
  the pick, under the picked name even if enumeration missed the device; the
  first read after the set is authoritative, so a failed set reverts the
  picker). Pinned by `testPickedMicSurvivesStaleReads` and
  `testSetMicDeviceUpdatesThePickerAtOnce`; snapshots carry a pick epoch so one
  already queued on the main queue when the pick lands cannot flip the picker
  back (`testPickSurvivesAnAlreadyQueuedSnapshot`; the model compares it with
  the monitor's `micChange.epoch` and keeps no copy);
  `AudioDevices.coreAudioCallCount` lets the harness prove the lifecycle poll
  (the 1 s timer's `refreshInBackground()` and the inline `refresh()`) makes no
  CoreAudio call at all, not only none through the injected reader.
  Reads and sets share one serial `.userInitiated` queue
  (`BackgroundRunner.serial(label:)`; an injected runner must be serial too):
  the pin depends on a set running after every earlier read has published, so
  do not split them. A set still queued when `stop()` runs does nothing: no
  default change, no wake; nor does a set or a read already running then
  record a result or wake a waiter, and `stop()` drops the registered wakes
  without calling them; `whenMicChangeResolves` on a stopped monitor registers
  and calls nothing and returns nil (`testSetQueuedBeforeStopDoesNotRun`).
  Accepted bound: the monitor serves one caller at a time, the model on the main
  actor. `setDefaultInput` numbers the pick under its lock but submits the set
  after unlocking, so two concurrent callers could queue the older pick's set
  last: the CoreAudio default would end on the older pick while the record
  (which only the latest pick's own set updates) waits for the newer one. Do not
  call it from off the main actor. `coreaudiod` restarting
  (`kAudioHardwarePropertyServiceRestarted`) is a device change and also
  re-registers every listener, because CoreAudio documents that a client's
  added listeners "must be re-established by the client" after a restart
  (`serviceRestarted()`, `reinstallListeners()`; the harness runs with
  `observeSystem: false`, so only the real HAL exercises this path). The
  listeners use `AudioObjectAddPropertyListener` (C proc plus one retained
  `ListenerContext`), never the block API: on macOS 27
  `AudioObjectRemovePropertyListenerBlock` returns `noErr` but leaves the block
  registered (measured against the live HAL, with a plain closure, an
  `@convention(block)` object and a nil queue), so a `stop()` or a
  re-registration built on it stacks listeners; the proc form's removal stops
  deliveries. A callback arrives on a CoreAudio thread, so everything it reaches
  must stay non-blocking. Every CoreAudio device notification goes through
  `noteDeviceChange()`, which counts it, withdraws what earlier reads saw of
  the pick (`seen = .withdrawn`) and queues a read (one already queued
  serves). A confirmation exists only if a settled read after both the pick's
  set and the latest device change shows the target: the notification itself
  takes an earlier confirmation back (the picked mic may be gone), and until a
  settled read follows it even a rejected set is unresolved rather than
  `.failed` (`testDeviceChangeInvalidatesAnEarlierConfirmation`); a read records
  what it saw only if no notification arrived while it ran, since `snapshot()`
  reads the default first and the slow device list after
  (`testDeviceChangeDuringASnapshotCannotConfirmThePick`). Such a read still
  publishes for display. A pick a recording already noted
  (`reportedPickEpoch`) is never waited for again, so a notification cannot
  hold back a later Start.
  `start()` waits (up to `micChangeWait`, 3 s) for the latest mic pick to be
  resolved, because the capturer binds the default input at launch. The
  monitor keeps the latest pick as facts (`PickRecord`: epoch, target, its own
  set's result, `seen`: nothing, withdrawn, or the default the latest
  readable, settled read after that set and the latest device change reported)
  and derives `micChange` (epoch plus `MicChangeOutcome`, nil while
  unresolved) from them each time it is asked: `.confirmed` while the latest
  such read shows the picked device, `.failed` once its set returned an error
  and no such read shows it and none is awaited after a device change,
  otherwise nil. So a read after a confirmation can take it back (the device
  unplugged), another device is not proof the pick failed (an earlier pick of
  ours may land first), an unreadable default proves nothing, and only the
  pick's own set (`record.epoch == epoch`) records a result or drops the pin.
  Do not store a decided outcome in the monitor: a stored one is what kept
  missing later reads. `whenMicChangeResolves` only prompts the caller (no
  timer in the monitor).
  A Start reads the CURRENT record when it acts, never a value captured
  earlier. `micDecision` is ready when the latest pick is resolved or already
  noted, or (`.timedOut`, the model's own `MicNote`, never a monitor outcome)
  once the Start's deadline passed. A click becomes one `PendingStart` (its
  token, the click's directory and Seminar choice, a deadline, a wake; the
  launch leaves `nextDataDir` as the latest poll read it, so a directory chosen
  after the click stays the next one, as `testWaitingStartKeepsTheNextDirectory`
  pins) and `advancePendingStart()` is its only decision point: on the click, on
  each wake (hopped to the main actor) and at the deadline (a
  `SystemOps.schedule(after:)` one-shot armed on the first wait), each carrying
  the Start's token, because a cancelled one-shot's callback may already be
  queued. A Start waits only while the model shows no recorder: `state`'s
  `didSet` (`state` is `private(set)`, so only the model writes it) retires it
  (no spawn, no note, `reportedPickEpoch` untouched) the moment
  `state.showsRecorder` holds, so a recorder the poll adopts spends the click,
  and that recorder exiting before the pick resolves (stopped from the panel or
  on its own) cannot revive it; only a new click records. The external adoption
  in `applyRefresh` is the only `state` writer that can show a recorder while a
  Start waits (the others need `proc` or automatic recovery, which
  `userStartAllowed` excludes at the click), and Quit retires the Start itself.
  `advancePendingStart` does only non-blocking main-actor work: if
  `userStartAllowed` no longer holds (Quit waiting for its helpers, or the CLI
  gone) it retires the Start with no spawn and no note; if `micDecision` is nil
  it (re)arms the wake and keeps waiting; otherwise it retires the record and
  launches from it in the same step, with no `SystemOps` call between the mic
  read and the spawn but the run-log reservation that always preceded a spawn.
  The app does not prove liveness at launch: like every Start before this
  waiting path existed, it trusts the model (kept at most a poll, 1 s, stale),
  and the CLI's directory lock refuses a second recorder in the same data
  directory, so one that appeared since the last poll ends in the normal
  failed-launch state. Do not add a blocking read to the Start path to prove
  more. Accepted bounds of deciding once, from the model, at the click, wake or
  deadline (each needs new state or a wait to close, and the capturer, which
  binds the default input when it starts, is the authority on which mic
  records): (1) a device notification that lands after `micDecision` read the
  record (while the run log is reserved, or any time before the capturer binds)
  does not hold the Start back, so the recording can use a fallback mic without
  a note; (2) a launch the CLI's directory lock refuses (a recorder appeared
  since the last poll, at most 1 s ago) still sets `reportedPickEpoch`, so the
  next Start neither waits for that pick nor notes it; (3) automatic heartbeat
  recovery calls `beginStart` directly and never consults `micChange`, so a pick
  made while recovery classifies (its set possibly queued behind a read) may not
  have landed when the replacement capturer binds; recovery leaves
  `reportedPickEpoch` alone, so the next manual Start still waits for and
  notes that pick; (4) Quit leaves the monitor running until the app exits,
  because a timed-out Quit keeps the app up and its picker must still apply
  picks, so a pick made before Quit whose set is still queued behind a slow
  read can change the system default while Quit waits for a Stop or Flush
  helper (at most the 15 s Quit timeout); that is the device the user picked,
  and a set still queued when the app exits is dropped; (5) the launch step's
  `canSpawnRecorder` re-check (in `beginStart`, after `micDecision`) stats the
  CLI path with `FileManager.isExecutableFile` on the main actor, as
  `canStart` already does on every panel render, so a CLI volume that stops
  answering can stall it, as it would stall the spawn of that same path; the
  harness's `FakeSystemOps.isExecutable` deliberately does not count as
  blocking, so I7 bounds the disk and process-table reads that could make the
  mic outcome stale, not this pre-existing stat; (6) a rejected set resolves the
  pick as `.failed` when it returns, before the post-set read, because the set's
  result establishes only that the set returned an error: if the macOS default
  already was (or still became) the picked mic, the capturer binds the picked
  mic while the note says the recording uses the previous one. The note is
  wrong, the recording is not; the capturer's binding is the authority. The
  first recording after a pick notes it (`.failed`: uses the previous
  microphone; `.timedOut`: may use it), whether the pick resolved before or
  after the click, and sets `reportedPickEpoch`: a pick is waited for by at most
  one recording, so a pick macOS never applies costs one Start its 3 s, not
  every later one. `canStart` is `userStartAllowed` with no Start waiting, and
  Quit retires a waiting Start (deadline and wake cancelled), so no Start spawns
  a recorder Quit never asked to stop. Snapshots, wakes and background poll
  results reach the main actor through `SystemOps.mainActorHop` (the main queue
  in production), and the monitor takes an injectable serial `BackgroundRunner`,
  so the harness steps them by hand. `displayState` folds a waiting Start into
  `.starting`; the panel and the menu-bar icon read it, not `state`. The
  picker's options always contain its selection (`setPickerOptions`), since a
  read can list devices without the one just picked. Accepted bound: a read
  queued ahead of a pick's set can list the picked ID under a stale name (or
  `<unknown>`), and `setPickerOptions` keeps the listed name when the ID is
  present, so Settings can show that label while the set is pending; the next
  read after the set corrects it. Label only: the pin keeps the selected ID and
  the Start decides from the monitor's record. Pinned by
  `testMicPickAndStartInterleavings`: every interleaving of up to 5 steps after
  each of five seeds (fresh; a Start waiting on a queued set; a Start whose wake
  is queued over a confirmed pick; a decided Start whose fired deadline's
  callback is still queued; a waiting Start an adopted recorder retired) over
  mic picks (at most two in all), set results, reads (the old default, either
  pick, unreadable), a device change during a read that shows either pick, a
  device change at any other time (with or without a read queued), Start clicks
  (at most two), the deadline firing (its callback queued, so a cancelled one
  can still arrive), Quit, main-queue deliveries, the poll adopting a CLI
  recorder, Stop Recording on it and that recorder exiting, our recorder exiting
  and a Flush helper exiting: 311,702 sequences, and 375,725 more that also step the
  checks of the CLI (`CommandLineChecks`, below), shared by ten processes, in about two minutes
  (`ONOATS_INTERLEAVING_DEPTH` runs it deeper). After every step it checks the
  monitor's record against an outcome derived from the trace alone (not from
  `PickRecord`'s rule) and the Start against the contract's own account of it: a
  spawn only from a click that need not wait or the waiting Start's own wake or
  deadline, never while the model shows a recorder, and with no blocking
  main-actor `SystemOps` call in that step before the spawn but the
  run-log reservation; a retire, with no note, the moment the poll shows a
  recorder; no spawn from a click made before the poll last showed a
  recorder (I9, from the trace alone); no spawn over an unresolved, unnoted
  pick before the Start's own deadline; the note rule; stale callbacks
  change nothing; no deadline or wake left behind; nothing after Quit; the
  picker's options contain its selection. Scripted through the same world:
  `testWaitingStartRereadsTheMicAtLaunch`,
  `testStoppingAnAdoptedRecorderCannotReviveARetiredStart`,
  `testStaleTimerCallbacksCannotDecideALaterStart` and
  `testWaitingStartLaunchesWithTheClickedSeminarChoice`. On real queues:
  `testStartWaitsForAPendingMicChange`, `testWaitingStartKeepsTheNextDirectory`,
  `testMicChangeResolutionStateSpace` (with
  `testOvertakenPickKeepsItsOwnRecord`), `testDeferredStartStateSpace`
  (pick result x newer pick x when Start is clicked),
  `testDeferredStartLifecycleStateSpace` (recorder: none, ours, one appearing
  in the launch directory with or without a poll after it, one adopted in a
  newly configured directory that keeps running or exits, x Quit x data
  directory), `testPickerOptionsAlwaysContainTheSelection` and
  `testStartIsImmediateWithNoPendingMicChange`. Opening Settings requests a
  refresh and shows "reading devices…" until the first snapshot
  (`audioDevicesLoaded`). The single-value `defaultInput*` helpers were
  removed; `AudioDevices.inputDevices()` and `setDefaultInput` remain and,
  like every `AudioDevices.*` call, must only run off the main actor. A
  passed `makeAudioMonitor` factory always builds a monitor; with neither a
  factory nor `startPolling` there is none and a pick is display-only.
  The monitor snapshot also carries `micAccess` (`AVCaptureDevice.authorizationStatus`,
  read off the main actor); when it is denied or restricted the panel and
  Settings show `RecorderModel.micAccessWarning`: the capturer checks the same
  grant before opening either audio socket and exits `mic-denied`, so the
  warning says recording will fail to start (Start stays enabled; the failure
  is reported as usual). Denied points at the System Settings switch;
  restricted (a policy holds it, the user cannot change it) asks whoever
  manages the Mac instead. System-audio access has no public preflight, so it is
  not checked. Accepted bound: `micAccess` is read at the end of the device
  snapshot, so it is only as fresh as the last read that completed; while
  `coreaudiod` stalls a read (3-8 s observed), a reopened panel queues its
  read behind the stalled one and a grant changed meanwhile shows when that
  read returns. Publishing it sooner needs a second publish path or a
  main-actor seam; the capturer's own check at launch is the authority.
  The 1 s lifecycle poll is `refreshInBackground()`: the config, status and PID
  reads and the `ps` identity probe (`gatherRefresh`) run on
  `SystemOps.backgroundRunner` (a concurrent queue in production) through
  `SystemOps.backgroundReader` (a Sendable `RefreshReader`; `NativeSystemOps`
  builds it per poll from copies of its probe seams), then `applyRefresh` runs
  on the main actor. The inline `refresh()` gathers through
  `MainActorRefreshReader`, which is deliberately not Sendable (it traps off
  the main actor); both conform to `RefreshReading`. A result gathered before
  any write to `proc`, `activeDataDir` or `identityVerdict` (their `didSet`s
  bump `refreshGeneration`) or before an inline `refresh()` is dropped; one
  that still says alive is re-checked with a signal-0 probe, so an external
  recorder that exited after the probe is usually not shown running. That
  re-check is not an identity proof (a recycled PID passes) and need not be:
  published liveness is up to one poll old in any case, the next poll's `ps`
  probe corrects it, and Stop/Flush pass `--expected-pid`/
  `--expected-start-epoch`, which the CLI re-verifies against the live command
  line (`testRecycledPidPublicationIsBoundedByIdentityCheckedControls`). A
  tick is skipped only while a read of the same generation is in flight
  (`pollGathers`, at most `maxPollGathers`, 4, in flight): a read stuck on an
  unresponsive volume (a network share) holds back neither a newly spawned
  recorder's read nor one after an in-app directory change, since both bump
  the generation and the next tick reads afresh on another worker, and the
  stuck read's result is dropped when it returns
  (`testStalledPollDoesNotHoldBackANewGeneration`). Accepted bound: a stuck
  read keeps its slot until it returns, even after a spawn or directory
  change made its generation obsolete, so four reads hung at once (on dead
  volumes) skip every tick until one of them returns. Even one stuck read skips
  every later tick of its own generation, and an external recorder exiting bumps
  nothing (no model callback sees it), so a single read stuck in a file read or
  the `ps` probe keeps the menu showing an external recorder that has exited,
  with Start disabled, until that read returns. Meanwhile the menu
  stays as last applied (a recorder we just started stays at Starting,
  without Stop or Flush), Quit still stops our recorder, and the CLI, whose
  directory lock and `--expected-pid` checks do not depend on the poll,
  stays the authority. A `config.toml` edited outside the app bumps nothing,
  so while the old directory's read is stuck the menu notices the new
  directory only when that read returns. For the same
  reason a poll that found a live recorder in the old directory and applies
  after such an edit adopts it and pins `activeDataDir` there: the menu
  follows that (real) recorder until it exits, then the configured directory;
  the window is one gather, and closing it would need a blocking config read
  on the main actor. `refresh()`
  itself stays synchronous for action paths and tests. The poll always goes
  through the runner: the harness's `FakeSystemOps` reads its own storage on
  an inline runner by default (the result still hops), and a test that blocks
  a read calls `readOffMain(_:on:)` with a thread-safe reader and `.concurrent`
  or a hand-stepped runner (the storage reader traps off the main actor).
  Anything the gather calls
  must be `nonisolated` and `@Sendable` (the data-dir resolver included): a
  main-actor closure called from the queue traps under
  `-Xfrontend -enable-actor-data-race-checks`. Pinned by
  `testLifecyclePollRunsItsReadsOffTheMainActor`,
  `testLifecycleTimerPollsOffTheMainActor` and
  `testBackgroundResultInvalidationStateSpace`. `refreshTelemetry()` (4 Hz)
  still reads on the main actor.
- **Settings' speech-to-text choices go through one commit sink.** `SttChoicesModel`
  sends each typed choice (service, WebSocket model, language, speaker labels, the
  Deepgram key) to an `SttCommitSink`: `WriteNowSink` (writes `config.toml` through
  `ConfigStore` at once), `CommandSink` (the Deepgram key and the diarizer download
  run `onoats` subcommands; every other choice goes to the writer), `HoldSink`
  (first run keeps it in memory) or `AddonSink` (in front of them in Settings: a pick of
  Whisper on a runtime without it is saved by the install). Each view shows saving, saved, held, failed (reason),
  or "saved but not checked". A toolbar pick writes `[stt].ws_host` and `[stt].ws_port`
  only, in one `ConfigStore.writeValues` commit, so a failure leaves neither; the app shows a note for `ws_socket`, `ws_uri`, `STT_WS_*` and `launchd_label`
  and edits none of them. `SttLanguages.swift` holds the Deepgram and Whisper language
  tables, pinned to `deepgram_models.DEEPGRAM_LANGUAGES` and
  `runtime._WHISPER_LANGUAGES` by `tests/test_native_contract_parity.py`, and the
  model-ownership rule (`modelOwner`, `fileModel`: `stt_model_owner` and `file_stt_model`
  in Swift, run over shared vectors by the same test), so a shared `[stt].model` that
  names another service's model does not choose the language menu.
  `SttChoicesModel.refresh()` never reads `config.toml` back over a kind of choice the
  hold sink keeps (`heldKinds`), because first run has no file yet. A command that the
  time limit stopped has `timedOut` set by `SttCommands.run`, and `onoats` output is read
  by its last line, since standard output and error share one pipe.
- **The Deepgram key crosses to `onoats deepgram-key` on standard input only.** Never
  an argument, an environment value, a log, a status file, the app's defaults or the
  run log. `SecretText` prints as `<secret>`, the field is cleared the moment the
  key is handed over, anything the command prints is scrubbed of the key, and the
  command's environment is `HOME`, `XDG_CONFIG_HOME` (so it finds the same
  `secrets.env` the app edits), a fixed `PATH`, `LANG` and the proxy names the check
  honours. `init._write_secrets_env` is the one writer of `secrets.env` (mode 0600),
  for `onoats init` and for `deepgram-key set` and `remove`. Exit codes: 0 saved, 3
  Deepgram refused the key, 4 it could not be checked (the app then offers `set
  --skip-check`), 2 the installed CLI lacks the command.
- **Every helper process of the app is a `SessionProcess` child.** `SessionProcess.swift`
  is the one `posix_spawn` runner: its own session, only the descriptors named, a
  bounded 4 KB output tail, a registry (`SessionRegistry.shared`) so Quit ends each
  group (SIGTERM, then SIGKILL for the group) and waits until the registry is empty
  before it exits. Every exit is that Quit: `AppDelegate.applicationShouldTerminate` sends
  a log-out, Command-Q and AppleScript to `RecorderModel.mayTerminate`, and macOS waits for
  the answer (no, when Quit gives up after 15 s, also while it still waits for a login item:
  `quitApp(after:giveUp:)` owns that limit, for Settings' button too).
  macOS refuses an exit without asking while a dialog is open; `terminateApplication`
  returns false then, and the app goes on. A command that Quit ended returns
  `SttAppQuitting` and never a result, also when the app then stays. Quit closes the one
  `AdmissionGate` first (`RecorderModel.spawnAdmission`; every new spawner must take it): a Settings
  command asked for afterwards is refused ("The app is quitting."), and one that
  registered after Quit's snapshot ends itself. A leader that exits before `terminate()` is called is not
  group-killed; that residual is accepted.
  `SessionSpec.output` says where standard output goes: `.merged` with standard error,
  `.separate` for a line that is parsed, or `.lines` for a stream (an unfinished last
  line is dropped, and none arrives after `wait()` returned).
- **Native model helpers stay separated by responsibility.** `RecorderModel.swift`
  coordinates observable lifecycle/UI state; `RecorderSystemOps.swift` owns
  process, filesystem, clock, and polling effects; `RecorderRecords.swift` owns
  status/PID schema parsing. Config and audio-device parsing remain in their
  existing `ConfigStore.swift` and `AudioDevices.swift` owners.
- **The app embeds a pinned `uv` and hashed requirements.** `native/uv-pin.txt` is the
  one version: the four workflows' `setup-uv` literals equal it, and `uv.lock` and the
  two `native/requirements-*.txt` exports are written only with that binary
  (`native/README.md` has the commands). A change of `uv.lock` needs new exports, or
  `tests/test_runtime_requirements.py` fails. `ONOATS_SKIP_LOCK_EQUALITY` is for
  `pipecat-drift.yml` alone and skips exactly three comparisons. `DEBUG_INSTALLER=1`
  works only on the make command line and builds a binary with its own name, so a
  release build cannot pick it up; `release_upload.sh` (gate 3) also refuses an app whose
  binary names `ONOATS_INSTALL_FIND_LINKS`, one without a file that the installer or
  the recorder needs, which the signature does not notice, and one whose package lists differ
  from the tag's; gate 5 refuses one whose `uv` has another version than the pin. A cached `docopt` build makes `uv` ignore
  `runtime-build-constraints.txt`: test that pin with a fresh `UV_CACHE_DIR`.
- **The app has one order for which `onoats` it runs.** `OnoatsCLI.resolve`: an explicit
  `cliPath` default (whatever is at that path), then the app's own runtime when
  `current` names a complete one, else none. It never picks `~/.local/bin/onoats` by
  itself, so `make install-cli` writes `cliPath`, `release_install.sh` sets it for the
  smoke (and puts the old state back unless the install succeeds), and the smoke fails
  when it is unset. `gatherRefresh` reads the runtime folder off the main actor into
  `RecorderModel.cli` and `runtimeStatus`; the checks and the spawn read only those two.
  `RecorderModel.startRefusal(waiting:)` refuses a user's Start on an outdated runtime or
  one that lacks the service's add-on, never on an explicit path. `app_view.read_app_cli_path` mirrors
  the order for `status --json`, and both sides run one table of directory names
  (`Tests/runtime-directory-names.json`). Pinned by `testCommandLineResolutionStateSpace`,
  `tests/test_app_view.py` and `tests/test_release_install_script.py`.
- **`CommandLineChecks` owns what the app asks its CLI before Start.** `--version`
  always, `model status --json` when the service is Whisper, the add-on is there and the
  version is at least 1.9.0. Each answer is keyed (CLI path, kind and the runtime that
  `current` names, because an update keeps the path; for the model also service, model name
  and config path), only the latest ask may answer, and one that Quit stopped is no answer.
  A version check that timed out or did not start is asked again after 10 polls, then after
  twice as many each time, up to 300; a command that finished is not. Such a retry stays due until it has an answer. `RecorderModel.startRefusal(waiting:)` is the one gate, read at
  the click and again before the spawn. A click needs a settled version. A waiting Start
  keeps the last answers while a check runs again or another CLI is asked, is retired by
  an answer that refuses it, and is retired when the service or model changes. The app's
  own runtime is refused on a wrong or unreadable version and on a model known to be
  missing; an unknown model status never refuses, and an explicit CLI only gets a notice
  (`startNotices`). "Deepgram has no key" is a notice too, from `SttChoicesModel`, and so are speaker labels that
  still wait for their model (`onLabelsWaiting`). The
  checks run through `SystemOps.runCheck`, which the harness answers. Pinned by
  `testStartChecksStateSpace`, `testStartCheckLifecycle`, `testDeepgramKeyNotice` and the
  second half of `testMicPickAndStartInterleavings`.
- **The runtime installer's file rules live in one place.** `RuntimeStore`
  (`RuntimeInstaller.swift`) is the only code that changes
  `~/Library/Application Support/Onoats/runtime`, off the main actor and with
  `.lock` held; `RuntimeInstaller` is the state machine, and `NativeRuntimeOps` has the
  effects. The order at the end of an install is fixed: version check, `.addons`,
  `.complete` and the new link under a temporary name, config keys, `current` (a rename),
  then the delete of the old directory. A full disk fails before the settings ask for the
  new runtime. From the
  markers on, neither Cancel nor Quit stops it, because stopping deletes the new directory
  (`testQuit`), and the app does not exit before that is done
  (`RuntimeInstaller.isPublishing`). Add-ons are read again under the lock, so one that
  another copy of the app added stays. Only a name of the form `<version>-<8 hex>` is ever
  deleted, and a folder only if it holds nothing but the installer's own files: a recording
  folder can have such a name. One that the command line of a running process names stays
  too (`isNamedByProcess`): the app sees only the recorder of its own data folder, and a
  terminal can have started one for another. `prune` asks this again before each delete. A
  temporary file is never a folder, so a folder with such a name stays. The folder pickers refuse a folder in here
  (`RuntimeStore.holds`), one that is read-only and one whose path is too long for the recorder's control socket
  (`RecorderModel.dataDirProblem`). `RecorderModel` owns the one
  installer: `isRecorderFree` is the condition for an install and for deleting an old
  runtime (nil, so neither, while `ps` cannot say what the recorded PID is), and a delete
  also waits until no command of the app runs, since that one can still read the old
  runtime. Start is refused during an install (`StartRefusal.installing`), and at its end
  the model refreshes inline and asks the CLI again, because the path stays the same. The lock is closed and never
  unlocked, because an install that outlived the app still holds it. Pinned by
  `native/test_runtime_installer.sh` (by hand, about 30 s, a fake `uv`, no network),
  which also stops the installer before each change it makes to the disk, and by
  `testInstallerInTheModel`. Both use the fake `uv` in `Tests/FakeUV.swift`.
- **`SetupModel` is the setup flow, and it outlives its window.** `SetupWindow` is an
  AppKit window, because a SwiftUI `Window` scene opens at every launch before macOS 15. It
  opens by itself only for `StartRefusal.notInstalled`; `RecorderModel.neededInstall` maps
  each other refusal to its install, and the panel's button (`SetupAction`) opens it. A
  first install asks for a value only if its key is absent from `config.toml` (an empty
  value counts as set) and not decided by the environment; the Deepgram key field always
  shows for `deepgram`. A `config.toml` that the app cannot read or change
  (`ConfigStore.refusal`: the text and the folder, for the keys that this setup writes) stops
  the setup before its questions, or before the consent for what the user picked, since the install could not
  write it at the end. Answers stay in a `HoldSink` until the installer writes them, and
  the key and the models follow the install through Settings' own `SttChoicesModel`. A
  Whisper pick in Settings goes through `AddonSink` to `RecorderModel.runInstall`, which
  returns a refusal or nil for "it began", so never put `??` behind it. It replaces a
  question or failure that an earlier add-on or update left open, a pick of a service that
  needs no install drops one (`dropInstall`; a Retry would write the old pick over it), opening the
  window drops one that nothing needs any more (`isStale`), and while an install runs
  every service pick is refused, because the install writes its own service at the end. Such a pick waits
  for an answer: closing the window is a no (`windowClosed`), and a check of the Mac that
  ends after a cancel changes nothing (`attempt`). `neededInstall` looks past
  `StartRefusal.testing`, because the test's capturer outlives a Skip by up to 2 s. When a
  first install ends behind a closed window, the panel offers its last steps
  (`hasUnseenStep`). Pinned by the `testSetup…` tests
  and `testSettingsPickInstallsTheAddon` in `RecorderModelHarness.swift`.
- **AppKit never sizes a window from its SwiftUI content.** The setup window and the
  permission guide are hosted by `contentSizedHost` (`PanelChrome.swift`): the view reports
  its size and the window is resized on the next turn of the main queue. With
  `sizingOptions = [.preferredContentSize]` the window is resized inside a layout pass, and
  AppKit then throws now and then (macOS 27: 2 of about 40 launches). Host any new window
  the same way. Pinned by `testWindowsAreNotResizedInsideLayout`, which looks for such a
  resize, because the crash itself is too rare to test.
- **The permissions step runs the capturer, never the app's own capture.** The test
  takes a recording's own path to the audio, so `PermissionsModel` spawns `onoats-capturer --levels`
  (`LevelMode.swift`, outside the socket contract) as a `SessionProcess` child behind
  `spawnAdmission`. A refused system tap reads 0, so only heard sound proves that side. In
  that mode the signal handling comes before the microphone request, because a prompt
  blocks the calls after it, and the mode's hard exit (1.5 s) comes before the app's
  SIGKILL (2 s). Start is refused until the capturer is gone (`StartRefusal.testing`), and
  a recorder that appears ends the test (`noteRecorder`, from the poll, since a prompt stops
  the readings). The first line waits for a bound microphone (`waitUntilBound`), because
  `MicCapture.start()` goes on with paced silence, which reads as a microphone that hears
  nothing. One that starts after that wait goes from `failed` to levels, in both programs.
  The mode also ends when
  its parent does, because a force-quit app cannot stop it. The mode's limit before the first line (240 s) covers the longest microphone start and a
  prompt. The model forwards only `runningWillChange`: ten
  readings a second must not redraw the panel. Never test the real mode in a harness, since
  it raises prompts: `native/test_capturer_watchdog.sh` runs it with stub sides. A pass does
  not last: `openPermissions` asks again. The setup window owns the panel beside System
  Settings and closes it, because closing an AppKit window runs no SwiftUI `onDisappear`.
  Pinned by `testPermissionsStepStateSpace`, `testPermissionsInTheApp`,
  `testPermissionGuideClosesWithTheWindow` and `test_level_only_mode_contract`.
- **One mandatory release identity.** Staged installation and signed-app smoke
  consume the same immutable `ReleaseIdentity`: canonical bundle identifier,
  designated requirement, cdhash, app-tree hash, main-executable hash, canonical
  CLI path, CLI entrypoint hash, interpreter path/hash, and an independently
  verified clean CLI git identity. Smoke verifies the static identity
  before and after recording and uses Security.framework to verify the running
  app PID's designated requirement and cdhash. That dynamic check and recorder
  discovery are bound to the launched app's kernel birth tuple (read before and
  after), so a recycled app PID can never supply accepted evidence. The smoke invalidates any prior
  receipt before launch and atomically publishes an identity-digest receipt only
  after success and cleanup; staged installation requires that exact receipt
  before mutation. A static path/signature check is not dynamic running-code
  proof.
  `native/release_install.sh` runs identity, smoke and `install-staged` in one
  command and installs with `ONOATS_INSTALL_ROLLBACK_APPROVED=0`; its `pgrep`
  for a running Onoats is a courtesy, the smoke's `onoats.lock` is the gate.
  On a duplicate-registration refusal it unregisters the stale copies
  (LaunchServices only) and retries the install once. The refusal is free text,
  so each named path must be normalised, outside the staged bundle and the
  install destination, and either gone or an existing bundle with the Onoats
  bundle id (a bundle-shaped token it refuses is named on stderr with the
  reason); the install log is removed by the `cleanup` trap on every exit and a
  failed install exits with `make`'s own status (2 for any failed recipe), not
  a flat 1.
- **Smoke cleanup refreshes owned descendants.** The smoke snapshots verified
  descendants when recording starts and again immediately before cleanup, then
  unions exact process generations. The cleanup refresh runs only while the
  captured recorder generation is live (before and after the snapshot): an
  already-exited recorder — the normal post-Stop state — contributes nothing,
  and only a live recorder whose ancestry changed fails the smoke. This reaches helpers created during the
  interactive recording window without granting PGID-wide signal authority;
  every member still passes the captured kernel-birth and secondary-identity
  checks before TERM/KILL. A process found after a failed or timed-out `open`
  was not captured and is never signalled; `_quit_unproven_app` may only ask it
  to quit by exact app path (AppleScript, path as argv data), and only when
  `_recorder_idle_lease` proves no recorder is live: a shared `flock` on
  `onoats.lock` (regular leaf, no pid record) that is HELD until the app is gone,
  not probed and released, so a Start racing the quit is refused by the
  single-instance gate instead of being stopped. Any unprovable answer leaves the
  app running and reports it.
- **One installer transaction at a time.** `install_staged._installer_lock` takes
  an exclusive non-blocking `flock` on the install directory itself (no lock file,
  `O_CLOEXEC`) for the whole of `install` and `rollback`, cleanup included. Without
  it, two runs could interleave: one sees the other's committed app, reads that as
  a failed verification and swaps the old bundle back over a reported success. A
  second run fails at once with "already running". Pinned by
  `tests/test_release_meta.py`.
- **Rollback approval is one immutable read.** `approved-rollback.txt` is read
  through one bounded, no-follow, owner/mode-checked regular-file descriptor;
  the bytes, descriptor metadata, and final pathname identity must agree before
  any recorded archive or identity field is trusted.
- **Supported release runtimes are jointly gated.** Python 3.12 runs the full
  release suite and Python 3.13 runs the recorder contract lane; PyPI publication
  depends on both jobs.
- **macOS signal delivery has one accepted residual race.** Installed-smoke
  cleanup rechecks `proc_pidinfo` birth identity plus secondary evidence
  immediately before TERM/KILL, but userspace cannot make that check and signal
  delivery generation-atomic. Do not describe the check-to-signal race as
  eliminated.

## Reviewing a subprocess / process-boundary change

When a change spawns a child process (`create_subprocess_*` / `Popen` / `exec`)
or otherwise crosses an OS boundary, the general review lenses tend to stay on
the in-process logic and miss the boundary itself. The capturer supervisor's
three post-review findings (one `[high]` no-ship) all came from this blind spot —
the heavyweight gate stack passed; a single adversarial pass caught them. Run this
checklist explicitly for any new spawn:

- **Signals / session.** Does the child inherit the parent's controlling-terminal
  signals (Ctrl+C / SIGTERM via the foreground process group)? If it must not,
  spawn with `start_new_session=True`. (Without it, a graceful shutdown can be
  mis-read as the child dying — the capturer's `[high]` finding.)
- **Environment / secrets.** Never pass `dict(os.environ)` to a child. Build a
  deny-by-default allowlist (see `cli._CAPTURER_ENV_POLICY`) so STT/application
  secrets — and dylib-**injection** vars like `DYLD_INSERT_LIBRARIES` — never reach
  a child that does not need them.
- **Teardown reaches the whole group.** A session-leader child may spawn its own
  helpers; signal the **process group** (`os.killpg(os.getpgid(pid), …)`), not just
  the leader PID, on **both** the graceful and crash (leader-already-reaped) paths,
  so nothing outlives the session holding a resource (e.g. the audio device).
- **File descriptors.** Does the child inherit fds it should not (sockets, pipes,
  log handles)? Pass only what is intended.
- **Working dir + argv.** cwd is inherited; spawn via argv (no shell) so there is
  no shell-injection surface — but verify `argv[0]` resolves to a trusted path.
- **Failure is loud + bounded.** Spawn failure, child death, and a silent/hung
  child each yield a non-zero exit + a WARNING/ERROR log + a bounded wait (no
  hang) — see the fail-loud contract above.

Each item should map to a regression test that fails against the pre-fix code
(signal: spawn-kwarg + `rc`; env: a planted secret stripped from the child env;
teardown: a spawned child PID is gone after stop). The supervisor's tests in
`tests/test_socket_supervisor.py` are the worked example.

## STT self-healing (`launchctl kickstart`) invariants

`[stt].launchd_label` (absent by default) turns on self-healing: when the STT
server is unreachable, onoats asks `launchd` to start or restart the *managed*
job. A loaded job is kickstarted. An unloaded job may be bootstrapped only from
the matching `~/Library/LaunchAgents/<label>.plist`, after a bounded no-follow
read confirms a regular user-owned file, safe write permissions, and an exact
`Label`, with `RunAtLoad=true`. Bootstrap consumes a private snapshot of those validated bytes (a
`0400` file in a fresh `0700` `mkdtemp` directory, removed afterwards), never the
mutable LaunchAgents pathname. It must be a real path: `launchctl bootstrap`
passes it to launchd, which opens it in its own process, so an inherited
`/dev/fd/N` fails with rc 5 (verified live on macOS).
Successful bootstrap is the launch request; do
not immediately kickstart the already-booting job. No port inference or
arbitrary plist path is allowed. These
invariants are load-bearing — breaking any of them silently degrades the
feature rather than failing a test you'd notice:

- **The kickstart cooldown is process-wide and label-keyed**, not
  per-`WebSocketSTTService`-instance. It lives in `src/onoats/stt/launchd.py`
  (no `runtime`/`status`/`dual` imports; it imports `onoats.config` and
  `onoats._event_loop`, so it is not a true leaf, see "Not leaves" under Leaf modules)
  so both the startup
  preflight (`runtime._preflight_stt_ws`) and the live reconnect path
  (`websocket_stt_service._ensure_connected`) stamp the *same* registry.
  `dual.py` builds two instances (mic + system) against one physical server,
  so a per-instance cooldown cannot cap total kickstarts. `launchd.try_kickstart`
  is the single owner of check-then-stamp-then-kickstart; the stamp lands with
  no `await` between check and stamp, which is what makes "two instances
  exhausting concurrently produce one kickstart" true.
- **Two status-`warning` branch-key schemes, deliberately.** The startup
  preflight recovery uses the shared `stt` branch (`status.stt_branch(None)`) —
  one probe of one shared server, before either instance exists, so it cannot
  clobber anything. Live-session recoveries are per-instance
  (`stt-mic`/`stt-system`, `status.stt_branch("mic")`) because the two
  instances recover independently and a shared key let one's clear erase the
  other's still-unconfirmed warning. `bot-single` has one instance and uses `stt`
  for both. Branch keys are owned by `status.py`, not `launchd.py`.
- **"Recovered" means a confirmed handshake, never `launchctl`'s exit code.**
  `kickstart_stt_server` returning `True` only means launchd accepted the
  restart request. `on_recovery(<message>)` fires only after a post-kickstart
  connect actually succeeds — and the claim expires after
  `KICKSTART_CONFIRM_WINDOW_SEC` (deliberately larger than the cooldown: the
  confirming reconnect is demand-driven and can burn the full ~15.5s backoff).
- **The cooldown resets only on a confirmed `transcript.*` event**, never on a
  bare successful connect and never on a timer. Because confirmation is
  per-instance while the cooldown is shared, the reset is token-scoped: the
  stamp drops only once *no* instance sharing the label is still
  exhausted-and-unconfirmed (`launchd.REGISTRY`'s unhealthy set, keyed by the
  typed `launchd.InstanceToken`). Otherwise mic confirming
  health would re-arm system to SIGKILL the server mic is using. An instance
  registers itself unhealthy on its **first failed connect attempt**, not at
  backoff exhaustion — registering only at exhaustion left a ~15.5s hole in
  which a sibling that had just started failing was invisible to the guard.
  The **preflight** path deliberately never registers: it has no lifecycle on
  which to clear a token, and is already gated by the cooldown itself.
- **Kickstart triggers on reachability failures only** (`TimeoutError` /
  `OSError`), on both paths. A protocol/auth failure (a 401 from a server that
  is demonstrably up) means the config is wrong; SIGKILLing a healthy server
  neither fixes it nor is harmless.
- **The cooldown registry is process-scoped, not cross-process.**
  `launchd.REGISTRY` is a single in-memory `KickstartRegistry` with no
  persistence — a crash-restart loop (menu bar / socket supervisor relaunching
  the recorder) starts each fresh `onoats bot` process with an EMPTY registry,
  so the `KICKSTART_COOLDOWN_SEC` cooldown caps kickstarts only *within* one process's lifetime, not
  across the relaunches that can follow a repeatedly-crashing session. This is
  accepted, not a gap to silently work around: if cross-process capping is
  ever needed, persist the stamp next to the status file in `data_dir` — don't
  add a second, undocumented scope to the in-memory registry.

Regression tests: `tests/test_stt_launchd.py`, `tests/test_runtime_preflight.py`,
`tests/test_websocket_stt_reconnect.py`.

## Them-channel diarization invariants

`[stt].diarization` / `ONOATS_DIARIZATION` (default **off**) labels `them`
utterances `S1..` live. Pipeline: `DiarizationFeeder` immediately before
`system_stt` -> a stamped STT service (stamps VAD spans) -> `SourceTagger` ->
`DiarizationLabeler`, system arm only. The stamped services are
`WebSocketSTTService`, `RecorderWhisperSTTServiceMLX` and
`RecorderDeepgramSegmentedSTTService`. Load-bearing invariants:

- **Off means absent.** Flag off: `mlx_audio` is never imported (it is in
  `_FORBIDDEN` in `tests/test_onoats_imports.py`; the processors import it only
  on the worker thread via `load_mlx_diarizer`), no feeder/labeler is wired, no
  attribute reaches a frame, and utterance JSONL/render are unchanged (the
  always-written `session_meta` header then carries `run_id` only, no
  `diarization` or `diarization_idle_remint_sec` key).
- **The worker thread owns the model and the coverage writes.** One daemon
  thread (`diar-worker`; bounded join in the feeder's `cleanup()`, never on
  the frame path) does the load, `set_streaming_config("low")`, every
  `feed()`, the final flush, and is the **sole coverage writer** to
  `DiarizationTimeline` (`record`, `record_gap`, `set_slot_count`,
  `mark_flushed`); the loop only reads. `mark_degraded` is the one idempotent,
  thread-safe flag either side may set (worker failures; the feeder's start
  failure / bounded join in `cleanup()`; the labeler's stall guard and
  fail-open). Don't add a loop-side coverage write or a cross-thread model call.
- **Whisper and the diarizer use MLX at the same time, so the `mlx` floor is a
  safety rule.** The Whisper lock does not cover the diarizer
  (`docs/decisions/20261223-lock-only-the-whisper-decode.md`). Up to mlx 0.32.0, two
  threads that use a new Metal kernel together can hang or crash the process
  (ml-explore/mlx#4043). `mlx-whisper` and `mlx-audio` allow those releases, so the
  `macos` and `diarization` extras each say `mlx>=0.32.1`; keep both. `uv.lock` holds
  0.32.5, the newest release with macOS 14 wheels. Before you lock another `mlx`,
  repeat the 30-minute test in that decision. Pinned by `tests/test_mlx_threads.py`.
- **Fail open: never lose a transcript.** A runtime diarizer failure
  (loader/`feed()` raising, consecutive over-budget windows, a hung `feed()`)
  degrades with exactly one WARNING and never a fatal `ErrorFrame`; `them`
  transcription keeps flowing unlabelled. The labeler parks stamped
  `TranscriptionFrame`s in an ordered pending deque (released head-first by its
  own task, never blocking `process_frame`) for at most `HOLD_SEC` each, with a
  stall guard that degrades after consecutive no-progress windows; a frame stays in the held state
  until its own push returns, and fail-open / `cleanup()` release every held
  frame FIFO via `_push_labelled` (labelled if not degraded, else
  unlabelled). `EndFrame` flush-waits (bounded), `CancelFrame` releases
  immediately. Accepted gaps are in the Review Checklist below.
- **`label_for` policy** (`diarization_timeline.py`, pinned by
  `tests/test_diarization_timeline.py`): unlabelled below
  `MIN_COVERAGE_FRACTION` recorded coverage (GAP/evicted rows don't count) or
  if any covered row has activity in an unmappable (beyond-`num_speakers`) slot; 2+ slots active for
  `>= OVERLAP_MIN_FRACTION` => overlap (top two by score); otherwise the
  top-scored slot, and **`DOMINANT_MARGIN` over the runner-up is required
  whenever the top slot is not the sole `OVERLAP_MIN_FRACTION` candidate**
  (not merely when there is no candidate). A top slot that is the sole
  candidate is labelled with no margin check. The segment's audio begins up to 1 s
  before that window, so a label is withdrawn (`other_speaker_before`) when speakers
  it does not name, an unmappable slot included, were active in that earlier audio for
  the timeline's `other_speaker_sec` in total. Missing coverage there never costs a
  label. That limit is `[stt].diarization_other_speaker_sec`
  (`ONOATS_DIARIZATION_OTHER_SPEAKER_SEC` > the key >
  `ONOATS_DIARIZATION_OTHER_SPEAKER_SEC_DEFAULT` > `OTHER_BEFORE_MIN_SEC`, 0.1 s); above
  1 s it turns the rule off, because the count never exceeds the length of that audio. It goes from `RecorderSessionConfig` through `dual` to the
  timeline and is not in `session_meta`. The default comes from synthetic calls (numbers
  at the constant and in the plan's Findings); measure again before changing it.
- **An unlabelled line says why.** `label_for_reason` is the one owner of the policy
  above and returns `(label, why)`; `label_for` is its label half. The labeler logs
  `why` (counts and scores only, never transcript text) at DEBUG per line, with
  `caught_up` (coverage had reached the line's end) and `at_deadline`, and a session
  total at INFO in `cleanup()` (unlabelled, of them 1-2 words, labelled, per code).
  Change the policy there, not in a caller. A delivered line is counted once, after
  its push returned (a retried in-flight frame is one line), and every line that goes
  out without a label is counted: the policy's codes, plus the labeler's own
  `degraded`, `unstamped`, `closed` and `label_error`.
  Pinned by `tests/test_diarization_timeline.py` and `tests/test_diarization_labeler.py`.
- **The `me` branch is structurally untouched.** Nothing is inserted in
  `mic_arm`; `stamp_segment_samples` is only set on the system STT. Pinned by
  the me/them x flag x source matrix in `tests/test_dual_socket_source.py`.
- **One flag, two consumers.** `dual` derives a single `diarization_on` bool
  and passes it to both `stamp_segment_samples` (STT) and `diarization` (the
  pipeline builder), so stamping and the labeler can't disagree.
- **The stamp flag, not the config flag, picks the class.**
  `runtime._stt_service_class` is the one resolver, used by the preflight and by
  `_create_stt_service`. It imports only the chosen service's module. The flag
  changes the class only for Deepgram (streaming
  `RecorderDeepgramSTTService` without it, segmented
  `RecorderDeepgramSegmentedSTTService` with it), so the mic arm and
  `bot-single` keep their classes when diarization is on. Deepgram's own
  `diarize` setting stays off.
- **One mixin owns the spans.** `SegmentSpanMixin` (`stt/segment_spans.py`) is
  first in the bases of every stamped service and is the only owner of the span
  queue and the frame attribute names. A span is consumed when `run_stt` starts,
  whatever it yields or raises. It also stamps where the segment's audio begins:
  `PRE_SPEECH_SEC` (1 s) before the VAD start, but not before the last VAD stop, the
  `StartFrame` or a mute change, where pipecat's buffer starts empty. A test compares
  that with the audio pipecat hands over, because the 1 s is private to pipecat. The STT's
  `_span_queue` is an ordered queue with one entry per VAD-stop, appended
  **before** delegating VAD-stop to `super()` and popped at the head of
  `run_stt` (1.9+ queue segments and
  ONE task awaits `run_stt` for each in order (1.17 queues `(audio, number)`
  and that task awaits `_push_segment_frames`, the sole `run_stt` site) - so segments reach
  `run_stt` in VAD-stop order; `runtime._preflight_diarization` refuses any
  pipecat for which `diarization_timeline.segmented_stt_orders_spans` cannot
  see that shape, or the inline one of pipecat below 1.9, which the floor makes
  unreachable - for the queue shape that means one plain
  `asyncio.Queue()` built in `__init__`, one handler task created by `start`,
  that handler as the queue's only reader, one unconditional segment `put`
  per VAD stop (only the `not self.is_usable` drop, which the STT mirrors,
  and pipecat 1.18's `if not segment: self._segment_count -= 1; return`, whose
  span the STT undoes by seeing that decrement, may exit early; any other
  `put` is the `None` sentinel), the reader one
  sentinel-ended loop of one exact shape whose `try` starts with the hand-off
  and whose other statements are inert in its own frame, and one `run_stt`
  reference in the whole class, in the reader or in the helper only the reader
  references); the
  feeder and the STT
  each count samples with `SampleCounter`, and the feeder's `start_sample` is
  the worker's position authority. Pinned by
  `tests/test_segment_spans.py`, `tests/test_websocket_stt_stamping.py` (span
  queue) and `tests/test_diarization_timeline.py` (the
  `segmented_stt_orders_spans` probe and its fail-closed cases).
- **The order check is per class too.** `segmented_stt_orders_spans(cls)` also
  requires `SegmentSpanMixin` ahead of `SegmentedSTTService` in `cls`'s MRO, and
  that no class ahead of it redefines or names pipecat's segment path or reaches
  `run_stt` except as `super().run_stt`. Only the mixin may use its own names. The
  check reads them from the mixin (`_span_names`: all it defines or sets on `self`),
  so a new one is reserved at once; do not keep a list. In the mixin, use `self` only
  as `self.name` or `getattr(self, ...)`, and give it no base class, or the check
  cannot tell the names and refuses every service. Other classes may call
  `_SPAN_CALLS` and nothing else of the mixin's. Each span is taken once: a
  `run_stt` override ahead of the mixin has exactly one `super().run_stt` or one
  `_take_segment_span`, and no other class takes one. A service that gives up its
  queued segments calls `_drop_pending_spans`, which also ends the stamping.
  Unreadable source is False. Pinned by `tests/test_diarization_timeline.py`
  (name x use x position, takes x delegates x position).
- **The diarized Deepgram arm sends one request per segment.**
  `RecorderDeepgramSegmentedSTTService` (`stt/deepgram_stamped.py`) owns its
  `aiohttp.ClientSession` and closes it only after the parent stop has drained
  the queued segments (in a `finally`; `cancel()` and `cleanup()` close it too).
  Each request opens a new connection (`force_close`), because Deepgram closes an
  idle one after about 5 s. Each segment has its own limit, 10 s plus a quarter of
  its length. At Stop all unanswered requests share `stop_drain_sec`
  (`SHUTDOWN_DRAIN_TIMEOUT_SEC`, 8 s by default), because the recorder's cancel
  waits behind the unfinished stop; the class logs how many segments were not
  transcribed. A force exit ends them at once, during the drain or after it timed out:
  `stop_pipeline_for_shutdown` calls `end_requests_now` (`on_force`, passed by `dual`),
  and the pipeline then ends in its normal order, so the lines that were answered are
  written. A force exit skips the final save, so a line whose write failed stays lost.
  No other service has that call. A request never bypasses a proxy that is set. "Set"
  is Python's rule (`urllib`'s `getproxies`), which the live stream follows too: the
  proxy variables, and the macOS settings only if there are none, not even `no_proxy`.
  An automatic proxy configuration in macOS (PAC file, auto-discovery) is not in what
  `getproxies` returns, so neither stream sees it and the audio goes direct. The same
  holds for a proxy that is set only for `http://` addresses (`http_proxy`, or "Web
  proxy (HTTP)" in macOS), because Deepgram's are `https://`.
  `deepgram_proxy.env_proxy` is the one lookup, for the requests and for the refusal in `runtime._preflight_diarization`:
  the order of `websockets`' `get_proxy` (wss, socks, https), then `all_proxy`, which
  the live stream does not read. An HTTP proxy goes before a SOCKS one, which aiohttp
  cannot use. With only SOCKS left, Start is refused, and during a recording the
  request is not sent and the line is lost. When one of those is set, only `no_proxy`
  or a macOS exception means direct. The first proxy that is not SOCKS must be
  `http://` or `https://` with a host name, as yarl (aiohttp's own parser) reads it.
  Any other value is refused the same way, with fixed text that never holds the value,
  and the next proxy is not
  tried; the live stream does not try it either. The rule is only in `deepgram_proxy.env_proxy`; do
  not add a second check beside it. aiohttp has none: it takes `http://` for no proxy
  and goes direct, and it sends the password unencrypted to a proxy with a scheme it
  does not know, such as `htttps://`. onoats allows `websockets` versions that keep `get_proxy` elsewhere or lack
  it, so a test compares the two lookups instead of one calling the other. Do not use
  aiohttp's `trust_env`, which also reads `~/.netrc` (an entry there fails every
  request) and ignores an `https://` proxy.
  `_EnvProxySession.request` is the one way to the session: it adds the proxy and
  forbids redirects, because a 307 would send the audio to another host. Do not add
  a general `__getattr__` to it. A request that fails on the way through a proxy
  gets fixed text (`_proxy_failure`), because aiohttp's errors quote the proxy URL
  with the password spelled as yarl writes it, which the log mask does not know;
  it never counts as Deepgram refusing the key and is never sent directly instead.
  No error leaves `_transcribe` with the request's headers, which hold the API key:
  `_without_request` rebuilds aiohttp's error and drops the traceback and the chained
  errors, and the raise is outside the `except`, where Python would chain them again.
  A failed request loses that line only (RECOVERING, with its own text for no
  credit), and a segment that is answered clears the warning; only a permanent
  category is FAILED. A segment that the Stop limit cut off, sent or not, is counted
  in the log line and reports nothing (`_CutOffByStop`): the stopped record would
  keep a warning, and it says nothing about Deepgram. Every other outcome is
  reported during Stop too. The time limits and that fixed text live in an override of
  pipecat's private `_transcribe`, so the module raises `UnsupportedPipecatError` at
  import if pipecat's `run_stt` does not call it, and the preflight shows that text.
  Pinned by `tests/test_deepgram_stamping.py`.
- **An STT warning that could not be written is tried again until it is.**
  `_branch_writer` in `runtime._create_stt_service` owns this for every service. A
  warning, or its clearing, counts as written only when `set_warning_branch` returned
  a path. Otherwise a timer tries again every `STATUS_RETRY_SEC`, one attempt a time,
  so it needs no further event (after a permanent refusal none comes). A newer text
  for the same branch replaces the one that waits; the two writers of a websocket
  service can share a branch, so the timers are kept per branch. A retry passes
  `own_running_only`, so it never writes into a stopped record or a successor's. It
  is a timer and not a task, so it holds up neither a stop nor the process. Segmented
  Deepgram and Whisper report every line, so `_report_changes` passes on a change
  only. Pinned by `tests/test_deepgram_stamping.py` (service x event sequence x write
  outcome x how the recording ends).
- **Shutdown closes the websocket only after the parent drain.**
  `WebSocketSTTService.stop()` awaits `super().stop()` first (on pipecat 1.9+
  that drains still-queued segments through `run_stt` over the still-open
  socket) and closes the session in a `finally`; a cancelled drain takes the
  hard-close path and re-raises. `cancel()` hard-closes first. Reordering the
  close ahead of the parent stop silently drops final transcripts on 1.9+.
  Pinned by `tests/test_websocket_stt_reconnect.py`
  (`test_stop_drains_the_parent_before_closing_the_websocket`,
  `test_stop_still_closes_gracefully_when_the_parent_stop_raises`,
  `test_stop_hard_closes_and_propagates_when_the_parent_drain_is_cancelled`).
- **Labels are never reused within a run.** `DiarizationTimeline` keeps, per
  model slot, a list of generations `(first active sample, number)` from one
  monotonic counter (`record`, worker thread; `label_for` only reads). A slot
  idle for more than `SLOT_IDLE_REMINT_SEC` (1200 s; override with
  `[stt].diarization_idle_remint_sec` or `ONOATS_DIARIZATION_IDLE_REMINT_SEC`)
  gets a new number on its next active frame, and a window's label uses the generation in force at the
  slot's last active frame in it, so numbers pass `S8` and the grammar is
  `^S[0-9]+$`. This errs toward splitting a speaker and cannot catch a swap while
  both speakers are active. Pinned by `tests/test_diarization_timeline.py`.
- **`session_meta` is line 1 of every file, `category` only on a lock.**
  `TranscriptBuffer` writes `{"type":"session_meta","run_id", "category"?,
  "diarization"?, "diarization_idle_remint_sec"?}` through
  `categories.session_meta_line`; never default
  `category` (the consumer reads any non-blank value as a hard classification
  lock). `run_id` is minted once per buffer (so stable across continuation
  files), `diarization` is `diarization_model.provenance()` and is configuration
  provenance only (a runtime degrade leaves it stale by design).
  `diarization_idle_remint_sec` is the effective re-mint window (config/env,
  else `SLOT_IDLE_REMINT_SEC`), written only when diarization is on; env
  precedence is `ONOATS_DIARIZATION_IDLE_REMINT_SEC` > `[stt]` key >
  `ONOATS_DIARIZATION_IDLE_REMINT_SEC_DEFAULT` > built-in.
  `diarization_timeline.effective_idle_remint_sec` is the one owner of that
  default (the timeline and the header both call it), header values go through
  `config.parse_idle_remint_sec`, and a window above 1e9 s is rejected. Never
  put a speaker list in it. Pinned by `tests/test_categories.py` (header shape) and
  `tests/test_dual_socket_source.py` (the value `dual` hands the buffer).
- **Persistence is canonical; display is render-time.** `speakers`/`overlap`
  are stored on the utterance (omitted when empty); the `Them (S1)` string is
  composed at render/live-terminal/UI-adapter time by
  `display_labels.compose_speaker_label` and never by `TranscriptBuffer` or
  persisted (`tests/test_speaker_labels.py`). The STT services publish neutral
  connection events; runtime/dual adapters translate them to UI telemetry.
- **Preflight is hoisted and non-downloading, and imports only the chosen
  service.** `runtime._preflight_diarization` runs right after
  `_acquire_instance_lock` in `onoats bot` (supervisor and `run_onoats_dual`),
  only when the flag is on. It checks pipecat's segment order, imports the chosen
  service's class (`_stt_service_class`) and checks that class, for Deepgram also
  that the proxy can be used (`deepgram_proxy.env_proxy`), then does
  `find_spec` for the extra plus a local HF-cache probe
  (`diarization_model.weights_cached`). It never imports `mlx_audio`, loads a
  model or uses the network. The Whisper import runs through
  `run_in_own_thread`, so a Stop can abandon it, and any failure of it gets the
  text of `_whisper_packages_missing`. A class that cannot be matched to its
  spans is refused by name, which includes the CPU
  `RecorderWhisperSTTService`. Failure is a fatal
  `DiarizationPreflightError` (rc=1) before any capture side effect. It runs once per
  Start: `run_onoats_dual` skips it when the supervisor passed its config. `bot-single` has no `them` arm, so it ignores the flag with one
  WARNING rather than failing.

- **The app turns speaker labels on only after the model is on disk.** Settings runs
  `onoats diarizer status --json` (one line, `{"schema":1,"repo_id":...,"cached":bool,"extra_installed":bool}`),
  and refuses, writing nothing, when `extra_installed` is false (an older CLI omits it,
  which reads as unknown); then `onoats diarizer download` if it is not cached (Cancel ends its process group),
  then the status again, and writes `[stt].diarization = "true"` only when that reads
  cached. A failed or cancelled download writes nothing. The app reads `1,true,yes,on`
  as true, the words `config.parse_diarization_value` takes. The diarizer commands are
  `onoats.diarizer_cmd`; `diarization_model.download()` is the one download, and
  `DOWNLOAD_HINT` names the command. Pinned by `tests/test_diarizer_model_command.py`,
  `tests/test_native_contract_parity.py` and the Swift `SttChoicesHarness`.

**Pipecat drift is watched by `.github/workflows/pipecat-drift.yml`.** CI and
`uv.lock` pin one pipecat, but users float to the newest release in range, and
`segmented_stt_orders_spans` fails closed on any shape it cannot read. The
workflow runs Monday and Thursday, on manual dispatch, and on PRs touching the
probe, `pyproject.toml`, `runtime.py`, `deepgram_service.py`,
`websocket_stt_service.py`, `whisper_mlx.py`, `whisper_model.py`, `whisper_service.py`,
`segment_spans.py`, `decode_reports.py`, `deepgram_stamped.py`, `recorder_vad.py` or
their tests (`test_stt_config_wiring.py` and `test_stt_start_check.py` for `runtime.py`,
`test_deepgram_reconnect.py`,
`test_bot_single_warnings.py` and `_deepgram.py` for `deepgram_service.py`,
`test_speech_open_at_stop.py` for `recorder_vad.py`, `test_whisper_model_command.py` for
`whisper_model.py`), and
on PRs touching the workflow itself:
`uv sync --dev --extra portaudio --upgrade-package pipecat-ai`, a named probe step for pipecat's class
and one for each stamped service class (no model is loaded), then the full
suite. A red run means pipecat refactored
something we depend on; extend the probe or adapter and keep it fail-closed.
It reports by failing the run only (no issue is opened), so check the Actions tab.

Regression tests: `tests/test_diarization_timeline.py`,
`tests/test_diarization_feeder.py`, `tests/test_diarization_labeler.py`,
`tests/test_diarization_model.py`, `tests/test_diarization_contract.py`
(local-only; hard-fails under `ONOATS_REQUIRE_DIARIZATION_CONTRACT=1`),
`tests/test_diarization_integration.py` (local-only, `-m diarization_integration`;
real model + real pipeline on a WAV named by `ONOATS_DIARIZATION_FIXTURE`, skips
when unset),
`tests/test_stt_ws_integration.py` (local-only, `-m stt_ws_integration`; real
`WebSocketSTTService` + Silero VAD against a live STT server on a WAV named by
`ONOATS_STT_FIXTURE`, skips when unset or the handshake fails),
`tests/test_segment_spans.py`, `tests/test_websocket_stt_stamping.py`,
`tests/test_whisper_stamping.py`, `tests/test_deepgram_stamping.py`,
`tests/test_speaker_labels.py`, `tests/test_runtime_preflight.py`,
`tests/test_dual_socket_source.py`.

## `onoats status --json` (public status surface)

`docs/status-json-contract.md` is the versioned (`v2`) contract for
`onoats status --json [--app-view]`; `src/onoats/status_json.py` is the source of
truth (`CONTRACT_KEYS`, `WARNING_BRANCH_KEYS`, `SCHEMA_VERSION`) and
`tests/test_status_json_contract_parity.py` fails CI if the page drifts. Rules that
are easy to break:

- **One JSON object, exit 0, errors inside it.** Non-zero only when no JSON can be
  produced. Every key is always present (`null`, never absent), except the children
  of an `object|null` key, present exactly when it is an object; additive-only within
  a version, anything else bumps `SCHEMA_VERSION` (independent of
  `STATUS_SCHEMA_VERSION`). If `build_status` itself raises, `cli._status_json`
  prints `status_json.failure_status` (built from `CONTRACT_KEYS`, so the keys
  cannot drift: arrays and dynamic `*` objects empty, fixed-key objects keep every
  child key with `null` values, children of an `object|null` key absent) with one
  `status_json` error, still exit 0.
- **The human `onoats status` path stays byte-identical.** `--json` is a branch
  taken before it; `--app-view` without `--json` is an argparse error.
- **`cli.main()` snapshots `os.environ` before `_apply_config_data_dir()`.** That
  snapshot is the only source of `data_root.cli.source`; without it a config-only
  `[storage].data_dir` would read as `env:ONOATS_DATA_DIR`. A well-formed
  `status --json` argv (`cli._is_status_json`) skips the apply altogether, so an
  unreadable, non-UTF-8 or FIFO config.toml, or an unknown `~user` in
  `XDG_CONFIG_HOME`, is reported in `errors` instead of a traceback or a hang.
- **Two data-root rules and two config-path rules are reported, never unified**
  (CLI vs Onoats.app). `data_root.cli` is always the CLI rule over the caller's own
  env, also under `--app-view`; `data_root.used` names the root the runtime blocks
  were read from.
  The app's config path follows `$XDG_CONFIG_HOME` over the app's own environment
  (`ConfigStore.configBase`, mirrored by `effective.app_config_path`), so under
  `--app-view` `config_path.app` and `data_root.app` are resolved from the probed
  launchctl environment, not from a fixed `~/.config`.
- **The package `.env` is a known unmodelled input** (recorder loads it at import,
  `resolve_effective` does not); the contract page says so.
- **Paths and sources are reported in one form.** Every reported path (config path,
  endpoint socket, data roots) goes through `effective.normalize_path` (absolute,
  lexical, `~` expanded), so `agree` and the `config:<path>` labels never see a raw
  relative `XDG_CONFIG_HOME` or socket. Under `--app-view` a value that
  `launchctl getenv` supplied is labelled `launchctl:<NAME>` by
  `status_json._launchctl_attribution` (from `AppViewProbe.sources`), never
  `env:<NAME>`. `render` stays ASCII-safe (a lone surrogate in a path must not
  stop the JSON from printing).
- **No heavy imports.** `import onoats.cli` and `import onoats.status_json` must not
  pull in pipecat, mlx, `stt_server` or `websockets`; `stt_server` loads lazily
  through `stt/endpoint.py` only when a websocket endpoint is resolved.
- **Secrets never print.** The endpoint URI and every warning message go through
  `_redact.display_uri`, a tcp host drops everything up to its last `@`
  (`status_json._display_host`), the app-view env contributes only key names, and
  `STT_WS_TOKEN` is not on the launchctl allowlist.
- `status.parse_warning_branches` is the public wrapper over the one warning-grammar
  parser (`_split_warning_entries`); do not add a second parser.

## Leaf modules

A recurring pattern in `src/onoats/`: two higher-level modules that must
neither import each other (`runtime.py`, the startup/preflight path, and
`stt/websocket_stt_service.py`, the live-session reconnect path) both need
the same small piece of logic. Rather than one importing it from the other
(inverting the dependency direction) or duplicating it, the logic moves into
a small **leaf module** — one that imports nothing from `onoats` but other
leaves — that both sides import from as a shared meeting point with no
cycle. Check a leaf module's own docstring before assuming its scope; this
list is a pointer, not the contract itself.

- `src/onoats/stt/endpoint.py` — STT websocket endpoint selection
  (`select_endpoint`, `layer_ws_env`, `endpoint_kind`) over a caller-supplied env,
  shared by `runtime` (`_ws_env` layers, `_resolve_stt_ws_target` selects) and
  the status report: `effective.resolve_effective` runs
  `layer_ws_env` + `select_endpoint`, and `status_json` uses only
  `endpoint_kind`, the `ORIGIN_*` constants and `DEFAULT_LEGACY_SOCKET`. No `onoats`
  imports; the legacy socket path and default host/port are parameters, and
  `stt_server` is imported lazily inside `select_endpoint`.
- `src/onoats/stt/deepgram_models.py` — Deepgram's published model names and each
  one's languages, shared by `config` (whose model a name is) and `runtime`. Also
  `pipecat_connects_to_deepgram()`, the one test for pipecat 1.19, shared by `runtime`
  and `deepgram_service`, and `UnsupportedPipecatError`, which `deepgram_stamped` raises
  and `runtime` shows.
- `src/onoats/stt/deepgram_proxy.py` — `env_proxy`, `InvalidProxy`, `OnlySocksProxy` and
  `API_URL`: the one rule for which proxy a request to Deepgram goes through, shared by
  `deepgram_stamped` (every diarized request), `runtime._preflight_diarization` (the
  refusal at Start) and `onoats deepgram-key` (the key check). Stdlib and `yarl` only, no
  pipecat and no aiohttp, so the key command never imports either. Do not add a second
  proxy check beside it. Pinned by `tests/test_deepgram_proxy.py`.
- `src/onoats/stt/connection_events.py` — `SttConnectionState`,
  `SttConnectionReason` and `SttConnectionEvent`, the connection health that
  `websocket_stt_service`, `deepgram_service` and `decode_reports` (Whisper and
  segmented Deepgram) report and `runtime._connection_event_adapter` turns into the
  panel's STT row. Separate so that the Deepgram path does not import
  `websocket_stt_service` and `stt_server`.
- `src/onoats/stt/segment_spans.py` — `SegmentSpanMixin`, the one owner of the
  segment-span queue and the frame attribute names, shared by the three stamped
  STT services and read by `DiarizationLabeler`. Its one `onoats` import is the
  leaf `diarization_timeline` (`SampleCounter`).
- `src/onoats/stt/decode_reports.py` — `ReportsDecodes`, the mixin that reports
  the outcome of each decode, shared by the Whisper services and the segmented
  Deepgram service so that neither imports the other's packages. Its one `onoats`
  import is the leaf `connection_events`.
- `src/onoats/_install_advice.py` — `install_advice(*extras, repair=False)`, the one text
  that says how to install onoats with an extra: the system PortAudio first where PyAudio
  needs it, the commands, and the rule to name every other extra too. `repair` is for a
  package that is there but does not load. Shared by `config.audio_devices`, `runtime`,
  `init` and `cli`.
- `src/onoats/_redact.py` — `safe_exc_text()`/`redact_uri()`, stripping
  `user:pass@` userinfo out of a third-party exception's `str()` (or a raw
  connect URI) before it reaches a log line or user-visible error message,
  plus `strip_query()` and `display_uri()` — the latter is the **single
  owner** of the redact-then-strip-query composition every whole-URI
  display site needs (`runtime._display_target`,
  `websocket_stt_service._endpoint_label`); do not open-code the two steps
  again, and note `safe_exc_text` composes the query strip itself.
  `one_line_error()` is the text of onoats's own errors in `stt/hf_hub.py`'s failure line.
  **Read its docstring before touching it**: the scanner has been rewritten
  or restructured in most review-gauntlet rounds to date, every tiered
  version leaked, and the generated
  sweep in `tests/test_redact.py` — not any hand-picked case list — is its
  specification. Its failure modes come in two directions: a credential
  *leak*, and a destructive *over-redaction* that removes the credential
  correctly but fabricates a hostname out of text later in the string. The
  sweep pins both.
- `src/onoats/stt/diarization_model.py` — the diarization model's repo id,
  weight-file tuple and non-downloading HF-cache probes (`weights_cached()`
  for `runtime`'s startup preflight, `cached_snapshot_dir()` for the
  feeder's loader), so both check the same files; `huggingface_hub` is
  imported lazily inside the functions, through the leaf `hf_hub`. Also `one_row_per_frame()`, the one
  frame-rate predicate (`output_subsampling_factor` exactly `int` 1 AND
  `processor_config.hop_length` exactly `int` 160 = `ROW_HOP_SAMPLES`, pinned
  equal to the timeline's `FRAME_SAMPLES`) shared by the worker's load-time
  guard and the release-time contract test.
- `src/onoats/stt/whisper_model.py` — which Whisper model the recorder loads:
  `MLX_REPO_IDS` (name to Hugging Face repo id, equal to pipecat's `MLXModel` values;
  a test pins each), `CPU_REPO_IDS` (faster-whisper's size names, pinned to its
  `_MODELS`) with `resolve_cpu_repo(name)`, `DEFAULT_MODEL`, `resolve_mlx_repo(name)` (an unknown name falls
  back to the default with `known=False`), `mlx_available()` / `mlx_installed()` and
  `mlx_required()` (Apple Silicon, where the recorder runs Whisper on MLX only).
  Shared by `runtime._whisper_model` and `onoats model`, so the command and the
  recorder cannot disagree on a name, and by `config`, whose `stt_model_owner` takes
  Whisper's names from the two tables. Stdlib only; the cache probe and the download
  stay in `whisper_download`.
- `src/onoats/stt/hf_hub.py` — `quiet_hub()` and `failure_text()`: what `onoats model`
  and `onoats diarizer` show of `huggingface_hub`, which is at most the type of its
  error. Its text can hold the value of any `HF_` setting, and it prints and logs such
  text itself, so both streams are held back around its import and the call. After Ctrl+C
  `quiet_hub()` holds them until a call that was left in its own thread has returned, so a
  command prints its stop line on the stderr it had before. `load_hub()`
  holds them back for the import only: the recorder's checks call it before each first use
  (`diarization_model`, `whisper_download`, `runtime._whisper_packages_missing`), because
  its own output must not be hidden. Never import `huggingface_hub` in the recorder
  without it, nor a package that needs it after `load_hub()` failed: the second import
  prints the setting. `remove_old_partials()`
  deletes what a killed download of one model left (`*.incomplete`, unchanged for an
  hour), before `onoats model download` and `onoats diarizer download` only. A test that
  runs either in-process must point `huggingface_hub.constants.HF_HUB_CACHE` at a
  temporary folder. Its `onoats` imports are the leaves
  `_event_loop` and `_redact`. Pinned by `tests/test_hf_hub_output.py`.
- `src/onoats/stt/whisper_download.py` — `model_folder()`: where the complete Whisper
  model is on this computer. `ensure_whisper_model()`: its download in a child process with a deny-by-default
  environment and its own process group, which ends itself if its parent dies without
  cleanup (SIGKILL). All downloads of a model share one hour. However one ends, `_end` kills the group
  first and reaps the child second: an exited child keeps its id, which is the group's,
  until it is reaped, so the signal reaches every helper and never a recycled group.
  That is why it is a plain `Popen`; asyncio's reaps by itself. The child reports on a
  pipe that no helper inherits. A CPU model without `tokenizer.json` is complete only
  if the tokenizer faster-whisper takes instead (`openai/whisper-tiny`, or `.en` for an
  `english_only` model) is in the cache. `_missing_tokenizer` is the one rule for which:
  the parent applies it once the model is here and has a second child download that
  repository only. A failed download is not looked at again: the check for a complete
  model does not cover the optional `preprocessor_config.json`, without which a
  large-v3 model loads but cannot transcribe. Its `onoats` imports are the leaves
  `_event_loop`, `hf_hub` and `whisper_model`.
- `src/onoats/stt/whisper_mlx.py` — `serialize_mlx_whisper()`, the one
  process-wide lock around `mlx_whisper.transcribe`. The recorder's mic and
  system services share one MLX model, and two decodes at once crash the
  process or corrupt every later transcript. The lock is held in the worker
  thread because cancelling `run_stt` does not stop its thread; do not replace
  it with an asyncio lock. It drops nothing: a decode waiting for its turn runs
  even after a forced or failed stop (see the Review Checklist). Pinned by
  `tests/test_whisper_mlx_serialized.py`.
- `src/onoats/stt/diarization_timeline.py` — the them-channel diarization
  correlation clock (`SampleCounter`), the thread-safe coverage ring
  (`DiarizationTimeline`; the worker is its sole coverage writer) and the
  label policy (`label_for`), shared by the feeder/worker and the STT
  services without either importing the other. No `onoats` imports at import
  time; `_class_keeps_stamping_order` imports `segment_spans` inside the function.
- `src/onoats/_closing.py` — bounded, best-effort teardown of a
  `TranscriptionClient` (timeout + deadline cap + cancellation safety), so
  a hung server's closing handshake can never block a caller forever, plus
  `CancellationLedger` — the one implementation of the "attempt every step,
  remember a cancellation, re-raise it once" invariant, composed by
  `close_quietly`, by `_graceful_close` (which cannot use
  `close_quietly` for its whole sequence because it must join the reader
  task *between* the two closers), and by the socket supervisor's
  authoritative teardown `finally` through `run_to_completion` (a shielded
  step runner that returns each step's outcome; only a cancellation of the
  step itself propagates, never a caller cancellation that lands in the same
  turn the step finishes). Boundedness and "never raises" belong to
  `close_quietly` and the client closers only: the ledger adds no deadline
  (a step given to `attempt`/`run_to_completion` must be bounded by its caller)
  and `run_to_completion` propagates the step's own exception. Do not
  hand-roll another shield-and-remember loop.
- `src/onoats/_event_loop.py` — the one bounded loop teardown for direct recorder
  and supervisor process boundaries. Pending-task cancellation uses the caller's
  grace; each loop finalizer uses its own positive deadline so zero remains a
  valid immediate-cancel configuration. The first failed stage ends teardown with
  no further loop turns (see the recorder-control bullet above). Also
  `run_in_own_thread()`, for a blocking call a Stop may abandon: in the default executor
  it would outlast the finalizer budget and turn a clean Stop into rc 1. And
  `exit_code_of()`, which ends the process despite such a call. And
  `run_command_coroutine()`, which `onoats model download` and `onoats diarizer download`
  use instead of `asyncio.run`: it handles SIGINT itself, because an interrupt while
  asyncio builds its loop or task, or closes the loop, would add a warning or a traceback
  to the one stop line. Once an interrupt is noted it always raises KeyboardInterrupt,
  and Python's own handler is back whenever control leaves it. Pinned by
  `tests/test_ctrl_c_before_coroutine_starts.py`.
- `src/onoats/ui_telemetry.py` — the stdlib-only, display-only live snapshot
  contract and its in-memory state/publisher. Telemetry is fail-open: producer,
  persistence, and cleanup failures may degrade the menu-bar panel but must not
  affect capture, STT, transcript persistence, or shutdown. Exactly one bounded
  publisher task coalesces immutable snapshots into one dedicated daemon I/O
  worker for a run; callbacks update memory only. Filesystem writes and cleanup
  never execute on the recorder event loop, and shutdown never joins a stalled
  I/O thread. The one-slot queue prevents an update backlog. Recorder entrypoints
  inject the neutral `_atomic_fs` no-replace operations; this leaf must not import
  any `onoats` module or grow a second syscall implementation.
  Audio levels must be finite and inside `[0.0, 1.0]`; invalid values are rejected
  without advancing the branch observation time, never clamped.
- `src/onoats_contracts/` — a separate, stdlib-only top-level package (shipped
  in the wheel next to `onoats`) holding schema constants shared across process
  boundaries. Today it is `ui_telemetry.py`: schema version, snapshot/audio
  expiry, level bounds, transcript run-id pattern. `onoats.ui_telemetry` imports
  only it (keeping that leaf free of `onoats` imports), and
  `native/installed_recording_smoke.py` loads the same file by checkout path.
  It must never import `onoats` or any third-party module; Swift mirrors are
  pinned by `tests/test_native_contract_parity.py`.

Not leaves, despite living next to them: `src/onoats/effective.py` imports
`onoats.config` and evaluates it under a swapped `os.environ`; `src/onoats/app_view.py`
imports `onoats.effective`; `src/onoats/status_json.py` imports both plus `status`.
All three are CLI-only (the env swap is process-wide) and must never be imported by
the recorder path. `src/onoats/stt/launchd.py` — `kickstart_stt_server()` (the
`launchctl kickstart` shellout) and the shared, process-wide, label-keyed kickstart
cooldown/health registry — plays the same meeting-point role for `runtime` and
`websocket_stt_service`, but imports `onoats.config` and `onoats._event_loop` (and no
`runtime`/`status`/`dual`),
so it is not a true leaf either.

## Wire-format contract

`docs/audio-socket-contract.md` is the versioned (`v1`) capturer↔recorder
contract and the source of truth for framing/handshake/constants. **Extending the
wire format** means bumping `WIRE_VERSION` in `socket_audio.py` **and** the doc
together — `tests/test_audio_socket_contract_parity.py` fails CI if the doc's
constants table and the module drift.

## Review Checklist

Dismissed review findings (`won't-fix` / `analysis-error`) that future reviews
should NOT re-flag go here, one per line:

`- **[Category] disposition**: description (YYYY-MM-DD)`

- **[Architecture] won't-fix**: `dual._apply_recorder_args` (and `_parse_args`)
  keep their leading underscore despite being imported cross-module by `cli.py` —
  this matches the established in-repo convention for shared-but-internal helpers
  (`_parse_args`, `_build_socket_transports`); they are intentionally cross-module,
  not a public API. (2026-06-09)
- **[Architecture] won't-fix**: `max_buffered_bytes` is clamped to `max(1, …)`
  only inside `UnixSocketAudioInputTransport`, not at the `UnixSocketAudioTransport`
  facade — the inner clamp is the single point of use and mirrors how
  `max_buffered_frames` is handled (`Queue(maxsize=max(1, …))`); forwarding the
  raw value through the facade is intentional. (2026-06-09)
- **[Logic] analysis-error**: `nonce[:8]` in the handshake log assumes a `str` —
  unreachable: `parse_handshake` validates `nonce` is `str | None` and the log
  guards on truthiness, so a non-string nonce can never reach the slice. (2026-06-09)
- **[Architecture] won't-fix**: `native/spike/Info.plist` shares the production
  `CFBundleIdentifier` — intentional: Spike 3's entire purpose was validating
  TCC persistence on the PRODUCTION designated requirement (bundle id + cert),
  so a distinct spike identity would invalidate the spike evidence. The spike
  tree was deleted in Phase 6 of the 0.9→1.0 plan (preserved at the
  `spike-archive` tag). (2026-06-10; resolved 2026-06-11)
- **[Performance] won't-fix (scoped)**: the capturer IOProcs perform one bounded
  heap copy (`Data(bytes:count:)`, ~10 ms chunk) and take an `NSCondition` lock
  per callback (`MicCapture.enqueueChunk` / `SystemCapture.enqueueChunk`). A
  textbook RT path would use a pre-allocated lock-free ring buffer; we keep the
  copy+lock because (a) the worker holds the lock only for a queue pop —
  microsecond contention window, (b) the pattern is hardware-verified across
  the full Phase 4/5b smoke incl. hours-long real-call sessions with zero HAL
  starvation, and (c) a ring-buffer rewrite would invalidate that evidence and
  force a re-smoke for a latent, never-observed risk. What we DID fix
  (2026-06-10): the drop-path `logLine` that ran on the realtime thread —
  drops are now counted under the lock and reported from the worker thread.
  Revisit only if a real session ever logs HAL silence/dropouts. (2026-06-10)
- **[Logic] analysis-error**: `FrameChunker.append` back-extrapolating from the
  total `pending.count` "over-counts leftover samples" — the math is exact while
  capture is contiguous (leftovers are contiguous with the next buffer); only a
  frame straddling a capture gap inherits a bounded <20 ms skew, governed by the
  existing `lastEmittedEndNs` clamp. Comment added at the site. (2026-06-10)
- **[Architecture] won't-fix**: `onoats bot --source` sets `AUDIO_SOURCE` in
  `os.environ` rather than threading a parameter — deliberate: the env var is
  the pre-existing public contract (config.toml/env already select the source),
  the flag is a convenience alias onto that contract, and downstream re-parses
  argv independently (documented at the site). Threading a parameter would
  create a second, competing resolution path. (2026-06-11)
- **[Security] won't-fix**: `make_cert.sh` passes the p12 transport password on
  `security import -P` argv — `security import` has no file/stdin password
  option. Residual is a one-shot random secret guarding a file that lives
  seconds inside a 0700 tmpdir; documented at the site. (2026-06-11)
- **[Architecture] won't-fix**: `LateBoundWriter` stays defined at file scope in
  `main.swift` rather than moving to `Support.swift` — it is private plumbing of
  main.swift's startup reorder (preflight-before-sockets), used nowhere else,
  and the Swift sources just passed the full Phase 7 live smokes; relocating
  code in a file with no Swift test runner would invalidate that evidence for
  zero behavioural gain. (2026-06-11)
- **[Architecture] analysis-error**: `permission_event` "is not documented in
  the data-flow comment near `device_state`" — it is: the comment block at the
  declaration site in `_supervise_socket_session` (directly under the
  `device_state` comment) documents who sets it and who reads it. (2026-06-11)
- **[Architecture] won't-fix**: the `auto`→`None` STT-language mapping lives in
  `runtime._resolve_stt_language`, not in `OnoatsConfig.stt_language` —
  deliberate: the property stays a plain `str` for parity with `stt_model`,
  its docstring states the runtime does the mapping, and `_create_stt_service`
  is the single consumer. Moving it would change the property's type contract
  (`str | None`) for no caller. (2026-06-12)
- **[Logic] won't-fix**: a continuation flush (SIGUSR1 / Ctrl+T) does not drain
  `DiarizationLabeler`'s held frames (<= `HOLD_SEC`), so a parked `them` line can
  land in the next session file. In-flight STT transcripts already cross a
  continuation flush the same way (decode latency exceeds the hold), each entry
  keeps its own `frame.timestamp`, and the plan accepts cross-arm arrival-order
  skew; coupling `_rotate_flush` to the labeler is not worth the plumbing.
  (2026-10-08)
- **[Testing] won't-fix**: `tests/test_diarization_contract.py` skips its
  weights-dependent checks when the model is not in the HF cache, even under
  `ONOATS_REQUIRE_DIARIZATION_CONTRACT=1`, so `release_check.sh` can report ok
  without them. Deliberate (owner decision): the cache is never a hard-fail and
  nothing in the test downloads; cache the weights on the release machine
  (`hf download mlx-community/Nemotron-3-Diarization`). (2026-10-08)
- **[Logic] won't-fix**: `DiarizationLabeler._fail_open` re-pushing the
  in-flight frame after a raising `push_frame` could in theory duplicate a
  transcript. pipecat's `push_frame` only enqueues into the next processor's
  queue (`__internal_push_frame` -> `self._next.queue_frame`), so downstream side
  effects cannot raise back into the pusher; plan Req 4 deliberately prefers
  at-least-once over losing a transcript. (2026-10-08)
- **[Architecture] won't-fix**: the module-level memo
  `config._warned_diarization_values` is deliberate process-wide dedupe (one warning
  per bad value across several `OnoatsConfig` instances). Tests reset it explicitly.
  (2026-10-08)
- **[Logic] won't-fix**: `DiarizationLabeler` assumes pipecat's `push_frame`
  neither suspends nor raises (it only enqueues into the next processor's
  queue). Reports that a transcript is lost when a push is blocked or raising
  while a CancelFrame/EndFrame, a pass-through drain or the already-covered
  fast path is in progress (e.g. the CancelFrame-cancelled process task
  dropping the frame it is pushing, or a terminal frame skipped because
  `_drain_all` raised) only reproduce with a test-only blocking/raising push;
  hardening them would restructure the held-frame bookkeeping for a path the
  framework does not take. Complements the `_fail_open` re-push entry above.
  (2026-10-08)
- **[Logic] won't-fix**: `segmented_stt_orders_spans()` inspects the stop handler
  and the queue methods but not `SegmentedSTTService.process_frame`, so a future
  pipecat that gates the stop-handler dispatch (e.g. on `_user_speaking`) would
  pass the probe and strand a span. Speculative: 1.3.0, 1.12.0 and 1.17.0
  dispatch unconditionally, and the probe fails closed on the shapes it can see.
  (2026-10-11)
- **[Architecture] won't-fix**: the `pipecat-ai>=1.19.0` floor applies to every
  user, although some of what needs it is Deepgram's or the managed runtime's
  alone. Deliberate and stated in the CHANGELOG: the recorder's Deepgram reporting
  and start check, the segmented Deepgram class and the managed runtime need it,
  and one floor is simpler than a per-service refusal on older versions. (2026-12-23)
- **[Security] won't-fix**: `jsonl.read_session_file` does not enforce the
  `^S[0-9]+$` grammar on `speakers`, so a hand-edited session file could inject
  markdown into a rendered label. onoats reads only files it wrote itself into
  its 0700 data dir; an attacker who can edit them can already edit the
  transcript text. (2026-10-11)
- **[Logic] won't-fix**: `DiarizationLabeler`'s stall guard reads "coverage did
  not advance" as "the diarizer is hung", but coverage also stalls when no audio
  reaches the feeder (capture hiccup, device re-bind). More than ~3 s of silence
  while two stamped frames are held degrades labels for the rest of the session
  although the diarizer is healthy. Accepted: the socket capturer's silence
  pacer keeps audio flowing, so it is unlikely, and fixing it means a design
  change to the fail-open contract (only count a stall when the feeder has audio
  queued or its counter has advanced). Transcription is never lost, only
  unlabelled. (2026-10-11)
- **[Logic] won't-fix**: stopping `onoats bot` while the diarizer model is still
  loading leaves the daemon worker thread behind after the feeder's bounded join
  (5 s). Tried to reproduce on 2026-10-11: five start-then-stop cycles with the
  stop sent 0.1-0.6 s after the pipeline was ready (inside the load window), all
  exit 0 in 3-4 s with no degraded WARNING, no traceback and no macOS crash
  report. Not reproducible, so left as is. (2026-10-11)
- **[Security] won't-fix**: the menu-bar app forwarding its full environment (incl. `PYTHONPATH`/`DYLD_*`) into the recorder (`RecorderModel.swift`) predates this branch, the recorder legitimately needs the user's environment (STT credentials), and env vars are trusted input in this threat model. (2026-11-06)
- **[Logic] won't-fix**: "loop finalizers are skipped after a surviving task" (round 5 accepted this and added finalizer-after-survivor; round 6 reversed it). The separate-budget rule keeps cancellation grace from consuming the finalizer budget when pending-task cancellation *succeeds*. Running a finalizer needs `run_until_complete`, which gives every abandoned task more turns (round 6 measured a zero-grace handler running and delaying `hard_exit` by 2 s), and the process `os._exit`s anyway. `_event_loop` ends teardown at the first failed stage; `tests/test_event_loop.py` pins it. (2026-11-06)
- **[Architecture] won't-fix**: the installed smoke's `ACTIVE_DIRNAME`/`STATUS_FILENAME`/`PID_FILENAME`/`PID_MARKER` stay local copies pinned by `tests/test_recording_integration.py`, not moved into `onoats_contracts`. That would not give one owner: the vendored, self-contained `onoats._vendor.pid` must keep its own `PID_FILENAME`/`PID_MARKER`, `onoats.status` owns `STATUS_FILENAME`, and Swift holds a parity-tested copy. An earlier round asked for the opposite. (2026-11-06)
- **[Architecture] won't-fix**: the panel's transcript-preview base label stays the fixed `Me`/`Them` table (`dual._publish_transcript`, `live_terminal._display_label`, `UiTelemetry.swift`) and does not merge `[speakers]` labels. `OnoatsConfig.speaker_labels()` is documented RENDER-ONLY (consumed by the transcript converter); every live surface — the terminal renderer and the panel's parity-pinned `Me`/`Them` meter rows — uses the canonical names, so the preview matches its row. Threading `[speakers]` into telemetry would add a field to `RecorderSessionConfig` and change a live-surface contract for a rendering preference. (2026-11-06)
- **[Architecture] won't-fix**: `SEMINAR_CATEGORY` stays in `onoats.ui_telemetry`, not `categories.py`. It is the Python parity anchor for the Swift `seminarCategory` literal (`tests/test_native_contract_parity.py` pins them equal; no production code in `src/` reads it), and the literal also appears in the `--category` argv and the telemetry `locked_category` field. `categories.py` knows only its default category (`uncategorized`) and deliberately no specific one: the CLI validates membership against the user's `[categories]` set, which is the only authority on whether `seminars` is configured. Moving the constant would not change any runtime behaviour. (2026-11-06)
- **[Architecture] won't-fix**: `ui_telemetry._cleanup_owned_snapshot` is not folded into `tests/test_quarantine_contract_parity.py` with the pid/control twins. It shares the one syscall seam (`_atomic_fs.rename_noreplace`, injected) but its policy differs on purpose: ownership is the snapshot's JSON `pid`/`start_epoch` re-read from the quarantined descriptor (not a pinned inode record), it is fail-open display cleanup (no no-replace primitive → leave the file), and an unlink failure restores the snapshot rather than retaining it. Forcing the twins' state space onto it would change a fail-open boundary late in the branch. (2026-11-06)
- **[Architecture] won't-fix**: the control-server bind + PID + running-status publication is not extracted into one helper shared by `__main__.py` and `dual.py`. Both sequences are pinned in order by `tests/test_status_file.py::test_recorder_entrypoints_publish_and_teardown_control_generation_in_order` and `__main__.py` points at dual.py's ordering contract; extracting late in the branch would invalidate that evidence. (2026-11-06)
- **[Logic] won't-fix**: a force exit can leave an admitted continuation rotation
  still running (`recorder_lifecycle._cancel_with_deadline` cancels it and waits only
  a bounded time). A coroutine may suppress cancellation, and joining it again would
  make the bounded shutdown unbounded; the contract is that the direct recorder and
  the socket supervisor then cross the final hard process boundary (`os._exit`), which
  ends the task. A rotation that outlives the cancel deadline is never an in-process
  state to repair. (2026-11-07)
- **[Logic] won't-fix**: `release_identity.run_bounded` does not kill a helper that
  detached (`setsid`, double fork) and outlived a leader that exited normally. The
  group kill runs only while the leader is unreaped, because a reaped group id can
  be recycled and signalling it would hit an unrelated process. The children it
  spawns (`codesign`, `ps`, `hdiutil`-style tools) do not detach; a leaked helper is
  the smaller failure than a signal to a recycled group. Documented in the
  function's docstring. (2026-11-07)
- **[Performance] won't-fix**: `just deps` reinstalls `site/node_modules` from the lockfile on every `preview`, `dry-run` and `deploy`. The clean `npm ci` is deliberate: `deploy` runs Wrangler from `node_modules` with Cloudflare credentials, so it must run exactly the locked graph, and a stamp that skips the install would trust whatever is already on disk. The cost is a few seconds per run. (2026-11-08)
- **[Testing] won't-fix**: `swift scripts/render_social_card.swift --check` byte-compares system-font AppKit output after `pngquant`, so it depends on the macOS and `pngquant` versions and does not run in CI. It is a maintainer command for regenerating the card; CI's `check_site.py` gates what can be checked portably (the card named by `og:image` exists, is 1200x630 and is the file the renderer writes). (2026-11-08)
- **[Security] won't-fix**: the example prompts' `--- BEGIN/END UNTRUSTED ... ---` fences are fixed lines, so transcript text that reproduces one can close a fence early. A static published template cannot carry a per-call random fence; `/prompts/` already says the fences are fixed and tells readers to use a random fence for each call in their own pipeline. (2026-11-08)
- **[Architecture] won't-fix**: the two `/prompts/` pipeline SVGs keep hard-coded hex colours and stay hand-maintained, by owner decision. A generator and `site.css` token classes were weighed and declined. The checks cover their `#fragment` link targets and the caption text, not the drawings: no check compares the two copies, so keeping them in step is by hand. (2026-11-13)
- **[Logic] won't-fix**: shapes of pipecat's `SegmentedSTTService` that only a deliberately hostile or obfuscated class could contain, and that `segmented_stt_orders_spans()` therefore does not try to refuse: a receiver alias (`service = self; service._push_segment_frames(...)`), `self` rebound in the helper prefix, a `yield` added after the helper loop, a property setter that schedules the helper, a decorator (retry, wrapper) on the reader or helper, a second reader started through `getattr(self, "_segment_task_handler")`, and an alias of `_segment_queue`. pipecat is a trusted dependency and the failure the probe guards is an ordinary upstream refactor (the 1.9 and 1.17 reader changes), so soundness against adversarial source is not the goal. Every review round of the 1.17 fix (rounds 1-2, 2026-11-24) turned up another shape of this kind, so chasing them is not converging; `.github/workflows/pipecat-drift.yml` is the guard against real drift. Add a shape to the probe when a real pipecat release produces it. (2026-11-24)
- **[Logic] won't-fix**: a comprehension target named like the helper's audio parameter (`[audio for audio in ...]`) after the helper loop makes the probe refuse an otherwise sound class. The binding walk is deliberately conservative: a false refusal blocks diarization loudly at startup, a false acceptance mislabels speakers silently. (2026-11-24)
- **[Architecture] won't-fix**: the order probe stays in `diarization_timeline.py` (about 40% of that module now) and keeps its detail in the probe docstrings and the Them-channel invariants above. Moving it to its own leaf module, or recording a design that keys spans by segment identity (pipecat 1.17 carries `_transcribing_segment`) in the plan, is a separate change; neither affects behaviour. (2026-11-24)
- **[Architecture] won't-fix**: `.github/workflows/pipecat-drift.yml` pins `actions/checkout` and `astral-sh/setup-uv` by tag, as `ci.yml` and `release.yml` do. The job has a read-only token, `persist-credentials: false` and no secrets, so SHA-pinning one workflow would only make it inconsistent with the others. (2026-11-24)
- **[Security] won't-fix**: `status._open_status_file` uses `os.O_NOFOLLOW`, which Windows lacks, so a symlinked status file is followed there. onoats is a macOS product (Windows control requests already fail closed), and the status file is display-only. (2026-12-15)
- **[Architecture] won't-fix**: `AppViewProbe.notes` is written but `status_json` reads only `sources` and the failure notes. It stays a diagnostic field pinned by `tests/test_app_view.py`. (2026-12-15)
- **[Architecture] won't-fix**: `status_json` redacts a URI again (`_display_uri`, `_display_host`, `_display_socket_path`) on top of `_redact.display_uri`. The extra layer is deliberate: it cuts at the last `@`, so an `@` inside a path is over-redacted rather than risk a leaked credential. Never edit `_redact.py` to fold the two together. (2026-12-15)
- **[Logic] won't-fix**: `status --json` does not model the package `.env` that the recorder loads at import, nor resolve a relative `[storage].data_dir` or `cliPath` against anything but the caller's cwd. Both are documented in `docs/status-json-contract.md`. (2026-12-15)
- **[Documentation] analysis-error**: the leaf entry's "share one MLX model" is right, because `mlx_whisper.transcribe.ModelHolder` keeps the model at class level. (2026-12-21)
- **[Logic] won't-fix**: an MLX Whisper decode waiting for the lock still runs after the recorder gave up (drain timeout, second Ctrl+C, cancellation or a fatal error), so such a stop can take longer. pipecat puts no time limit on it; one that outlasts the socket supervisor's 30 s drain grace or the event loop's executor deadline ends with rc=1. Dropping waiting decodes was built three ways and removed: each version missed a path or lost wanted speech, and the last one lost speech on an ordinary Stop whose backlog outlasted the 8 s drain, which pipecat otherwise transcribes and the final rotation saves. (2026-12-22)
- **[Logic] won't-fix**: Deepgram accepting each connection and then closing it (for example with code 1008) is retried for as long as the recording runs, never treated as a refusal. pipecat cannot tell it from a flaky server, and the owner chose to keep retrying; the warning stays up because ready needs a connection that lasts `SETTLE_SEC`. Only an error with a permanent category stops the retries. (2026-12-22)
- **[Logic] won't-fix**: a status file that cannot be written for the rest of a recording keeps its old warning. An STT warning is tried again every `STATUS_RETRY_SEC` and only the first failure is logged; nothing else can be done from here, and the panel's STT row comes from telemetry, not from this file. The same goes for a warning whose clearing failed to be written in the last `STATUS_RETRY_SEC` before a Stop: it stays in the stopped record, because a retry never writes into one. That needs a failed write at that moment, and before the retry existed one failed write already left the warning. The capturer's own mic and system warnings (`cli.py`) are written once, best-effort. (2026-12-22, updated 2026-12-24)
- **[Security] won't-fix**: `websockets` logs request headers, the Deepgram key included, when its stdlib logger is at DEBUG, outside the loguru mask. Nothing in onoats or pipecat's Deepgram path enables stdlib DEBUG logging. (2026-12-22)
- **[Logic] won't-fix**: a `Retry-After` that Deepgram sends as an HTTP date is ignored and the ordinary backoff (at most 10 s) applies. pipecat's `_retry_after` reads only a number of seconds, and overriding its parser would add another private name to keep in step. (2026-12-22)
- **[Logic] won't-fix**: a Start that fails after the segmented Deepgram service is built logs one "Unclosed client session" line, because nothing closes the session the class created. The process is exiting. (2026-12-23)
- **[Performance] won't-fix**: finished segments that wait while Deepgram is slow or does not answer (diarized `them` side) have no limit, by owner decision. Non-stop speech is about 115 MB an hour, and while Deepgram does not answer at all the backlog grows by about half of that (with 6 s segments), because each request ends at its own time limit. Any limit would drop speech that can still be transcribed once Deepgram recovers. (2026-12-24)
- **[Logic] won't-fix**: less than `OTHER_BEFORE_MIN_SEC` (0.1 s) of another speaker before a line leaves the line its label, so a very short word of theirs can stand under the wrong speaker. Owner decision: 0.1 s is the default and `[stt].diarization_other_speaker_sec` changes it. The default was measured (plan Findings, 2026-12-24) and is a trade-off: changing it needs new measurements, not a new review opinion. (2026-12-24)
- **[Security] won't-fix**: with any proxy variable set in the environment, even only `no_proxy`, the proxy in the macOS settings is not read, so diarized Deepgram can go straight to Deepgram. This is Python's own rule (`urllib.request.getproxies`), the live stream follows it too, and `docs/configuration.md` says so. (2026-12-24)
- **[Security] won't-fix**: an automatic proxy configuration in the macOS settings (a PAC file or auto-discovery) is not seen, by diarized Deepgram or by the live stream, so the audio goes straight to Deepgram. Owner decision: keep Python's rule (`urllib.request.getproxies`) so that both sides behave alike, and have the docs tell users to set `https_proxy`. (2026-12-24)
- **[Security] won't-fix**: with only `http_proxy` set, or in macOS only "Web proxy (HTTP)" and not "Secure web proxy (HTTPS)", diarized Deepgram and the live stream both go straight to Deepgram. That proxy is for `http://` addresses and Deepgram's are `https://`. Owner decision: keep Python's rule, and have `docs/configuration.md` tell users to set `https_proxy`. (2026-12-24)
- **[Documentation] won't-fix**: the "Deepgram stopped" warning keeps "or could not be reached". An HTTP proxy that answers 403 also ends the live stream's retries, because pipecat classes any 403 as permanent (checked with pipecat 1.19), and then Deepgram was never reached. (2026-12-24)
- **[Security] won't-fix**: if Deepgram's own error text repeats the API key, the text stays in `ErrorFrame.error` and `ErrorFrame.exception` inside the process. Nothing stores or shows it unmasked. onoats's class reads only the exception's category, pipecat logs the text and the log mask covers it (as it is and as `repr()` writes it), and pipecat's RTVI processor copies it into a transport message that no onoats pipeline has an output for. Look again if an `on_error` or `on_pipeline_error` handler, an error observer, tracing or an output transport is added. (2026-12-24)
- **[Logic] won't-fix**: after a `Finalize` that could not be sent, a Stop of the live Deepgram stream can wait although every request that was sent has its answer, because `request_finalize` counts the request before the send. The wait still ends at most 2 s after the last send that worked, and no words are lost. The first request on the next connection starts a new count. The owner accepted that a Stop soon after speech can wait up to 2 s when a request on that connection stays unanswered. Pinned by `tests/test_speech_open_at_stop.py`. (2026-12-24)
- **[Documentation] analysis-error**: "PyAudio has no prebuilt wheel for macOS or Linux" (`docs/installation.md`, the PortAudio decision record) is right: for 0.2.14, the locked version, PyPI lists Windows wheels and a source archive only. (2026-12-26)
- **[Logic] won't-fix**: `onoats model status --json` exits 1 with one line and no JSON when mlx-whisper is missing on Apple Silicon. The plan fixes the four keys, and the app reads output it cannot parse as unknown. (2026-12-26)
- **[Logic] won't-fix**: `onoats model` exits 1 on a `config.toml` it cannot read, although the recorder warns and uses the defaults. With a broken file it cannot know the chosen model, and would report or download the wrong one. (2026-12-26)
- **[Logic] won't-fix**: a `[storage]` that is not a table leaves no Start failure record when `ONOATS_DATA_DIR` is not set (a Start from a terminal). The broken setting is the one that names the folder, so there is no folder to write the record to. The terminal shows the reason, and the app always passes the folder. (2026-12-26)
- **[Logic] won't-fix**: the refusal of a section that is not a table is printed with a blank line before and after it. Every other Start refusal has the same shape. (2026-12-26)
- **[Logic] won't-fix**: the last line of `onoats init` can suggest `onoats bot` when `AUDIO_SOURCE` in a checkout's `src/.env` selects a source that cannot be opened, because `init` does not read that file and the recorder does. Owner decision: only a source checkout has the file, and `onoats bot` then refuses with a line that names what is missing. (2026-12-26)
- **[Logic] won't-fix**: `onoats diarizer` waits for a FIFO at `src/.env` whose writer never closes it, as `onoats model` and the recorder do. Password managers serve the file that way, and Ctrl+C ends the wait with one line. (2026-12-26)
- **[Logic] won't-fix**: a recording folder inside `runtime/<version>/venv` that was typed into `config.toml` by hand is deleted with that runtime. The folder pickers refuse such a folder, and the installer does not search a virtual environment for files that are not its own. (2026-12-28)
- **[Logic] analysis-error**: `make install-cli` for a tool that is installed already does create the command in `~/.local/bin`: `uv tool install` puts it in a new `UV_TOOL_BIN_DIR` also when nothing else changes (tried with uv 0.9.18). (2026-12-28)
- **[Logic] won't-fix**: a terminal recorder that starts from an old runtime in the moment between `prune`'s last look at the processes and the delete loses its files. Nothing can make the two one step, and that Start fails with an error. (2026-12-28)
- **[Logic] won't-fix**: `onoats model status` runs from the home folder and the recorder from the app's working directory, so a model folder beside the place where the app was started is not seen. An app that macOS starts runs in `/`; only the app's program started from a terminal differs, and that is not supported. (2026-12-28)
- **[Logic] won't-fix**: a `uv --version` that hangs outlives a force-quit of the app. The time limit is the app's. The process holds no lock and no file of the runtime, and the next install starts its own. (2026-12-28)
- **[Security] won't-fix**: a `cliPath` that is set while an install runs gets the Deepgram key at its end. The same user sets it, and Settings hands the key to the same path. (2026-12-28)
- **[Logic] won't-fix**: a second copy of Onoats.app can delete the old runtime, or publish a newer one, while the first copy starts a recording from it. The Start fails with a message or the next poll finds the new runtime. Two running copies of the app are not a supported setup, and the lock already keeps two installs apart. (2026-12-28)
- **[Logic] won't-fix**: a Settings write in the few milliseconds in which another copy of the app writes `config.toml` at the end of its install can be lost. Same reason as above. (2026-12-28)
- **[Logic] won't-fix**: `remove_old_partials` can delete the partial file of a download that is still alive after the Mac slept for more than an hour. The download fails with a message and the next one starts afresh. (2026-12-28)
- **[Logic] won't-fix**: an install that fails at its very last step, the rename of `current`, leaves the new service in `config.toml` although its add-on is not there. The settings are written first on purpose, so that a full disk fails before the switch. Start then names the missing add-on and offers its install, and a pick of the old service undoes the choice. (2026-12-28)
- **[Logic] won't-fix**: a power loss or SIGKILL during `release_install.sh` leaves `cliPath` at `~/.local/bin/onoats`. Only the maintainer runs it, that CLI works, and `defaults delete net.varunsingh.onoats cliPath` undoes it. (2026-12-28)
- **[Logic] won't-fix**: a service picked in Settings while the setup window waits at its install question is not in that install. Start then names the missing add-on and offers it. (2026-12-28)
- **[Logic] won't-fix**: an automatic restart downloads the Whisper model if, during one recording, the user switches to Whisper without its model, a later version check times out and capture then stalls. The timeout clears the model's answer. Three rare events in a row, and the panel shows the download with Cancel. (2026-12-28)
- **[Logic] won't-fix**: Start is offered while a first install still checks the Deepgram key. A click in those seconds fails with the recorder's missing-key message, and the next one works. (2026-12-28)
- **[Security] won't-fix**: a secret that the user pasted into a setting that is not for secrets can be shown, for example by `onoats status`, which prints the configured device names so that a stale one is noticed. Owner decision: onoats does not have to guard against a key pasted in the wrong place, so do not report a new place that shows one. The guards that exist stay, and a key in its own setting (`DEEPGRAM_API_KEY`, `STT_WS_TOKEN`, a proxy password) must still never be shown. (2026-12-27)
- **[Logic] won't-fix**: a device name with a line break is not remembered as the last used device. No known device has one, and the file, one name per line, would need another format. (2026-12-27)
- **[Logic] won't-fix**: a device that is connected or removed while `onoats init` waits for an answer can make a number that it saves another device's. That is so for any number, also after `init` has ended, and `init` says so. A device saved by name is not affected. (2026-12-27)
- **[Logic] won't-fix**: in `run_command_coroutine`, one Ctrl+C does not end an event-loop setup that hangs; a second one does. An interrupt raised inside asyncio's setup is what printed the extra warning or traceback, so the first is only noted there. The setup takes about 0.1 ms and nothing in it is known to hang. (2026-12-29)
- **[Logic] won't-fix**: `run_command_coroutine` lets the `ValueError` of `signal.signal` out if Python 3.12 takes a worker thread for the main one, which needs a raw `_thread` worker that imports `threading` first. Both download commands run in the main thread of the `onoats` command. (2026-12-29)
