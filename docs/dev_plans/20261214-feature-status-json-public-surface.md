# Task: Public machine-readable status surface (`onoats status --json`) + heartbeat wiring + warning timestamps

**Status**: Not Started
**Component**: recorder, cli
**Plan format**: 2
**Assigned to**: Claude
**Priority**: Medium
**Branch**: feature/status-json-public-surface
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
3. Two PRs: PR 1 `status --json [--app-view]`, PR 2 heartbeat + stamping.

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
- Status file: `STATUS_SCHEMA_VERSION = 2` (`status.py:97`); `read_status`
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
- No existing code lists session files for an mtime. Layout:
  `<data_dir>/sessions/{pending,claimed,done,failed}/session_<YYYYmmdd_HHMMSS>_<id>.jsonl`;
  active files in `<data_dir>/.active/` (`_vendor/session_queue.py:42-70`).

## Requirements

PR 1 — `onoats status --json [--app-view]` (read-only):

- `onoats status --json` prints exactly one JSON object on stdout and nothing
  else; the human-text `onoats status` output and `--data-dir` stay unchanged.
- Exit 0 with errors reported inside the JSON (recorder not running, config
  missing, STT unresolvable). Non-zero only when no JSON can be produced (bad
  args, crash).
- Stable keys; top-level `schema_version` (JSON contract version, independent of
  `STATUS_SCHEMA_VERSION`). Policy, written into the contract page: additive-only
  within a version (new keys may appear, existing keys never change meaning); any
  removal, rename or meaning change bumps the version. Keys are always present
  (a missing value is `null`, never an absent key). Every effective value is
  `{value, source}` where it has a source. Sources are named: `env:<NAME>`,
  `config:<path>[section.key]`, `default`, `app-default`, `launchctl:<NAME>`,
  `defaults:<domain>[key]`, `env:KODA_DATA_DIR (legacy)`.
- Path comparison rule (used for every `agree` and documented for consumers):
  `~` expanded, made absolute and lexically normalised (`os.path.abspath`),
  symlinks NOT resolved. Reported `value`s are already in that form.
- Fields: `config_path` as `{app: {value, source}, recorder: {value, source},
  agree: bool}` (app rule = fixed `~/.config/onoats/config.toml`; recorder rule = the
  Python rule evaluated over the env the app hands the recorder, i.e. the app-view
  env, so a launchctl `XDG_CONFIG_HOME` applies); `data_root` as `{cli: {value,
  source}, app: {value, source}, agree: bool, legacy_env_used: bool}`;
  `category_set` and `stt.service` each as `{value, source}` where the source names
  the file or env that decided it (the recorder rule's file, so a consumer edits
  the right one); `stt` (`service`, `endpoint` `{kind: uds|tcp, path | host+port,
  source}` or `{unresolved: <reason>}`, `legacy_socket_present`); `recorder`
  (`running`, `pid`, `stopped_at`, identity-checked as in `_cmd_status`);
  `status_file` (`path`, `mtime`); `newest_session_file` (`path`, `mtime`, or null;
  scans all four queue subdirs `pending`, `claimed`, `done`, `failed`);
  `warnings` (`{branch: {message, warning_at}}`, `warning_at` null until PR 2);
  `onoats` (`version`; `commit_id`, which is `null` — never absent — for any
  install without a VCS `direct_url.json`); `view` (`app_view: bool`, env keys
  supplied, `app_cli_path` `{value, source}`: the CLI the app runs, from the
  `cliPath` default in the app's defaults domain or the app default
  `~/.local/bin/onoats`, so a consumer can invoke that exact binary).
- Warning branch keys are a documented closed set, pinned by a test against the
  producers: `mic` and `system` (capturer zero-run events only), and
  `stt`, `stt-mic`, `stt-system` (STT recovery, from `status.stt_branch`). `system`
  means capturer zero-run only and never matches `stt-system`; consumers must match
  keys exactly. An unknown key is reported as-is and flagged `known: false`.
- Data-root deprecation: report `legacy_env_used: true` when `KODA_DATA_DIR`
  decided the CLI value.
- The STT endpoint resolves with no network I/O and never fails the whole command:
  an `ImportError` or any resolver failure yields `{unresolved: "<redacted reason>"}`.
  No token or `user:pass@` userinfo appears in the output (use `_redact`).
- `--app-view` resolves every value as Onoats.app launched by launchd would see
  it: scrub `ONOATS_*`, `STT_*`, `XDG_*`, `KODA_DATA_DIR`, `STT_WS_DEFAULT_SOCKET`
  from the caller's env; keep `HOME`, `USER`, `LOGNAME`, `TMPDIR`; `PATH=/usr/bin:/bin`;
  then add values reported by `launchctl getenv` for a fixed allowlist of keys
  (`KODA_DATA_DIR` is deliberately not on it: the app pins and passes
  `ONOATS_DATA_DIR` itself, so the legacy variable cannot affect the app).
  The app-rule values (`data_root.app`, `config_path.app`, `view.app_cli_path`)
  always follow the app's own rules regardless of flag; `--app-view` changes only
  the env the CLI/recorder rules are evaluated against.
- The app's `cliPath` is read with one bounded `/usr/bin/defaults read
  net.varunsingh.onoats cliPath` (bundle id from `native/onoats-menubar/Info.plist`),
  through the same hardened runner as `launchctl`; unset or failure means the app
  default `~/.local/bin/onoats` with the failure reason recorded.
- `status --json` must not import the heavy runtime or pipecat; it works with no
  native binary and no STT server installed.
- Docs: a contract page `docs/status-json-contract.md` (versioned) with a parity
  test pinning its key table to the module; AGENTS.md section; CHANGELOG entry.

PR 2 — heartbeat and warning stamps:

- The detector's threshold resolves once, in one place, from (highest first)
  `ONOATS_AUDIO_HEARTBEAT_SEC`, legacy `AUDIO_HEARTBEAT_SEC`, config
  `[tuning].audio_heartbeat_sec`, built-in 120 s. A value `<= 0` or non-numeric at
  any layer means "not set at that layer" (falls through) with one WARNING for
  non-numeric. Document in `AGENTS.md` and the config docstring that 0 does not
  disable it.
- `StatusRecord` gains optional `warning_at: dict[str, str]` (ISO-8601 UTC per
  branch) and `stopped_at: str | None`. `STATUS_SCHEMA_VERSION` stays 2. Old
  readers (including the Swift menu bar) ignore the extra keys; a record without
  them reads as `None`/empty.
- `set_warning_branch` stamps `warning_at[branch]` when that branch's message is
  set or changes (unchanged re-sets keep the original time) and drops it when the
  branch clears. `write_stopped` stamps `stopped_at` and leaves `warning` and
  `warning_at` untouched. A new Start (`write_running`) starts with empty
  `warning_at`.
- Display boundary stays fail-open: stamping failures must not affect capture or
  shutdown (existing `set_warning_branch` best-effort contract).

Out of scope: `onoats config set-categories` (koda has its own editor); changing
`onoats init --categories` (it exists and replaces the category set, but
regenerates the whole `config.toml` from a template and drops unknown keys and
comments — documented in the contract page, not changed); changing the CLI
data-dir rule; making 0 disable the heartbeat.

## Review Focus

- **Process boundary (AGENTS.md checklist):** the new `launchctl getenv` spawn:
  absolute `/bin/launchctl`, argv only, deny-by-default env, bounded timeout per
  call and overall, no inherited fds, failure and a hung child degrade to "no
  launchctl value" with a recorded reason, never a hang or a crash.
- **Secrets:** `STT_WS_TOKEN` and URI userinfo must never be echoed. The launchctl
  allowlist must not include token keys; JSON passes through `_redact`.
- **Resolver parity:** the status command must not become a second, drifting copy
  of runtime's endpoint selection. Either extract the selection into a leaf module
  that `runtime._resolve_stt_ws_target` also calls, or pin the copy with a parity
  test over one state space. Review which.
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
- **Heavy imports:** `import onoats.cli` plus the status path must not import
  pipecat, mlx or `stt_server` at import time (extend `tests/test_onoats_imports.py`).
- Existing configs written by `onoats init` contain `audio_heartbeat_sec = 0.0`;
  PR 2 must leave their behaviour unchanged.

## Implementation Checklist

### Phase 1: Effective-value resolvers (PR 1)

**Impl files:** `src/onoats/effective.py, src/onoats/stt/endpoint.py, src/onoats/runtime.py`
**Test files:** `tests/test_effective.py, tests/test_stt_endpoint.py`
**Test command:** `uv run pytest tests/test_effective.py tests/test_stt_endpoint.py -q`
**Goal:** Every reported value is computed by one owner from an explicit env mapping (no hidden `os.environ` reads), and the STT endpoint selection has exactly one implementation shared with the recorder.

- New `onoats/effective.py` (stdlib-only leaf): pure functions taking an `env` mapping and `home`, returning `{value, source}` for config path (Python rule and app rule), data root (CLI rule including `_apply_config_data_dir` semantics, and app rule), and category set.
- New `onoats/stt/endpoint.py` leaf: endpoint selection and default (explicit endpoint > `STT_WS_DEFAULT_SOCKET` > live legacy socket > `127.0.0.1:9565`) over a caller-supplied env; `runtime._resolve_stt_ws_target` delegates the selection to it and keeps its cleartext-token warning and token read. `stt_server` imported lazily; failure returns an unresolved result.
- Pin recorder/status agreement with a table-driven test over env x config x legacy-socket states.
- Behaviour of the recorder must be unchanged (existing `tests/test_runtime_preflight.py` stays green).

### Phase 2: App view and launchctl probe (PR 1)

**Impl files:** `src/onoats/app_view.py`
**Test files:** `tests/test_app_view.py`
**Test command:** `uv run pytest tests/test_app_view.py -q`
**Goal:** The app-view environment is built deny-by-default and the launchctl spawn satisfies the process-boundary checklist.

- Build the scrubbed env (rules in Requirements); `launchctl getenv KEY` for a fixed allowlist (every env name `OnoatsConfig` reads, e.g. `ONOATS_DATA_DIR`, `ONOATS_CATEGORIES`, `ONOATS_AUDIO_HEARTBEAT_SEC`, `ONOATS_DIARIZATION*`, `ONOATS_SPEAKER_ME/THEM`, plus `STT_WS_URI`, `STT_WS_SOCKET`, `STT_WS_HOST`, `STT_WS_PORT`, `STT_WS_DEFAULT_SOCKET`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`; never `STT_WS_TOKEN` or the per-Start supervisor keys `ONOATS_CAPTURER_*`, `ONOATS_MIC_SOCKET`, `ONOATS_SYSTEM_SOCKET`, and not `KODA_DATA_DIR`). A test pins the allowlist: every env name the config module reads is either on it or in an explicit exclusion list, so a new config env var cannot be silently missed. One shared deadline; each call bounded; empty output means unset.
- `defaults read` for the app's `cliPath` (same runner, `/usr/bin/defaults`, argv only).
- Non-macOS or missing `/bin/launchctl` or `/usr/bin/defaults`: skip with a recorded reason, not an error.
- Regression tests for each checklist item (signals/session, env policy with a planted secret, fds, argv-only, timeout) using an injected runner.

### Phase 3: `status --json` command and contract (PR 1)

**Impl files:** `src/onoats/cli.py, src/onoats/status_json.py, docs/status-json-contract.md, AGENTS.md, CHANGELOG.md`
**Test files:** `tests/test_status_json.py, tests/test_status_json_contract_parity.py, tests/test_onoats_imports.py, tests/test_cli.py`
**Test command:** `uv run pytest tests/test_status_json.py tests/test_status_json_contract_parity.py tests/test_onoats_imports.py tests/test_cli.py -q`
**Validation cmd:** `uv run python -m onoats status --json --app-view | python3 -c "import json,sys; d=json.load(sys.stdin); print(d['schema_version'], d['data_root'])"`
**Goal:** One JSON object, exit 0 with errors inside it, no heavy imports, human `onoats status` byte-identical.

- Add `--json` and `--app-view` (`--app-view` requires `--json`) to `_cmd_status`; assemble the object in `status_json.py` from the Phase 1-2 resolvers plus `status.read_status`/`resolve_liveness`/`_parse_warning_branches` (via a public wrapper `status.parse_warning_branches`).
- Newest session file: scan the four queue subdirs (`pending`, `claimed`, `done`, `failed`) with a bounded number of entries; the scan failing reports `null` with a reason.
- Contract page also pins: the `schema_version` policy, the path-comparison rule, the closed warning-branch key set (a test compares it to the `set_warning_branch` producers: `cli` capturer events and `status.stt_branch`), and `commit_id: null` for non-VCS installs.
- Contract page + parity test (key table vs module constants); record the `init --categories` replace semantics and the two data-root rules in the page.
- Update AGENTS.md (leaf modules list, the new contract) and CHANGELOG.

### Phase 4: Heartbeat wiring (PR 2)

**Impl files:** `src/onoats/processors/dual_silence_detector.py, src/onoats/dual.py, src/onoats/config/__init__.py, AGENTS.md, CHANGELOG.md`
**Test files:** `tests/test_dual_silence_detector.py, tests/test_config.py`
**Test command:** `uv run pytest tests/test_dual_silence_detector.py tests/test_config.py -q`
**Goal:** The config key stops being dead without changing behaviour for any existing install.

- Resolve the threshold in one function with the precedence in Requirements; `dual.py` passes `cfg.audio_heartbeat_sec`-derived value (config/env layers) into the detector; the legacy bare env keeps working.
- Tests: default 120 with config `0.0`; config positive value takes effect; `ONOATS_AUDIO_HEARTBEAT_SEC` beats `AUDIO_HEARTBEAT_SEC` beats config; non-numeric warns once and falls through; value >= silence timeout still clamps.

### Phase 5: Warning and stop stamps (PR 2)

**Impl files:** `src/onoats/status.py, native/onoats-menubar/Sources/RecorderRecords.swift, docs/status-json-contract.md, AGENTS.md, CHANGELOG.md`
**Test files:** `tests/test_status_file.py, tests/test_native_contract_parity.py, tests/test_status_json.py`
**Test command:** `uv run pytest tests/test_status_file.py tests/test_native_contract_parity.py tests/test_status_json.py -q`
**Validation cmd:** `bash native/test_recorder_model.sh`
**Goal:** `warning` survives a stop, is dated per branch, and no existing reader rejects the new record.

- Add `warning_at` and `stopped_at` to `StatusRecord` and its (de)serialisation; keep the schema at 2; unknown/absent keys read as empty.
- `set_warning_branch` stamps/drops per branch; `write_stopped` stamps `stopped_at`; `write_running` resets `warning_at`.
- Swift: confirm `Codable` ignores the new keys (add a harness case with a record containing them); only add Swift fields if the menu bar needs them (it does not today).
- `status --json` fills `warnings[branch].warning_at` and `recorder.stopped_at`.

## Technical Specifications

### Files to Modify
- `src/onoats/cli.py` - `_cmd_status`: `--json`, `--app-view`; human path untouched.
- `src/onoats/runtime.py` - `_resolve_stt_ws_target` delegates endpoint selection to the new leaf.
- `src/onoats/status.py` - `StatusRecord` fields, `set_warning_branch`, `write_stopped`, public `parse_warning_branches` wrapper.
- `src/onoats/processors/dual_silence_detector.py`, `src/onoats/dual.py` - threshold resolution and wiring.
- `src/onoats/config/__init__.py` - docstring and the shared resolver for the heartbeat value.
- `native/onoats-menubar/Sources/RecorderRecords.swift` (and `native/test_recorder_model.sh` harness) - tolerance test only.
- `AGENTS.md`, `CHANGELOG.md`, `tests/test_onoats_imports.py`.

### New Files to Create
- `src/onoats/effective.py`, `src/onoats/stt/endpoint.py`, `src/onoats/app_view.py`, `src/onoats/status_json.py`.
- `docs/status-json-contract.md`.
- `tests/test_effective.py`, `tests/test_stt_endpoint.py`, `tests/test_app_view.py`, `tests/test_status_json.py`, `tests/test_status_json_contract_parity.py`.

### Architecture Decisions
- Pure resolvers take an explicit env mapping: `--app-view` is "run the same resolvers against a different mapping", not a second code path.
- The JSON contract has its own `schema_version`, separate from `STATUS_SCHEMA_VERSION`, so the status file and the command evolve independently.
- The two data-root rules are reported, not unified; unifying would change the recorder's behaviour and is out of scope.
- launchd environment is probed through a fixed allowlist because `getenv` is per key and there is no listing command.
- No schema bump for `warning_at`/`stopped_at`: a bump would blind the menu bar and older tools (they read `schema != 2` as no status).

### Dependencies
- None new. `stt_server` (`pipecat-local-stt-server`) is already a dependency; it is imported lazily and its absence is a reported state.

### Integration Seams

| Seam | Writer (task) | Caller (task) | Contract |
|------|---------------|---------------|----------|
| Endpoint selection | `stt/endpoint.py` (Phase 1) | `runtime._resolve_stt_ws_target`, `status_json` (Phase 3) | One implementation; same result for the same env/config/socket state; no network I/O |
| App-view env | `app_view.py` (Phase 2) | `status_json` (Phase 3) | Returns env mapping + per-key provenance + skip reasons; never raises |
| Warning timestamps | `status.set_warning_branch` / `write_stopped` (Phase 5) | `status_json` (Phase 3) | Absent keys read as empty/null; `status_json` renders null before Phase 5 lands |
| Heartbeat value | `config`/detector resolver (Phase 4) | `dual.py` (Phase 4) | Single resolution point; `<= 0` falls through |

## Testing Notes

### Test Approach
- Unit tests on pure resolvers with explicit env mappings.
- Table-driven parity test: recorder endpoint selection vs the shared leaf, over env x config x legacy-socket states.
- Process-boundary regression tests per checklist item for the launchctl spawn (injected runner; one real-spawn smoke skipped off macOS).
- Contract parity test: doc key table vs module constants; import test for no heavy modules.
- Manual: run `onoats status --json` and `--app-view` on this Mac with and without a recorder running; compare `data_root.app` against what Onoats.app actually pins.

### Test Results
- (fill during implementation)

### Edge Cases Tested
- Config missing, unreadable or invalid TOML; empty category list; `KODA_DATA_DIR` only; `XDG_DATA_HOME` set; `[storage].data_dir` with `~`.
- Legacy `stt.sock` present vs absent; only a port set; token and `user:pass@` URI.
- Recorder running, stale pid, recycled pid; stopped with a surviving warning; `stt-system` vs `system` branch keys.
- `launchctl` missing, hung, or returning garbage.

## Acceptance Criteria

- `onoats status --json` prints one JSON object with the documented keys, exits 0 with errors inside it, and leaves `onoats status` output unchanged.
- `--app-view` ignores the caller's `ONOATS_*`, `STT_*`, `XDG_*`, `KODA_DATA_DIR`, `STT_WS_DEFAULT_SOCKET` and reports launchctl-provided values with their sources.
- `data_root` reports the CLI and app values with sources and `agree`; `legacy_env_used` is set when `KODA_DATA_DIR` decided.
- No secret or userinfo appears in any output; the launchctl spawn passes the process-boundary checklist with regression tests.
- Importing the status path pulls in no pipecat, mlx or `stt_server` module.
- Heartbeat: config `audio_heartbeat_sec` and `ONOATS_AUDIO_HEARTBEAT_SEC` take effect when positive; a `0.0` config behaves exactly as today (120 s).
- A stopped record keeps `warning` and carries per-branch `warning_at` and `stopped_at`; `STATUS_SCHEMA_VERSION` is still 2; the menu bar harness passes with a record containing the new keys.
- `uv run ruff format`, `uv run ruff check`, `python3 scripts/check_review_markers.py` and the full suite pass; koda is sent the SHA, flag names and JSON shape per PR.
- Code reviewed and approved; docs updated.

<!-- reviewed: YYYY-MM-DD @ <hash> -->
<!-- /review-plan writes the marker line above. Everything below is the workspace: edits here do NOT invalidate the marker. -->

## Progress

- [ ] Phase 1: Effective-value resolvers (PR 1)
- [ ] Phase 2: App view and launchctl probe (PR 1)
- [ ] Phase 3: `status --json` command and contract (PR 1)
- [ ] Phase 4: Heartbeat wiring (PR 2)
- [ ] Phase 5: Warning and stop stamps (PR 2)

## Findings

- 2026-12-14: an earlier message to the koda session said the CLI ignores `[storage].data_dir`. That was wrong; `cli._apply_config_data_dir()` applies it (env wins). Corrected in Context above.

## Issues & Solutions

## Final Results
