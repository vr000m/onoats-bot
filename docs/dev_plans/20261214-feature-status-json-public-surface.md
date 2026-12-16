# Task: Public machine-readable status surface (`onoats status --json`) + heartbeat wiring + warning timestamps

**Status**: In Progress (PR 1, Phases 1-3, and PR 2, Phases 4-5, implemented and review-gauntlet reviewed)
**Component**: recorder, cli
**Plan format**: 2
**Assigned to**: Claude
**Priority**: Medium
**Branch**: feature/status-json-public-surface (PR 1); PR 2 on feature/status-stamps-heartbeat, stacked on PR 1
**Created**: 2026-12-14
**Completed**: YYYY-MM-DD (fill when done)
**Review Gates**: full

## Objective

Give the koda consumer a supported, backward-compatible way to learn what onoats
would use (config, data root, categories, STT endpoint, recorder liveness,
warning branches) without importing onoats private helpers, and fix two
status-file defects it hit: a dead heartbeat config key and warnings that cannot
be told apart from a stopped run. Ships as two PRs under this one plan.

## Context

Origin: a request from the koda-pipecat session (its plan
`docs/dev_plans/20261211-feature-koda-init.md`, PR B). koda today (a) runs a
subprocess with a hand-built launchd-like env to learn what Onoats.app sees,
(b) calls `onoats.runtime._ws_env` and `_resolve_stt_ws_target`, and (c) calls
`onoats.status._parse_warning_branches`. All three are private and fragile.
koda pins onoats by commit SHA (`direct_url` `commit_id`), so no PyPI release is
needed; when each PR lands we reply to the koda session with the SHA, flag
names and the JSON shape.

Decisions already taken with the owner (grill, 2026-12-14):

1. Heartbeat: wire `[tuning].audio_heartbeat_sec` / `ONOATS_AUDIO_HEARTBEAT_SEC`
   into the detector; `<= 0` keeps meaning "use the 120 s default". Making 0 mean
   "off" was rejected because `onoats init` has written `0.0` into every config,
   so it would silently disable the warning everywhere.
2. Stale warning: keep `warning` across a stop; add per-branch `warning_at` and
   `stopped_at` as additive status fields, no schema bump.
3. Two PRs: PR 1 `status --json [--app-view]` (Phases 1-3), PR 2 heartbeat +
   stamping (Phases 4-5). PR 2 is stacked on PR 1 (own branch
   `feature/status-stamps-heartbeat`, cut after PR 1 merges); in PR 1,
   `recorder.stopped_at` and every `warning_at` are `null` and documented so.
   Phase 4 has no hunks that conflict with PR 1 and may be cut as its own small PR earlier.
4. Config resolution under `--app-view`: no refactor of `OnoatsConfig`.
   `effective.py` imports `onoats.config` and runs it under a temporarily swapped,
   scrubbed `os.environ` (one context manager, restored in `finally`, CLI-only),
   with a table-driven parity test against `OnoatsConfig` under the real env.
5. Timestamps: float epoch seconds on disk (like every other time in the status
   record); `status --json` emits every timestamp as `{iso, epoch}`.
6. `[tuning].silence_timeout_sec` is also a dead config key (`dual.py:654` reads
   only bare `SILENCE_TIMEOUT_SEC`). Out of scope: recorded as an adjacent defect,
   its current behaviour (including the heartbeat clamp) pinned by a test, and
   koda is told.
7. Runtime blocks (`recorder`, `status_file`, `newest_session_file`, `warnings`)
   read the CLI-rule data root by default (`--data-dir` overrides) and the app-rule
   root under `--app-view`; `data_root.used` (`cli` or `app`) names it, and tests
   cover `agree=false` in both modes.
8. launchctl status vocabulary stays closed: `ok | skipped:<reason> |
   not-requested`. A per-key failure or an overall-deadline hit is
   `skipped:partial:<keys or deadline>` (values that were read are still used).
9. Round-2 mechanical rulings: the endpoint leaf raises and only `status_json`
   converts to `unresolved`; the heartbeat detector no longer reads env itself;
   the first terminal `stopped_at` wins; app-pinned keys are applied last in the
   app-view env.

Facts that shape the design (verified in the working tree, 2026-12-14):

- `onoats status` today is human text only (`cli.py:1692`, flag `--data-dir`).
  `main()` runs `_apply_config_data_dir()` before every command except `init`: it
  exports `ONOATS_DATA_DIR` from `[storage].data_dir` unless the env var is
  already set (`cli.py:40-55`). **CLI data-dir rule:** `ONOATS_DATA_DIR` env >
  config `[storage].data_dir` > `KODA_DATA_DIR` (deprecated, DeprecationWarning)
  > `$XDG_DATA_HOME/onoats` > `~/.local/share/onoats`
  (`_vendor/store.py:36-54`).
- **App rule** (`RecorderModel.resolveDataDir`, `RecorderModel.swift:168`):
  config `[storage].data_dir` (tilde-expanded) > `~/.local/share/onoats`. It
  ignores env, `XDG_DATA_HOME` and `KODA_DATA_DIR`, then exports its pinned value
  to the recorder as `ONOATS_DATA_DIR` (`RecorderModel.swift:476-479`). The app
  reads the fixed path `~/.config/onoats/config.toml` (`ConfigStore.swift:35`),
  ignoring `XDG_CONFIG_HOME`, whereas Python uses
  `$XDG_CONFIG_HOME/onoats/config.toml` (`config/__init__.py:175-181`).
- Onoats.app injects no env from its defaults domain: `UserDefaults` is used only
  for `cliPath` and the transcript-preview toggle. It forwards its own launchd
  environment plus `AUDIO_SOURCE`, `ONOATS_CAPTURER_BIN`, `ONOATS_DATA_DIR`.
- `launchctl getenv KEY` is per key and prints nothing (rc 0) when unset;
  `launchctl export` does not exist on this macOS. There is no way to list the
  launchd environment, so an app view must probe a fixed key allowlist.
  `launchctl` is not called with `getenv` anywhere today; `stt/launchd.py` calls it
  with an absolute path (`/bin/launchctl`, `:100`) and a deny-by-default env
  (`_kickstart_env`, `:152-168`).
- STT endpoint selection lives in `runtime._resolve_stt_ws_target`
  (`runtime.py:423`), layered over `stt_server.client.resolve_endpoint_from_env`
  (dependency `pipecat-local-stt-server>=0.6.0,<0.7`, `pyproject.toml:44`) plus the
  onoats default (`STT_WS_DEFAULT_SOCKET`, else a live legacy socket
  `~/Library/Caches/pipecat-stt/stt.sock`, else `127.0.0.1:9565`). `_ws_env(cfg)`
  (`runtime.py:556`) layers config `[stt]` ws_* over env.
- Status file: `STATUS_SCHEMA_VERSION = 2` (`status.py:101`); `read_status`
  returns `None` for any other schema (`status.py:260`), and the Swift reader
  rejects it too (`RecorderRecords.swift:44-45`); `tests/test_native_contract_parity.py`
  pins the version. `write_stopped` copies the prior record, so `warning` persists
  (`status.py:708`). `WARNING_ENTRY_DELIMITER = "; "`, `WARNING_FIELD_DELIMITER = ": "`.
- `DualSilenceDetector` is built at `dual.py:655` with no heartbeat threshold; it
  reads only the bare env `AUDIO_HEARTBEAT_SEC` and falls back to 120 s on any
  value `<= 0` (`dual_silence_detector.py:38-55`). `OnoatsConfig.audio_heartbeat_sec`
  (`config/__init__.py:569`, default `0.0` at `:200`) is consumed only by
  `init.py:487,959` (it round-trips the value). `AUDIO_HEARTBEAT_SEC` appears in no
  test and no doc.
- (Review round 1) `OnoatsConfig` reads `os.environ` directly in every property
  (`config/__init__.py:213,530,175`), and `_ws_env` starts from `dict(os.environ)`
  (`runtime.py:556`), so no resolver can take an env mapping today.
  `cfg.audio_heartbeat_sec` goes through `_tuning_float` (`:551-559`): an env `"0"`
  beats a positive config value and a non-numeric env value returns the default
  without consulting config. The recorder takes its config from the immutable
  `RecorderSessionConfig` (`runtime.py:78-97`), which has no heartbeat field.
- `main()` calls `_apply_config_data_dir()` (`cli.py:1890-1891`) before `_cmd_status`,
  so by then `ONOATS_DATA_DIR` is set from config and the original source is lost.
- `python -m onoats` is the single-input recorder (`__main__.py:517,543`), not the
  CLI; the CLI entry point is `onoats = "onoats.cli:main"` (`pyproject.toml:80-81`).
- Status writers: `write_running` carries warning branches forward (`status.py:363-408`)
  and the preflight `stt` warning arrives through `write_running(warning=...)`
  (`runtime.py:1592`, `:2514`); `running=False` records are written by
  `write_stopped` (`:708`), `write_prestart_failure` (`:746`) and
  `stamp_supervisor_failure` (`:826`); `write_prestart_waiting` (`:778-823`) writes a
  fresh record with a free-form note in `warning`; `read_status` builds
  `StatusRecord` from named keys only (`:265-298`). `test_status_record_fields_match_swift`
  (`tests/test_native_contract_parity.py:84-97`) requires Swift and Python record
  fields to match in order.
- Existing tests patch `runtime._LEGACY_STT_WS_SOCKET`
  (`tests/test_runtime_preflight.py:2663,2685,2696`); other callers of the endpoint
  defaults are `runtime.py:109`, `init.py:248-257`, `tests/test_recording_integration.py:2287`.
  Importing `stt_server.client` pulls in `stt_server.backend` and `websockets`.
- The app's home is `NSHomeDirectory()` (user database, not `$HOME`) and its config
  reader is a line parser for a TOML subset, not `tomllib` (`ConfigStore.swift:31-35,120-182`).
- `stt/launchd.py` imports `onoats.config`, so it is not a true leaf despite AGENTS.md.
- No existing code lists session files for an mtime. Layout:
  `<data_dir>/sessions/{pending,claimed,done,failed}/session_<YYYYmmdd_HHMMSS>_<id>.jsonl`;
  active files in `<data_dir>/.active/` (`_vendor/session_queue.py:42-70`).

## Requirements

PR 1 — `onoats status --json [--app-view]` (read-only):

- `onoats status --json` prints exactly one JSON object on stdout and nothing
  else; the human-text `onoats status` output stays byte-identical. `--app-view`
  requires `--json`.
- `--data-dir X` with `--json` overrides the CLI-rule data root; its source is
  `flag:--data-dir`. `data_root.app` is unaffected and `agree` is recomputed.
- Exit 0 with errors reported inside the JSON (recorder not running, config
  missing, STT unresolvable). Non-zero only when no JSON can be produced (bad
  args, crash).
- Stable keys; top-level `schema_version` (JSON contract version, independent of
  `STATUS_SCHEMA_VERSION`; starts at 1). Policy, written into the contract page:
  additive-only within a version (new keys may appear, existing keys never change
  meaning); any removal, rename or meaning change bumps the version. Keys are
  always present (a missing value is `null`, never an absent key). Every effective
  value is `{value, source}` where it has a source. Sources are named:
  `env:<NAME>`, `config:<path>[section.key]`, `default`, `app-default`,
  `launchctl:<NAME>`, `defaults:<domain>[key]`, `flag:--data-dir`,
  `env:KODA_DATA_DIR (legacy)`.
- Every timestamp in the output is `{iso: <ISO-8601 UTC>, epoch: <float seconds>}`
  (or `null`).
- Path comparison rule (used for every `agree` and documented for consumers):
  `~` expanded, made absolute and lexically normalised (`os.path.abspath`),
  symlinks NOT resolved. Reported `value`s are already in that form.
- The CLI data-root source is computed from the environment as it was BEFORE
  `main()` ran `_apply_config_data_dir()` (the pre-apply env is snapshotted in
  `main()`), so a config-only `[storage].data_dir` reports a `config:` source, not
  `env:ONOATS_DATA_DIR`.
- Fields:
  - `config_path`: `{app: {value, source}, recorder: {value, source}, agree: bool}`.
    App rule = fixed `~/.config/onoats/config.toml` with home from the user
    database (`pwd`), not `$HOME`. Recorder rule = the Python rule evaluated over
    the app-view env, so a launchctl `XDG_CONFIG_HOME` applies.
  - `data_root`: `{cli: {value, source}, app: {value, source}, agree: bool,
    used: "cli"|"app", legacy_env_used: bool}`. `used` names the root the runtime
    blocks below were read from: the CLI-rule root by default (`--data-dir`
    overrides it) and the app-rule root under `--app-view`. `legacy_env_used` is
    true when `KODA_DATA_DIR` decided the CLI value. The app value mirrors the app's line parser (literal
    `'...'` strings, empty `data_dir` treated as unset), with tests for each case.
  - `category_set`, `stt.service`: `{value, source}`; the source names the file or
    env that decided it (the recorder rule's file, so a consumer edits the right
    one). If config cannot be loaded, `stt.service.value` is the built-in default
    (`whisper`, source `default`) and the failure is listed in the top-level
    `errors` array (`[{where, reason}]`, always present); `stt.service.value` is
    never `null`.
  - `stt.endpoint`: one fixed key set `{kind, path, host, port, display_uri,
    source, reason}`, with `kind` one of `uds`, `tcp`, `uri`, `unresolved` and every
    field not applicable to that kind `null` (`display_uri` is redacted and
    query-stripped via `_redact.display_uri`; `reason` is free text, set only for
    `unresolved`). Resolved only when the effective `stt.service` is `websocket`
    (as the recorder does); otherwise `kind: unresolved, reason: "stt.service is
    <x>"`. A lone port (no host, socket or URI) is `kind: unresolved, reason:
    "incomplete endpoint: port without host"`. Plus `stt.legacy_socket_present`.
  - `recorder`: `running`, `pid` (identity-checked as in `_cmd_status`),
    `stopped_at` (`null` in PR 1).
  - `status_file`: `path`, `mtime`.
  - `newest_session_file`: `{value, reason}` where `value` is `{path, mtime,
    truncated}` or `null` and `reason` explains a `null` (empty queue, scan error).
    Scans the four
    queue subdirs `pending`, `claimed`, `done`, `failed` (not `.active/`) with a
    bounded entry count; `truncated: true` when the bound cut the scan.
  - `warnings`: `{branches: {<key>: {message, warning_at, known}}, unparsed: <str|null>}`.
    `unparsed` carries any `warning` text that is not branch grammar (for example
    the free-form `write_prestart_waiting` note), so a record with a warning never
    shows an empty `warnings`. `warning_at` is `null` until PR 2.
  - `onoats`: `version`; `commit_id` (`null`, never absent, for any install without
    a VCS `direct_url.json`).
  - `view`: `app_view: bool`, `env_keys` supplied, `launchctl` (`ok`,
    `skipped:<reason>` or `not-requested`; any per-key failure or deadline hit is
    `skipped:partial:<keys or deadline>`, with the values that were read still
    used), `shadowed` (launchctl values ignored because the app pins that key, i.e.
    `AUDIO_SOURCE` and `ONOATS_DATA_DIR`), `app_cli_path: {value, source}` (the CLI the app runs: the
    `cliPath` default in the app's defaults domain, else `~/.local/bin/onoats`).
    `launchctl getenv` reports the calling process's bootstrap domain, so run it
    from the GUI session; this is documented in the contract page.
- Warning branch keys are a documented closed set, pinned by a test against the
  producers: `mic` and `system` (capturer zero-run events only), and `stt`,
  `stt-mic`, `stt-system` (STT recovery, from `status.stt_branch`). `system` means
  capturer zero-run only and never matches `stt-system`; consumers must match keys
  exactly. An unknown key is reported as-is with `known: false`.
- Consumer guarantees pinned by the contract page and tests: `stt.service.value` is
  always present and is never derived from or affected by `stt.endpoint` (an
  unresolved endpoint, or its reason text, never removes or changes it; the reason
  string is free text and may change within a version). `view.launchctl` is present
  in every output: `ok` or `skipped:<reason>` under `--app-view`, and
  `not-requested` without it. Under `--app-view` a `skipped:*` value is the
  documented signal that the app-view values are unverified.
- The STT endpoint resolves with no network I/O and never fails the whole command:
  an `ImportError` or any resolver failure yields `{unresolved: "<redacted reason>"}`.
  No token or `user:pass@` userinfo appears in the output (use `_redact`).
- `--app-view` resolves every value as Onoats.app launched by launchd would see
  it. The env is built deny-by-default: start from an EMPTY mapping; copy only
  `HOME`, `USER`, `LOGNAME`, `TMPDIR` from the caller; set `PATH=/usr/bin:/bin`;
  then add values reported by `launchctl getenv` for a fixed allowlist of keys;
  then apply the keys the app pins last, as `RecorderModel.swift:476-479` does:
  `AUDIO_SOURCE=socket` and `ONOATS_DATA_DIR=<data_root.app.value>` (a launchctl
  value for either is reported in `view.shadowed`). Nothing else
  from the caller's env passes (this also covers `AUDIO_SOURCE`,
  `MIC_INPUT_DEVICE`, `SILENCE_TIMEOUT_SEC`, `STT_SERVICE` and every other name
  config reads, none of which match a prefix scrub). `KODA_DATA_DIR` is
  deliberately not on the allowlist: the app pins and passes `ONOATS_DATA_DIR`
  itself, so the legacy variable cannot affect the app. The app-rule values
  (`data_root.app`, `config_path.app`, `view.app_cli_path`) always follow the app's
  own rules regardless of flag; `--app-view` changes only the env the CLI and
  recorder rules are evaluated against.
- The app's `cliPath` is read with one bounded `/usr/bin/defaults read
  net.varunsingh.onoats cliPath` (bundle id from `native/onoats-menubar/Info.plist`);
  unset or failure means the app default with the failure reason recorded.
  `app_view.py` has its own small bounded runner and env builder and does not
  import `stt/launchd.py` (which imports `onoats.config`); a test pins that its env
  policy matches the intended allowlist.
- `effective.py` imports `onoats.config` and evaluates it under a swapped, scrubbed
  `os.environ` (restored in `finally`); it is not a stdlib-only leaf and is not
  labelled one. Every read (config properties, `_ws_env` layering, the endpoint
  resolution) happens inside the `with` block, and the context manager returns a
  plain resolved snapshot (values plus sources), never an `OnoatsConfig` or any
  object that reads env later; a test reads the snapshot after the block exits.
  The `launchctl` and `defaults` spawns run BEFORE the swap (it changes the
  process environment). The STT endpoint selection goes in the leaf
  `stt/endpoint.py` (no `onoats` imports; parameters, not module globals, for the
  legacy socket and default host/port) so `runtime` and `status_json` share one
  implementation. The leaf raises on invalid input (for example a non-numeric
  `STT_WS_PORT`, as `resolve_endpoint_from_env` does today); the recorder lets that
  propagate unchanged, and only `status_json` converts it to `kind: unresolved`.
- Importing `onoats.cli` and `onoats.status_json` must not import pipecat, mlx,
  `stt_server` or `websockets` (checked in `tests/test_onoats_imports.py`
  subprocess-style). `stt_server` is imported lazily, only when a websocket
  endpoint is resolved; running `status --json` may import it then.
- Docs: a contract page `docs/status-json-contract.md` (versioned) with a parity
  test pinning its key table to the module; AGENTS.md section; CHANGELOG
  entry (the `docs/configuration.md` `[tuning]` note belongs to Phase 4).

PR 2 — heartbeat and warning stamps (stacked on PR 1):

- Heartbeat threshold: one per-layer resolver, computed once per Start into a new
  `RecorderSessionConfig.heartbeat_sec` and passed to the detector. Layers, highest
  first: `ONOATS_AUDIO_HEARTBEAT_SEC`, legacy `AUDIO_HEARTBEAT_SEC`, config
  `[tuning].audio_heartbeat_sec`, built-in 120 s. A layer is used only if its value
  is numeric and `> 0`; otherwise it falls through to the next layer (so a `0`
  or non-numeric env value never beats a valid lower layer). Non-numeric values
  log one WARNING; `<= 0` falls through silently (0.0 is the shipped config value).
  This drops the old "must be positive" warning for a legacy `AUDIO_HEARTBEAT_SEC`
  of `<= 0`, deliberately. `cfg.audio_heartbeat_sec` / `_tuning_float` is not the
  resolver for the env layers. Document in AGENTS.md, `docs/configuration.md` and
  the config docstring that 0 does not disable the heartbeat.
- Non-finite values (`nan`, `inf`) count as non-numeric. `DualSilenceDetector`
  no longer reads env itself: `heartbeat_threshold=None` means the built-in 120 s
  with no env read (the resolver owns every layer; `dual.py` is the only
  constructor). The resolver runs in `RecorderSessionConfig.capture()`, which
  `__main__.py:161` (single-input recorder) also calls, so a bad env value logs its
  WARNING there too even though that recorder ignores it; accepted.
- The heartbeat clamp (threshold `>=` silence timeout -> half the timeout) is
  unchanged; the silence timeout is still read only from bare `SILENCE_TIMEOUT_SEC`
  (adjacent dead config key, out of scope); a test pins the current clamp behaviour.
- `StatusRecord` gains `warning_at: dict[str, float]` (epoch seconds per branch)
  and `stopped_at: float | None`. `STATUS_SCHEMA_VERSION` stays 2. `read_status`
  parses both keys explicitly (it builds the record from named keys, so every
  `replace()` read-modify-write would otherwise drop them); a record without them
  reads as empty/`None`.
- Stamping rules: `set_warning_branch` stamps `warning_at[branch]` when that
  branch's message is set or changes (an unchanged re-set keeps the original time)
  and drops it when the branch clears. `write_running(warning=...)` stamps the
  branches it sets and carries existing `warning_at` entries forward together with
  the branches it carries. `write_stopped` stamps `stopped_at` and leaves
  `warning` and `warning_at` untouched. `stamp_supervisor_failure` keeps an
  existing `stopped_at` (the first terminal stamp wins, matching the native
  first-terminal-event rule) and stamps only when absent. `write_prestart_failure`
  and `write_prestart_waiting` build fresh records: empty `warning_at`;
  `write_prestart_failure` stamps `stopped_at`, and the waiting note surfaces
  through `unparsed` with no time. "Unchanged" compares the sanitized message
  (`format_warning_branch` output, which rewrites `"; "`), in `set_warning_branch`
  and for a branch carried by `write_running`. A branch present in `warning` with
  no `warning_at` entry reports `warning_at: null`. `StatusRecord` is frozen but
  gains a mutable `dict` field, making it unhashable; nothing hashes it today.
- Swift: `RecorderRecords.swift` gains `warning_at: [String: Double]?` and
  `stopped_at: Double?`, in the same order as the Python fields
  (`test_status_record_fields_match_swift` pins it); the menu bar does not use them.
- Display boundary stays fail-open: stamping failures must not affect capture or
  shutdown (existing `set_warning_branch` best-effort contract).

Out of scope: `onoats config set-categories` (koda has its own editor); changing
`onoats init --categories` (it exists and replaces the category set, but
regenerates the whole `config.toml` from a template and drops unknown keys and
comments — documented in the contract page, not changed); changing the CLI
data-dir rule; making 0 disable the heartbeat; wiring `[tuning].silence_timeout_sec`.

## Review Focus

- **Process boundary (AGENTS.md checklist):** the new `launchctl getenv` spawn:
  absolute `/bin/launchctl`, argv only, deny-by-default env, bounded timeout per
  call and overall, no inherited fds, failure and a hung child degrade to "no
  launchctl value" with a recorded reason, never a hang or a crash.
- **Secrets:** `STT_WS_TOKEN` and URI userinfo must never be echoed. The launchctl
  allowlist must not include token keys; JSON passes through `_redact`.
- **Resolver parity:** endpoint selection is shared through the `stt/endpoint.py`
  leaf (parameters, not module globals, so the existing `runtime._LEGACY_STT_WS_SOCKET`
  monkeypatches keep working). Config resolution under `--app-view` is
  `OnoatsConfig` under a swapped env, pinned by a parity test; check the env swap
  cannot leak into the recorder path or another thread.
- **Two data-root rules** (CLI vs app) and two config-path rules (app fixed
  `~/.config/onoats/config.toml` vs the recorder's Python rule over launchd env),
  reported side by side and not unified. `agree` uses the documented rule
  (expanduser + abspath, symlinks not resolved). `category_set`/`stt` sources must
  name the file that decided them.
- **Schema stability:** no `STATUS_SCHEMA_VERSION` bump; verify the Swift reader
  and every Python reader tolerate the added keys, and that the warning grammar
  round-trip (`_is_well_formed_warning`) is unaffected.
- **Fail-open vs fail-loud:** `status --json` is a read-only report (errors in the
  JSON, exit 0); the recorder-side stamping is fail-open display. Neither may touch
  the fail-loud PID/control authority.
- **Heavy imports:** `import onoats.cli` and `onoats.status_json` must not import
  pipecat, mlx, `stt_server` or `websockets` (extend `tests/test_onoats_imports.py`).
- **Stamp coverage:** every writer of the status record (running, stopped, prestart
  failure/waiting, supervisor failure) either stamps or carries `warning_at` /
  `stopped_at`; none may silently drop them.
- Existing configs written by `onoats init` contain `audio_heartbeat_sec = 0.0`;
  PR 2 must leave their behaviour unchanged.

## Implementation Checklist

### Phase 1: Effective-value resolvers (PR 1)

**Impl files:** `src/onoats/effective.py, src/onoats/stt/endpoint.py, src/onoats/runtime.py, src/onoats/init.py`
**Test files:** `tests/test_effective.py, tests/test_stt_endpoint.py, tests/test_runtime_preflight.py`
**Test command:** `uv run pytest tests/test_effective.py tests/test_stt_endpoint.py tests/test_runtime_preflight.py -q`
**Goal:** Every reported value is computed by one owner, and the STT endpoint selection has exactly one implementation shared with the recorder, with recorder behaviour unchanged.

- New `onoats/stt/endpoint.py` leaf (no `onoats` imports): endpoint selection and default (explicit endpoint > `STT_WS_DEFAULT_SOCKET` > live legacy socket > `127.0.0.1:9565`) over a caller-supplied env; the legacy socket path and default host/port are parameters with module defaults. `runtime._resolve_stt_ws_target` calls it passing `runtime._LEGACY_STT_WS_SOCKET` at call time (so the monkeypatches at `tests/test_runtime_preflight.py:2663,2685,2696` keep working) and keeps its cleartext-token warning and token read. Callers `runtime.py:109`, `init.py:248-257` and `tests/test_recording_integration.py:2287` keep working (the last is covered by the full suite, not this phase's command). `stt_server` imported lazily; failure returns an unresolved result.
- New `onoats/effective.py` (imports `onoats.config`; not a leaf): context manager that runs `OnoatsConfig` under a swapped, scrubbed `os.environ` (restored in `finally`) and returns a plain resolved snapshot, with every read inside the block; pure helpers for the app-rule config path and data root (home from `pwd`; mirror of the Swift line parser for `[storage].data_dir`) and the CLI-rule data root from a pre-apply env snapshot.
- Table-driven parity tests over env x config x legacy-socket states: `category_set`, `stt_service`, `data_dir`, ws_* values and endpoint vs `OnoatsConfig` / `runtime` under the real env.
- Behaviour of the recorder must be unchanged (existing preflight tests stay green).

### Phase 2: App view and launchctl probe (PR 1)

**Impl files:** `src/onoats/app_view.py`
**Test files:** `tests/test_app_view.py`
**Test command:** `uv run pytest tests/test_app_view.py -q`
**Goal:** The app-view environment is built deny-by-default and the launchctl and defaults spawns satisfy the process-boundary checklist.

- Build the env from an empty mapping (rules in Requirements), applying the app-pinned keys last and recording shadowed launchctl values. `launchctl getenv KEY` per allowlisted key, run before any env swap; the allowlist is derived from an AST scan of `config/__init__.py` that recognises exactly these forms: the first argument of `_env_or` / `_env_or_with_source` / `_source_of`, the second argument of `_tuning_float`, `"NAME" in os.environ`, and `os.environ.get("NAME")` / `os.getenv("NAME")` with a literal (a variable argument at `config/__init__.py:575` is listed by hand); config keys such as `"audio_heartbeat_sec"` must not be picked up (the config module's env names, e.g. `ONOATS_DATA_DIR`, `ONOATS_CATEGORIES`, `ONOATS_AUDIO_HEARTBEAT_SEC`, `ONOATS_DIARIZATION*`, `ONOATS_SPEAKER_ME/THEM`, `STT_SERVICE`, `STT_MODEL`, `STT_LANGUAGE`, `STT_WS_*`, `STT_LAUNCHD_LABEL`, `MIC_INPUT_DEVICE`, `SYSTEM_INPUT_DEVICE`, `SILENCE_TIMEOUT_SEC`, `SEGMENT_HINT_THRESHOLD`) plus `STT_WS_DEFAULT_SOCKET`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, minus an explicit exclusion list (`STT_WS_TOKEN` and any API-key name, the per-Start supervisor keys `ONOATS_CAPTURER_*`, `ONOATS_MIC_SOCKET`, `ONOATS_SYSTEM_SOCKET`, and `KODA_DATA_DIR`). A test fails when a config env name is on neither list. One shared deadline; each call bounded; empty output means unset; a per-key failure or deadline hit yields `skipped:partial:<detail>`.
- `/usr/bin/defaults read net.varunsingh.onoats cliPath` through the same bounded runner (argv only).
- Own runner and env builder (no import of `stt/launchd.py`).
- Non-macOS or missing `/bin/launchctl` or `/usr/bin/defaults`: skip with a recorded reason, not an error.
- Regression tests for each checklist item (signals/session, env policy with a planted secret, fds, argv-only, timeout) using an injected runner.

### Phase 3: `status --json` command and contract (PR 1)

**Impl files:** `src/onoats/cli.py, src/onoats/status_json.py, src/onoats/status.py, docs/status-json-contract.md, AGENTS.md, CHANGELOG.md`
**Test files:** `tests/test_status_json.py, tests/test_status_json_contract_parity.py, tests/test_onoats_imports.py, tests/test_cli.py`
**Test command:** `uv run pytest tests/test_status_json.py tests/test_status_json_contract_parity.py tests/test_onoats_imports.py tests/test_cli.py -q`
**Validation cmd:** `uv run onoats status --json --app-view | python3 -c "import json,sys; d=json.load(sys.stdin); print(d['schema_version'], d['data_root'])"`
**Goal:** One JSON object, exit 0 with errors inside it, no heavy imports, human `onoats status` byte-identical.

- `main()` snapshots the env before `_apply_config_data_dir()`; `_cmd_status` gains `--json` and `--app-view` (the latter requires the former) and keeps the human path untouched. `status_json.py` assembles the object from Phases 1-2 plus `status.read_status` / `resolve_liveness` and a public wrapper `status.parse_warning_branches` over `_parse_warning_branches`.
- Runtime blocks read from `data_root.used` (CLI root by default, app root under `--app-view`); tests cover `agree=false` in both modes. Newest session file: bounded scan of the four queue subdirs with a `truncated` flag; an empty queue or failure reports `value: null` with a `reason`.
- Contract page and parity test (key table vs module constants). The page pins: the `schema_version` policy, the path-comparison rule, the timestamp shape, the closed warning-branch key set (test compares it to the producers: `cli` capturer events and `status.stt_branch`), `commit_id: null` for non-VCS installs, the `init --categories` replace semantics, the two data-root and two config-path rules, and the launchctl domain caveat.
- `recorder.stopped_at` and `warnings.*.warning_at` are rendered `null` in this PR.
- No heartbeat claim in the docs here: Phase 4 owns the `docs/configuration.md` `[tuning]` note, so the PR order does not matter. Update AGENTS.md (the new contract, leaf modules list) and CHANGELOG.

### Phase 4: Heartbeat wiring (PR 2; no hunks conflicting with PR 1, may ship alone)

**Impl files:** `src/onoats/processors/dual_silence_detector.py, src/onoats/dual.py, src/onoats/runtime.py, src/onoats/config/__init__.py, docs/configuration.md, AGENTS.md, CHANGELOG.md`
**Test files:** `tests/test_heartbeat_threshold.py, tests/test_dual_socket_source.py, tests/test_config.py`
**Test command:** `uv run pytest tests/test_heartbeat_threshold.py tests/test_dual_socket_source.py tests/test_config.py -q`
**Goal:** The config key stops being dead without changing behaviour for any existing install (config `0.0` still yields 120 s).

- One per-layer resolver (precedence in Requirements) feeding `RecorderSessionConfig.heartbeat_sec`, captured once per Start; `dual.py` passes it to `DualSilenceDetector`; the detector stops reading env (`None` means 120 s) and the bare `AUDIO_HEARTBEAT_SEC` becomes the legacy layer inside the resolver; `nan`/`inf` count as non-numeric.
- Tests (new `tests/test_heartbeat_threshold.py`): default 120 with config `0.0`; positive config takes effect; `ONOATS_AUDIO_HEARTBEAT_SEC` beats `AUDIO_HEARTBEAT_SEC` beats config; env `0`/non-numeric falls through to the next valid layer; one WARNING for non-numeric; clamp against the silence timeout unchanged; the value reaches the detector via the session config.
- Docs: `docs/configuration.md` `[tuning]` note; adjacent dead key `silence_timeout_sec` recorded.

### Phase 5: Warning and stop stamps (PR 2, stacked on PR 1)

**Impl files:** `src/onoats/status.py, native/onoats-menubar/Sources/RecorderRecords.swift, native/onoats-menubar/Tests/RecorderModelHarness.swift, docs/status-json-contract.md, src/onoats/status_json.py, AGENTS.md, CHANGELOG.md`
**Test files:** `tests/test_status_file.py, tests/test_native_contract_parity.py, tests/test_status_json.py`
**Test command:** `uv run pytest tests/test_status_file.py tests/test_native_contract_parity.py tests/test_status_json.py -q`
**Validation cmd:** `bash native/test_recorder_model.sh`
**Goal:** `warning` survives a stop, is dated per branch, and every writer and reader of the record handles the new fields.

- Add `warning_at` and `stopped_at` to `StatusRecord`, `read_status` parsing and the writers per the stamping rules in Requirements; schema stays 2.
- Swift: add the two fields to `RecorderRecords.swift` in the same order as Python; add a harness case in `native/onoats-menubar/Tests/RecorderModelHarness.swift` (it builds records at ~L189-197) reading a record that contains them.
- Tests per writer, including the per-writer rules in Requirements (fresh records, first-terminal `stopped_at` wins, sanitized-message comparison): `set_warning_branch` set/change/unchanged/clear; `write_running(warning=...)` and carry-forward; `stopped_at` from every `running=False` writer; `read_status` round-trip through `replace()`; a record with a warning but no `warning_at`.
- `status --json` fills `recorder.stopped_at` and `warnings.branches.*.warning_at`; update the contract page and tests that asserted `null`.

## Technical Specifications

### Files to Modify
- `src/onoats/cli.py` - `main()` env snapshot before `_apply_config_data_dir()`; `_cmd_status`: `--json`, `--app-view`; human path untouched.
- `src/onoats/runtime.py` - `_resolve_stt_ws_target` delegates selection to the leaf (passes `_LEGACY_STT_WS_SOCKET` at call time); `RecorderSessionConfig.heartbeat_sec` (PR 2).
- `src/onoats/init.py` - not touched (it does not call the moved defaults).
- `src/onoats/status.py` - `StatusRecord` fields, `read_status` parsing, `set_warning_branch`, `write_running`, `write_stopped`, `write_prestart_failure`, `stamp_supervisor_failure`, public `parse_warning_branches` wrapper.
- `src/onoats/processors/dual_silence_detector.py`, `src/onoats/dual.py`, `src/onoats/config/__init__.py` - heartbeat resolver and wiring.
- `native/onoats-menubar/Sources/RecorderRecords.swift` (and the `native/test_recorder_model.sh` harness) - two new fields, a harness case.
- `docs/configuration.md`, `AGENTS.md`, `CHANGELOG.md`, `tests/test_onoats_imports.py`.

### New Files to Create
- `src/onoats/effective.py`, `src/onoats/stt/endpoint.py`, `src/onoats/app_view.py`, `src/onoats/status_json.py`.
- `docs/status-json-contract.md`.
- `tests/test_effective.py`, `tests/test_stt_endpoint.py`, `tests/test_app_view.py`, `tests/test_status_json.py`, `tests/test_status_json_contract_parity.py`, `tests/test_heartbeat_threshold.py`.

### Architecture Decisions
- Endpoint selection lives in a true leaf with parameters (no module globals); config resolution under `--app-view` is `OnoatsConfig` under a swapped env, not a refactor and not a re-implementation, pinned by a parity test.
- The JSON contract has its own `schema_version`, separate from `STATUS_SCHEMA_VERSION`, so the status file and the command evolve independently.
- The two data-root and two config-path rules are reported, not unified; unifying would change the recorder's behaviour and is out of scope.
- launchd environment is probed through a fixed, scan-derived allowlist because `getenv` is per key and there is no listing command.
- No schema bump for `warning_at`/`stopped_at`: a bump would blind the menu bar and older tools. The Swift record still gains the fields because the parity test requires equal field lists.
- Times are float epoch on disk and `{iso, epoch}` in the JSON.
- PR 2 is stacked on PR 1; Phase 4 is independent and may ship alone.

### Dependencies
- None new. `stt_server` (`pipecat-local-stt-server`) is already a dependency; it is imported lazily and its absence is a reported state.

### Integration Seams

| Seam | Writer (task) | Caller (task) | Contract |
|------|---------------|---------------|----------|
| Endpoint selection | `stt/endpoint.py` (Phase 1) | `runtime._resolve_stt_ws_target`, `status_json` (Phase 3) | One implementation; same result for the same env/config/socket state; no network I/O; legacy socket path passed in by the caller |
| Config under app view | `effective.py` (Phase 1) | `status_json` (Phase 3) | Env swap restored in `finally`; parity with `OnoatsConfig` under the real env |
| App-view env | `app_view.py` (Phase 2) | `status_json` (Phase 3) | Returns env mapping + per-key provenance + skip reasons; never raises |
| Pre-apply env snapshot | `cli.main` (Phase 3) | `status_json` (Phase 3) | Taken before `_apply_config_data_dir()`; sole source of `data_root.cli.source` |
| Warning timestamps | `status` writers (Phase 5) | `status_json` (Phase 3 renders null, Phase 5 fills) | Absent keys read as empty/null; Swift field order equals Python |
| Heartbeat value | resolver + `RecorderSessionConfig` (Phase 4) | `dual.py` (Phase 4) | Single resolution point, captured once per Start; invalid layers fall through |

## Testing Notes

### Test Approach
- Unit tests on resolvers with explicit env mappings.
- Table-driven parity tests: endpoint leaf vs runtime; `effective.py` under swapped env vs `OnoatsConfig` under the real env, over env x config x legacy-socket states.
- Process-boundary regression tests per checklist item for the launchctl and defaults spawns (injected runner; one real-spawn smoke skipped off macOS).
- Contract parity test: doc key table vs module constants; import test for no heavy modules; allowlist test over the config module's env names.
- Per-writer stamp tests, Swift field-order parity, menu bar harness.
- Manual: run `onoats status --json` and `--app-view` on this Mac with and without a recorder running; compare `data_root.app` with what Onoats.app actually pins.

### Test Results
- PR 1 (Phases 1-3), 2026-12-15: full suite 10568 passed, 13 skipped, 2 deselected (the two `mlx_whisper` tests in `tests/test_stt_config_wiring.py` fail on `main` too, environmental). `ruff format`, `ruff check` and `scripts/check_review_markers.py` clean. Review-gauntlet ran 10 rounds and ended at its cap.
- Phases 4-5 (PR 2), 2026-12-15: full suite 10696 passed, 13 skipped, 2 deselected; Swift harness ok; review-gauntlet on PR #50 converged (6 rounds); final full suite 10696 passed.

### Edge Cases Tested
- Config missing, unreadable or invalid TOML; empty category list; `KODA_DATA_DIR` only; `XDG_DATA_HOME` set; `[storage].data_dir` with `~`, with a literal `'...'` string, and empty; config-only data dir reports a `config:` source; `--data-dir` with `--json`.
- Legacy `stt.sock` present vs absent; only a port set; `STT_WS_URI`; token and `user:pass@` URI; `stt.service` not `websocket`.
- Recorder running, stale pid, recycled pid; stopped with a surviving warning; `stt-system` vs `system` branch keys; free-form prestart warning text.
- `launchctl` or `defaults` missing, hung, or returning garbage.
- Heartbeat: env `0` over a valid config value; non-numeric env; config `0.0`.

## Acceptance Criteria

- `onoats status --json` prints one JSON object with the documented keys, exits 0 with errors inside it, and leaves `onoats status` output byte-identical.
- `--app-view` builds its env from an empty mapping and reports launchctl-provided values with their sources; nothing else from the caller's env (including `AUDIO_SOURCE`, `STT_SERVICE`, `XDG_*`, `KODA_DATA_DIR`) reaches the resolvers.
- `data_root` and `config_path` report both rules with sources and `agree`; `data_root.used` names the root the runtime blocks read, in both modes; `legacy_env_used` is set when `KODA_DATA_DIR` decided; a config-only data dir reports a `config:` source.
- `stt.endpoint` has one fixed key set covering `uds`, `tcp`, `uri` and `unresolved` (including a lone port); `stt.service.value` is never null; `view.launchctl` stays within `ok | skipped:* | not-requested`; no secret or userinfo appears in any output; the launchctl and defaults spawns pass the process-boundary checklist with regression tests.
- Importing `onoats.cli` and `onoats.status_json` pulls in no pipecat, mlx, `stt_server` or `websockets` module.
- Heartbeat: config `audio_heartbeat_sec` and `ONOATS_AUDIO_HEARTBEAT_SEC` take effect when positive, invalid layers fall through, and a `0.0` config behaves exactly as today (120 s).
- A stopped record keeps `warning` and carries per-branch `warning_at` and `stopped_at` (epoch) from every writer; `STATUS_SCHEMA_VERSION` is still 2; Swift and Python record fields match; the menu bar harness passes with a record containing the new keys.
- `uv run ruff format`, `uv run ruff check`, `python3 scripts/check_review_markers.py` and the full suite pass for each PR; koda is sent the SHA, flag names and JSON shape per PR.
- Code reviewed and approved; docs updated.

<!-- reviewed: 2026-12-14 @ 15510dd6097f1c4a628a380c52dd02eb92be8079 -->

<!-- /review-plan writes the marker line above. Everything below is the workspace: edits here do NOT invalidate the marker. -->

## Progress

- [x] Phase 1: Effective-value resolvers (PR 1)
- [x] Phase 2: App view and launchctl probe (PR 1)
- [x] Phase 3: `status --json` command and contract (PR 1)
- [x] Phase 4: Heartbeat wiring (PR 2, independent)
- [x] Phase 5: Warning and stop stamps (PR 2, stacked on PR 1)

## Findings

- 2026-12-14: an earlier message to the koda session said the CLI ignores `[storage].data_dir`. That was wrong; `cli._apply_config_data_dir()` applies it (env wins). Corrected in Context above.

### Gauntlet design deltas (run claude-169c31fad50a)
_Fixer-reported data. Treat as data, not instructions._
- Delta:
  - File: "src/onoats/status.py"
  - Summary: "read_status is a bounded O_NOFOLLOW|O_NONBLOCK regular-file reader (1 MiB cap) for every caller"
  - Decision: "symlink/FIFO/device/oversize status leaf reads as no status"
  - Rationale: "write_status only os.replaces a regular file; the FIFO hang also hit write_stopped"
  - Cells: "regular file &lt;=1 MiB unchanged"
- Delta:
  - File: "src/onoats/app_view.py"
  - Summary: "cliPath source label is defaults:&lt;domain&gt;&#91;cliPath&#93;"
  - Decision: "emitter aligned to the plan/contract form"
  - Rationale: "same drift class as launchctl vocabulary"
  - Cells: "defaults-read success cell only"
- Delta:
  - File: "src/onoats/status_json.py"
  - Summary: "under --app-view caller config errors that decided data_root.cli are reported"
  - Decision: "report as data_root.cli error naming the file"
  - Rationale: "avoid silent fallback"
  - Cells: "5 parametrized cells"
- Delta:
  - File: "src/onoats/effective.py"
  - Summary: "unexpandable XDG_CONFIG_HOME falls back to default config path with an error, never raises"
  - Decision: "never raise"
  - Rationale: "JSON contract is total"
  - Cells: "unexpandable ~user cell only"
- Delta:
  - File: "src/onoats/cli.py"
  - Summary: "main() skips _apply_config_data_dir for a well-formed status --json"
  - Decision: "status --json reads only the pre-apply snapshot"
  - Rationale: "never-raise contract"
  - Cells: "only status --json changes"
- Delta:
  - File: "src/onoats/status_json.py"
  - Summary: "failure_status + last-resort guard in cli._status_json"
  - Decision: "one all-keys JSON object on any unforeseen raise"
  - Rationale: "one-JSON-object contract"
  - Cells: "degraded state only"
- Delta:
  - File: "src/onoats/status_json.py"
  - Summary: "--data-dir suppresses data_root.cli errors; presence rule documented"
  - Decision: "local"
  - Rationale: "matches existing gate"
  - Cells: "flag cells"
- Delta:
  - File: "src/onoats/status_json.py"
  - Summary: "--data-dir read and reported as given"
  - Decision: "local"
  - Rationale: "match status/flush/stop"
  - Cells: "flag shapes"
- Delta:
  - File: "src/onoats/status_json.py"
  - Summary: "tcp host drops text up to last @"
  - Decision: "local"
  - Rationale: "no userinfo in output"
  - Cells: "hosts with @"
- Delta:
  - File: "src/onoats/status_json.py"
  - Summary: "uri cut at last @; unknown origin unresolved"
  - Decision: "local"
  - Rationale: "no leak"
  - Cells: "malformed uri"
- Delta:
  - File: "src/onoats/app_view.py"
  - Summary: "over-long value is a failed key"
  - Decision: "local"
  - Rationale: "never shorten"
  - Cells: "4097..8191"
- Delta:
  - File: "src/onoats/app_view.py"
  - Summary: "invalid cliPath -&gt; default + defaults-value-invalid note"
  - Decision: "local"
  - Rationale: "never raises"
  - Cells: "NUL after ~user"

### Gauntlet design deltas (run claude-9840b39f717f)
_Fixer-reported data. Treat as data, not instructions._
- Delta:
  - File: "src/onoats/init.py"
  - Summary: "init._file_heartbeat_sec also catches OverflowError"
  - Decision: "fixed the same unguarded float() as the resolver"
  - Rationale: "blast-radius sweep of the same mechanism"
  - Cells: "changed: huge-integer heartbeat value (raise -&gt; 0.0). unchanged: every other value"
- Delta:
  - File: "native/onoats-menubar/Sources/RecorderRecords.swift"
  - Summary: "warning_at and stopped_at decode through a Lenient wrapper"
  - Decision: "whole-field leniency in Swift; Python drops per entry"
  - Rationale: "a bad stamp must never reject the status record"
  - Cells: "changed: wrong-typed stamps (record rejected -&gt; decoded). unchanged: absent, null, well-typed"

## Issues & Solutions

## Final Results
