# `onoats status --json` contract (v2)

Status: **versioned contract, pinned**. `onoats status --json [--app-view]` prints
exactly one JSON object on stdout and exits 0, with problems listed inside it. The
source of truth is `src/onoats/status_json.py`; this page mirrors its `CONTRACT_KEYS`
table, and `tests/test_status_json_contract_parity.py` fails CI if the two drift.

Non-zero exit happens only when no JSON can be produced (bad arguments, a crash).
If assembling the report itself fails (for example the working directory was
deleted), the command still prints one object with every key the presence rule
below requires: arrays and dynamic (`*`) objects are empty, a fixed-key object
keeps every child key with a `null` (or empty) value, every other value is `null`
whatever its type below, and the children of an `object|null` key are absent (so
`newest_session_file.value` and `view.app_cli_path` are `null` with no children). `errors` holds one entry
with `where` set to `status_json`.
`--app-view` without `--json` is an argument error (exit 2). The human-text
`onoats status` output is unchanged.

## Versioning policy

`schema_version` is the version of this JSON contract. It is independent of the
status file's `STATUS_SCHEMA_VERSION` (`src/onoats/status.py`) and starts at `1`; the current
version is `2`.

- Additive-only within a version: new keys may appear, existing keys never change
  meaning.
- Any removal, rename or meaning change bumps `schema_version`.
- Version 2 (onoats 1.9.0) changed one key, `view.app_cli_path`. It is now `null` when
  the app has no CLI to run, and its sources are `defaults` and `managed`. Version 1
  reported `~/.local/bin/onoats` with the source `app-default` in that case; the app no
  longer runs that file unless `cliPath` names it.
- Keys are always present. A missing value is `null`, never an absent key. The one
  exception: the children of an `object|null` key (`newest_session_file.value` and
  `view.app_cli_path`) are present exactly when that key is an object.
- Free text (`stt.endpoint.reason`, `errors[].reason`, `warnings.*.message`) may
  change within a version; match on the structured keys, not on the text.

## Rules every consumer needs

- **Effective values** are `{value, source}`. Sources are named: `env:<NAME>`,
  `config:<path>[section.key]`, `default`, `default:legacy-socket` (the STT endpoint
  is a live legacy socket), `app-default`, `launchctl:<NAME>` (under `--app-view`, a
  value `launchctl getenv` supplied; the shell's own `env:<NAME>` is not used there),
  `defaults` and `managed` (only for `view.app_cli_path`), `flag:--data-dir`, `env:KODA_DATA_DIR (legacy)`.
- **Timestamps** are `{iso, epoch}` (`iso` is ISO-8601 UTC, `epoch` is float
  seconds) or `null`.
- **Path comparison rule** (used for every `agree`): `~` expanded, made absolute and
  lexically normalised (`os.path.abspath`); symlinks are NOT resolved. Reported
  path values are already in that form.
- **Two data-root rules.** The CLI rule is `ONOATS_DATA_DIR` env > config
  `[storage].data_dir` > `KODA_DATA_DIR` (deprecated; `legacy_env_used` is true when
  it decided) > `$XDG_DATA_HOME/onoats` > `~/.local/share/onoats`. The app rule
  (Onoats.app, `RecorderModel.resolveRecorderDirectory`) is config `[storage].data_dir` >
  `~/.local/share/onoats`; it ignores env, `XDG_DATA_HOME` and `KODA_DATA_DIR`. The
  app value mirrors the app's line parser: a literal `'...'` string is not unquoted,
  and an empty `data_dir` counts as unset. Both are reported and never unified. A
  relative `data_dir` or `cliPath` is made absolute against the working directory of
  the `onoats status` call, while Onoats.app resolves it against its own, so for a
  relative setting `data_root.app` and `view.app_cli_path` can name a different path.
- **Pre-apply env.** `main()` runs `_apply_config_data_dir()`, which exports
  `ONOATS_DATA_DIR` from config, before every command except those that use no data
  folder (`cli._NO_DATA_DIR_COMMANDS`) and a well-formed `status --json`
  (`cli._is_status_json`). `status --json` reads the
  data root and config by the rules above from the environment snapshotted before
  that point, so a config-only `[storage].data_dir` reports a `config:` source, not
  `env:ONOATS_DATA_DIR`, and a config.toml that cannot be read or parsed is listed
  in `errors` instead of stopping the command. A `config` entry in `errors` does not
  claim the recorder would start: the recorder's own config loader may refuse the
  same file (invalid UTF-8, a FIFO) or accept one this report does not read (larger
  than its 1 MiB read bound), while the report falls back to defaults for the
  affected values.
- **A section that is not a table** (`stt = "deepgram"`) does not stop
  `status --json` either: it exits 0 and reports the defaults for what it could not
  read. `errors` then holds `stt.service` and each `stt.ws_*` for `[stt]`,
  `category_set` for `[categories]` (unless `ONOATS_CATEGORIES` is set) and
  `data_root.cli` for `[storage]` (unless `ONOATS_DATA_DIR` or `--data-dir` is given).
  This report does not read `[audio]` and `[speakers]`, so they give no entry, although
  the recorder or `onoats convert` refuses them. `[devices]` and `[tuning]` count as
  unset everywhere.
- **`data_root.cli` is always the CLI rule over the caller's own environment**, also
  under `--app-view` (the app pins `ONOATS_DATA_DIR` to its own root, so evaluating
  the CLI rule over the app-view env would always agree by construction).
  `--data-dir X` overrides `data_root.cli` with source `flag:--data-dir`; `agree` is
  recomputed, `data_root.app` is unaffected, and no `data_root.cli` error is
  reported for the env or config value the flag replaced. `X` is used as given, as
  `onoats status`, `flush` and `stop` use it: made absolute against the working
  directory, with no `~` expansion (a quoted `'~/x'` names a directory called `~`;
  the shell expands an unquoted `~`). The runtime blocks are read from that same
  directory.
- **Two config-path rules.** The app reads `$XDG_CONFIG_HOME/onoats/config.toml`
  over its own environment: a blank or unset value means `$HOME/.config`, `$HOME`
  is the app's `HOME` (the user database's home when it has none), and `~` and a
  relative value are resolved as the recorder resolves them. Under `--app-view` that
  environment is the one probed from `launchctl`, so `config_path.app` and
  `data_root.app` follow a launchctl `XDG_CONFIG_HOME`, and a path it supplied is
  labelled `launchctl:<NAME>`. Without `--app-view` the app's environment is not
  known and the default `~/.config/onoats/config.toml` is reported. The recorder
  uses `$XDG_CONFIG_HOME/onoats/config.toml` over the env in force (the app-view env
  under `--app-view`). `category_set` and `stt` come from the recorder's file and
  their sources name the file or env that decided them, so a consumer edits the
  right one.
- **Unmodelled input: the package `.env`.** The recorder entrypoints load a `.env`
  next to the installed package (`src/.env` in a checkout) at import, without
  overriding env already set. This report does not read it, so in a checkout with
  such a file `category_set` and `stt` can differ from what the recorder resolves.
- **`data_root.used`** (`cli` or `app`) names the root the runtime blocks
  (`recorder`, `status_file`, `newest_session_file`, `warnings`) were read from: the
  CLI-rule root by default (`--data-dir` overrides it) and the app-rule root under
  `--app-view`.
- **`stt.service.value` is always present and never `null`.** If config cannot be
  loaded it is the built-in default (`whisper`, source `default`) and the failure is
  listed in `errors`. A service that onoats does not know is `unknown`, never the text
  that was typed, because a key can be pasted there; `source` still says where it came
  from, and `errors` lists `stt.service` with the valid names. It is never derived from or affected by `stt.endpoint`: an
  unresolved endpoint, or its reason text, never removes or changes it.
- **`stt.endpoint`** has one fixed key set (`kind`, `path`, `host`, `port`,
  `display_uri`, `source`, `reason`). `kind` is `uds`, `tcp`, `uri` or `unresolved`;
  every field that does not apply to that kind is `null`. `display_uri` is redacted
  (no `user:pass@` userinfo; any text up to the last `@`, after a leading
  `scheme://` if there is one, is dropped, so a malformed value such as `ws//u:p@h`
  keeps no credentials) and cut at its first `?` or `#`, also when the port is
  not a number. `reason` is free text, set only for
  `unresolved`. The endpoint is resolved only when the effective `stt.service` is
  `websocket`; otherwise `kind` is `unresolved` with reason `stt.service is <x>`. A
  lone port is `unresolved` with reason `incomplete endpoint: port without host`.
  For `tcp`, `source` names where the host came from; the port may come from a
  different input (`STT_WS_PORT`, `[stt].ws_port`, or under `--app-view` a launchctl
  `STT_WS_PORT`), which is not reported separately.
  Resolution does no network I/O and never fails the command: any resolver failure
  (including an invalid `STT_WS_PORT` or a missing `stt_server`) becomes `unresolved`
  with a redacted reason; an invalid `STT_WS_PORT` has the fixed reason
  `invalid STT_WS_PORT`. A `uds` `path` whose raw value contains `scheme://` or a
  `user:pass@` inside one path component is redacted as `display_uri` is; any
  other path is reported unchanged. No token or userinfo appears anywhere in the
  output.
- **`status_file.mtime`** is `null` unless the status file is one the status reader
  accepts: a regular file, not a symlink, of at most 1 MiB.
- **`recorder.stopped_at`** is when the run first stopped, and
  **`warnings.branches.*.warning_at`** is when that branch's message was set or last
  changed (an unchanged re-set keeps the original time). Each is `null` when the
  status file records no such time: a record written before the stamps existed, or
  a branch with no stamp (`warning_at`); a run that has not stopped (`stopped_at`).
  A live warning carries its `warning_at`. A `warning` survives a stop,
  so a consumer can tell a live warning from one a stopped run left behind by
  comparing the two times. A branch event that lands in the short drain window after the stop
  (trailing capturer diagnostics) is stamped when it arrives, so its `warning_at` can
  be a moment later than `stopped_at`. `stopped_at` is `null` while the recorder is
  alive, even if the file still holds the previous run's stopped record.
- **`newest_session_file`** scans `sessions/{pending,claimed,done,failed}` (not
  `.active/`) with a bounded entry count; `truncated: true` means the bound cut the
  scan. An empty queue or a scan failure is `value: null` with a `reason`.
- **`warnings.unparsed`** carries any `warning` text that is not branch grammar (for
  example the free-form note written while waiting for a permission prompt), so a
  record with a warning never shows an empty `warnings`. Every
  `warnings.branches.*.message` and `warnings.unparsed` is redacted as
  `display_uri` is: no `user:pass@` userinfo and no URI query string. Every
  occurrence of the caller's `STT_WS_TOKEN` value (stripped, 4 or more characters)
  in that text and in `errors[].reason` is replaced with `[redacted]`.
- **`onoats.commit_id`** comes from the installed distribution's `direct_url.json`
  `vcs_info.commit_id`. It is `null` (never absent) for any install without a VCS
  `direct_url.json` (PyPI, editable, local directory).
- **`init --categories` replaces the category set.** It regenerates the whole
  `config.toml` from a template, dropping unknown keys and comments; it is not an
  add-one operation. This command does not change that.
- **launchctl domain caveat.** `launchctl getenv` reports the calling process's
  bootstrap domain, so run `--app-view` from the GUI login session (Terminal, not
  ssh or a detached daemon) for it to see what Onoats.app sees. Under `--app-view`,
  a `view.launchctl` of `skipped:*` is the documented signal that the app-view values
  are unverified.
- **`--app-view`** builds the environment from an empty mapping: `HOME`, `USER`,
  `LOGNAME`, `TMPDIR` copied from the caller, `PATH=/usr/bin:/bin`, then the values
  `launchctl getenv` reports for a fixed allowlist of config env names, then the keys
  the app pins last (`AUDIO_SOURCE=socket`, `ONOATS_DATA_DIR=<data_root.app.value>`).
  A launchctl value for a pinned key is ignored and listed in `view.shadowed`.
  Nothing else from the caller's env passes. The app-rule values (`data_root.app`,
  `config_path.app`, `view.app_cli_path`) follow the app's own rules regardless of the
  flag. Env values are never printed, only `view.env_keys`.
- **`view.launchctl`** is `ok`, `skipped:<reason>` (`not-macos`, `launchctl-missing`,
  `allowlist-unavailable`), `skipped:partial:<keys-or-deadline>` (comma-joined keys
  whose read failed, plus `deadline` when the time budget ran out; values that were
  read are still used) under `--app-view`, and `not-requested` without it. A value
  longer than 4096 characters counts as a failed read and is not used, never
  shortened.
- **`view.app_cli_path`** is the CLI the app runs, in the app's order:
  1. the `cliPath` default in the app's defaults domain (`net.varunsingh.onoats`), with
     the source `defaults`. It is reported whatever is at that path, because the app uses
     it and shows "Recorder unavailable" itself. An empty `cliPath` counts as unset, and
     any other value is used verbatim (surrounding spaces are kept).
  2. the app's own runtime, with the source `managed`:
     `~/Library/Application Support/Onoats/runtime/current/venv/bin/onoats`, when
     `current` is a link to a plain `<version>-<8 hex digits>` name and that directory
     holds the file `.complete`. A file `.addons` there must be a readable regular file of
     at most 1 MiB. An outdated runtime is still reported.
  3. otherwise `null`: the app has no CLI and offers to install its own. A
     `~/.local/bin/onoats` is not reported, because the app does not run it. Always
     `null` when not on macOS.

  If `cliPath` could not be read, or is longer than 4096 characters, the order goes on
  with step 2 and the reason is listed in `errors`; the app may then run another CLI than
  the one reported. A missing `defaults` tool is a skip and adds no error.

## Key table

The parity test parses the first column of this table. `*` stands for a dynamic
object key (a warning branch key, or an array index for `errors`). Types are
informative; `path` is an absolute string, `timestamp` is `{iso, epoch}`.

| Key | Type | Notes |
|-----|------|-------|
| `schema_version` | int | JSON contract version, `2` |
| `data_root` | object | |
| `data_root.cli` | object | CLI rule over the caller's pre-apply env |
| `data_root.cli.value` | path | |
| `data_root.cli.source` | string | |
| `data_root.app` | object | app rule |
| `data_root.app.value` | path | |
| `data_root.app.source` | string | |
| `data_root.agree` | bool | path comparison rule |
| `data_root.used` | cli\|app | root the runtime blocks were read from |
| `data_root.legacy_env_used` | bool | `KODA_DATA_DIR` decided the CLI value |
| `config_path` | object | |
| `config_path.app` | object | |
| `config_path.app.value` | path | |
| `config_path.app.source` | string | |
| `config_path.recorder` | object | |
| `config_path.recorder.value` | path | |
| `config_path.recorder.source` | string | |
| `config_path.agree` | bool | |
| `category_set` | object | |
| `category_set.value` | array<string> | sorted |
| `category_set.source` | string | |
| `stt` | object | |
| `stt.service` | object | |
| `stt.service.value` | string | never null; `unknown` for a service onoats does not know |
| `stt.service.source` | string | |
| `stt.endpoint` | object | fixed key set |
| `stt.endpoint.kind` | uds\|tcp\|uri\|unresolved | |
| `stt.endpoint.path` | path\|null | `uds` only |
| `stt.endpoint.host` | string\|null | `tcp` only, text up to the last `@` dropped |
| `stt.endpoint.port` | int\|null | `tcp` only |
| `stt.endpoint.display_uri` | string\|null | `uri` only, redacted, text up to the last `@` dropped |
| `stt.endpoint.source` | string\|null | |
| `stt.endpoint.reason` | string\|null | `unresolved` only, free text |
| `stt.legacy_socket_present` | bool | `~/Library/Caches/pipecat-stt/stt.sock` |
| `recorder` | object | |
| `recorder.running` | bool | pid-authoritative, identity-checked |
| `recorder.pid` | int\|null | null unless running |
| `recorder.stopped_at` | timestamp\|null | first stop of the run |
| `status_file` | object | |
| `status_file.path` | path | |
| `status_file.mtime` | timestamp\|null | |
| `newest_session_file` | object | |
| `newest_session_file.value` | object\|null | |
| `newest_session_file.value.path` | path | |
| `newest_session_file.value.mtime` | timestamp | |
| `newest_session_file.value.truncated` | bool | |
| `newest_session_file.reason` | string\|null | why `value` is null |
| `warnings` | object | |
| `warnings.branches` | object | keyed by branch |
| `warnings.branches.*` | object | |
| `warnings.branches.*.message` | string | |
| `warnings.branches.*.warning_at` | timestamp\|null | when the message was set or changed |
| `warnings.branches.*.known` | bool | key is in the closed set below |
| `warnings.unparsed` | string\|null | |
| `onoats` | object | |
| `onoats.version` | string | |
| `onoats.commit_id` | string\|null | |
| `view` | object | |
| `view.app_view` | bool | |
| `view.env_keys` | array<string> | keys supplied, never values |
| `view.launchctl` | ok\|skipped:<reason>\|skipped:partial:<keys-or-deadline>\|not-requested | closed vocabulary |
| `view.shadowed` | array<string> | |
| `view.app_cli_path` | object\|null | `null` when the app has no CLI |
| `view.app_cli_path.value` | path | |
| `view.app_cli_path.source` | defaults\|managed | |
| `errors` | array<object> | always present |
| `errors.*.where` | string | one of the error locations below |
| `errors.*.reason` | string | |

## Warning branch keys

A closed set, pinned by a test against the producers: `mic` and `system` come from
capturer zero-run events only; `stt`, `stt-mic` and `stt-system` come from
`status.stt_branch` (STT recovery and connection). `system` means capturer zero-run only and never
matches `stt-system`; match keys exactly. An unknown key is reported as-is with
`known: false`.

| Branch | Producer |
|--------|----------|
| `mic` | capturer zero-run |
| `system` | capturer zero-run |
| `stt` | shared startup-preflight STT recovery; for `onoats bot-single`, every STT warning it has (it never writes the two below) |
| `stt-mic` | live mic STT recovery, or Deepgram disconnected, out of credit or refused |
| `stt-system` | live system STT recovery, or Deepgram disconnected, out of credit or refused; with diarization on, also a Deepgram request that failed, whose line is lost |

## Error locations

`errors[*].where` names the part of the report an error affected. The set is
pinned by a test against the code that emits it; consumers may match on it
exactly. New locations may be added within a version (additive-only), so treat an
unknown value as a generic error. `errors[*].reason` is free text.

| Where | Emitted when |
|-------|--------------|
| `status_json` | assembling the report itself failed |
| `data_root.app` | the app data root could not be resolved |
| `data_root.cli` | the CLI data-root rule failed, or (under `--app-view`) a caller config error decided `data_root.cli` |
| `config` | the config file is missing, unreadable or invalid |
| `config_path` | the config path could not be resolved |
| `stt.service` | the STT service setting could not be read, or names no service onoats knows |
| `stt.ws_socket` | `STT_WS_SOCKET` / `[stt].ws_socket` could not be read |
| `stt.ws_host` | `STT_WS_HOST` / `[stt].ws_host` could not be read |
| `stt.ws_port` | `STT_WS_PORT` / `[stt].ws_port` could not be read |
| `stt.ws_uri` | `STT_WS_URI` / `[stt].ws_uri` could not be read |
| `category_set` | the category set could not be read |
| `view.app_cli_path` | reading the app's `cliPath` default failed |
| `recorder` | the recorder liveness check failed |
