# Configuration

[Back to the project README](../README.md)

`onoats init` creates the configuration directory under
`$XDG_CONFIG_HOME/onoats` (normally `~/.config/onoats`).

## Files

### `config.toml`

The main configuration contains:

- `[storage]`: `data_dir`;
- `[devices]`: the PortAudio inputs `mic` and `system`, each a device name or a number
  from `onoats devices`, 0 included. A blank value counts as not set. Anything else is not used, and onoats
  says so. `MIC_INPUT_DEVICE` and `SYSTEM_INPUT_DEVICE` go before these keys;
- `[audio]`: capture source and manual socket paths;
- `[stt]`: service, language, websocket endpoint, launchd label, and
  diarization (Settings writes `diarization` only after
  `onoats diarizer download` has put the model on disk);
- `[stt.deepgram]` and `[stt.whisper]`: the model for each service;
- `[speakers]`: render-time display labels;
- `[categories]`: allowed and default categories;
- `[tuning]`: recorder timing and buffering values; and
- `[app]`: native app settings such as `launch_at_login`.

`[stt]`, `[audio]`, `[storage]`, `[speakers]` and `[categories]` must be tables. A
setting such as `stt = "deepgram"` in place of `[stt]` stops what reads it with one line:

- `[stt]`, `[audio]` or `[storage]`: recording does not start;
- `[categories]`: recording with `--category` does not start;
- `[speakers]`: `onoats convert` stops; and
- any other command stops only if it reads that section.

`onoats init` replaces such a setting. `onoats status --json` goes on, and lists in
`errors` what it could not read.
`[devices]` and `[tuning]` that are not tables count as unset.

### `secrets.env`

This file has mode `0600` and stores STT credentials only:

~~~dotenv
DEEPGRAM_API_KEY=...
STT_WS_TOKEN=...
~~~

Onoats does not need or store LLM keys.

`onoats init` and `onoats deepgram-key set|status|remove` are the only writers of this
file; Settings in the menu-bar app uses the second. The key is read from standard input,
never from an argument. `deepgram-key` exits 0 when it saved or removed the key, 3 when
Deepgram refused the key (HTTP 401), 4 when the key could not be checked (use
`set --skip-check` to save it anyway) and 2 on a command the installed CLI lacks.

### `dictionary.txt`

Each `wrong: correct` line defines a conversion substitution applied when
rendering transcripts, regardless of STT backend. Other terms become live
recognition hints only with the Deepgram backend; Whisper and websocket STT
currently ignore vocabulary-only entries. Deepgram limits how many hints it
accepts, so with a long dictionary only the first terms are sent and the run log
says how many.

## Precedence

The general order is:

~~~text
CLI flag > process environment > config.toml or secrets.env > built-in default
~~~

An automation driver can inject `ONOATS_DATA_DIR`, `STT_SERVICE`, and
other values without editing the files. A non-empty but invalid environment
value still wins where the relevant option documents fail-closed or fallback
behaviour.

## Speech to text

`[stt].service` supports:

- `websocket`: a WebSocket speech-to-text server, such as a local model served by Pipecat Service Toolbar;
- `deepgram`: hosted Deepgram; and
- `whisper`: local Whisper-MLX on Apple Silicon.

The menu-bar app's **Speech to text** settings cover the service, WebSocket
endpoint, Deepgram key, language, and speaker labels. See [what each option
downloads](menu-bar.md#what-each-speech-to-text-option-downloads) if the app
manages its own recorder. Deepgram and Whisper each keep their own model setting.

~~~toml
[stt]
service = "deepgram"

[stt.deepgram]
model = "nova-3-general"

[stt.whisper]
model = "large-v3-turbo"
~~~

Both tables are optional. The values above are the defaults on Apple Silicon,
where Whisper runs on MLX; Whisper on a CPU defaults to `base`. `STT_MODEL`
overrides the selected service's model. The websocket server picks its own model.

An older `[stt].model` still works for a service without its own table. It is
ignored when the name clearly belongs to the other service, such as `nova-3` with
Whisper selected. A name with a `/`, such as `./my-model`, is always Whisper's. A
name that is not clearly one service's, such as `base` or a custom name, applies to
both. Rerunning `onoats init` replaces the key with the two tables, giving each
service the model it already uses, so an unclear name is written to both.

A Whisper model that is not on this computer is downloaded before recording starts.
This can take several minutes, and Onoats stops it after an hour. To stop it earlier,
press **Cancel** in the menu bar or Ctrl+C in the terminal. If the download fails, no
recording starts and you see the reason. A CPU model that comes without a
`tokenizer.json` also needs a small tokenizer file, from `openai/whisper-tiny` or, for
an English-only model, `openai/whisper-tiny.en`. It is downloaded in the same way.

`onoats init --stt-model` sets the model of the service named by `--stt`, else by
`STT_SERVICE`, else in the file. It is ignored for the websocket server.

`[stt].language` defaults to `"en"` and applies to every backend. Use `"auto"`
for detection on Whisper and websocket backends. Deepgram cannot detect the
language of a live stream: there `"auto"` selects its multilingual mode on
the general Nova-2 and Nova-3 models and Nova-3 medical, and English on others
such as `nova-2-meeting`. Use a code such as `"de"`: Whisper also accepts names
such as `"German"`, but Deepgram does not. Each Deepgram model has its own
[list of languages](https://developers.deepgram.com/docs/models-languages-overview).
With a name, or a language that the chosen model does not support, Deepgram gets
English and the run log has a warning. The other way round, `"multi"` on Whisper or
the websocket server means detection, and local Whisper detects the language, with a
warning, when it does not have the one you set. An English-only Whisper model on a CPU,
such as `base.en`, transcribes English whatever you set, also with a warning. For a model onoats does not know, such as a
custom one, any language that some Deepgram model supports is sent.

Before it records, onoats connects to Deepgram once. If Deepgram refuses for good,
because of a wrong key, an unknown model or a request it rejects, no recording starts
and you see the reason. If Deepgram cannot be reached, the recording starts and
onoats keeps trying.

If the connection to Deepgram drops, onoats keeps reconnecting for as long as the
recording runs and shows a warning until it is back. Speech during the outage is
not transcribed. If your Deepgram account is out of credit, the warning says so;
onoats keeps trying and reconnects once you add credit. It also keeps trying when
Deepgram is busy or down. If Deepgram refuses the connection for good during a
recording, for example because the key was revoked, onoats stops trying: fix the
setting, then stop and start the recording. With diarization on, the **them** side
works differently: see [Deepgram with diarization](#deepgram-with-diarization).

### Websocket endpoint

Configure a Unix socket:

~~~toml
[stt]
service = "websocket"
ws_socket = "~/Library/Caches/pipecat-stt/stt.sock"
~~~

Or loopback TCP:

~~~toml
[stt]
service = "websocket"
ws_host = "127.0.0.1"
ws_port = 9565
~~~

`ws_socket` outranks the host/port pair. `STT_WS_SOCKET`,
`STT_WS_HOST`, and `STT_WS_PORT` outrank the config file. With no explicit
endpoint, onoats uses a live legacy cache socket when available, otherwise
`127.0.0.1:9565`.

### launchd self-healing

Set `[stt].launchd_label`, or `STT_LAUNCHD_LABEL`, to let onoats request a
restart when the websocket server is unreachable at startup or drops during a
session.

The label must match:

~~~text
[A-Za-z0-9][A-Za-z0-9._-]{0,127}
~~~

Invalid labels are logged and treated as absent.

Onoats can bootstrap an unloaded matching user agent only from:

~~~text
~/Library/LaunchAgents/<launchd_label>.plist
~~~

The plist must:

- be a regular, user-owned file;
- not be group- or world-writable;
- contain the exact configured `Label`; and
- set `RunAtLoad=true`.

Onoats validates the file, then bootstraps from a private snapshot of the validated bytes (never the LaunchAgents pathname). It never infers a
launch agent from the endpoint port and never accepts an arbitrary plist path.
A successful bootstrap is the launch request; onoats does not immediately
kickstart a job that is already booting.

Recovery is reported after a successful STT handshake. The process-wide,
label-keyed kickstart cooldown resets only after a confirmed transcript event.

## Speaker diarization (opt-in)

Diarization labels speakers on the **them** channel:

~~~markdown
**Them (S1):** ...
**Them (S1 / S2, overlapping):** ...
~~~

The **me** channel is never diarized. Labels are per-run model slots, not
identities, and a downstream consumer must map them to names.

### Enable

Set:

~~~toml
[stt]
service = "websocket"  # or "whisper" or "deepgram"
diarization = true
~~~

Or export `ONOATS_DIARIZATION=1`. Accepted values are
`1/true/yes/on` and `0/false/no/off`, case-insensitively. A blank
environment value falls through to `config.toml`; any other non-empty value
wins, logs one warning, and disables diarization.

Diarization itself needs an Apple Silicon Mac. It works with these STT services:

- `websocket`;
- `whisper`, when it runs on MLX; and
- `deepgram`.

Anything else, such as Whisper on a CPU, is refused: `onoats bot` exits non-zero
at startup and names the service. `onoats bot-single` ignores the flag with a
warning.

Whisper with diarization was measured only on an M4 Max with `large-v3-turbo`.
On a slower Mac or with a larger model, labels may stop while transcription goes
on.

### Deepgram with diarization

With diarization on, the **them** side sends Deepgram one pre-recorded request for
each spoken segment instead of a live stream. The **me** side still streams.

- If a request fails, that line is lost, a warning appears and the next line is
  still tried. The warning clears once a line is answered. If the account is out
  of credit, the warning says so.
- If Deepgram refuses the key, model or request for good, that side stops
  transcribing: fix the setting, then stop and start the recording.
- Each request has a time limit of 10 seconds plus a quarter of the segment's
  length. When you stop, all unanswered requests share 8 seconds by default
  (`SHUTDOWN_DRAIN_TIMEOUT_SEC`), and the run log says how many segments were not
  transcribed. A second Ctrl+C ends them at once and keeps the lines already
  saved.
- Speech that is still going on when you stop is sent too, inside those same
  limits.
- These requests take their proxy from `wss_proxy`, then `https_proxy`, then
  `all_proxy`. If none of the proxy variables is set, they use the proxy named in
  the macOS settings.
- In three cases neither these requests nor the live stream use the proxy you have
  set up. Set `https_proxy` then, or the audio goes straight to Deepgram:
  - Any proxy variable is set, even only `no_proxy`. The macOS settings are then not
    read.
  - macOS gets its proxy from an automatic configuration (a PAC file or
    auto-discovery).
  - The only proxy is one for `http://` addresses: `http_proxy`, or in the macOS
    settings "Web proxy (HTTP)" without "Secure web proxy (HTTPS)". Deepgram's
    addresses are `https://`.
- The address of an HTTP proxy must begin with `http://` or `https://` and name a
  host, for example `http://proxy.example.com:3128`. With a wrong address, such as
  `proxy.example.com:3128`, `onoats bot` refuses to start and says how to fix it. If
  the address becomes wrong during a recording, the lines said meanwhile are lost,
  with a warning. These requests are never sent to a wrong address, and the next
  proxy is not tried.
- They cannot use a SOCKS proxy. If an HTTP proxy is set as well, they use that
  one. If SOCKS is the only kind set, `onoats bot` refuses to start and says so:
  set an HTTP proxy in `https_proxy` or turn diarization off. If the network
  changes to a SOCKS proxy during a recording, the lines said meanwhile are lost,
  with a warning.
- The live stream of the **me** side differs in two ways. It does not read
  `all_proxy`. And it takes a SOCKS proxy before `https_proxy`, but then fails: that
  needs the `python-socks` package, which onoats does not install.
- Apart from those three cases, they go straight to Deepgram only if no proxy is set,
  or if `no_proxy` or an exception in the macOS settings covers it. A proxy that
  cannot be used loses the line; the audio is not sent another way.
- The check before recording tests the live stream only. A custom model name that
  works there but not for pre-recorded audio shows up as the "stopped" warning.

### Install and cache the model

From a checkout:

~~~bash
uv sync --extra diarization
~~~

For a tool install:

~~~bash
uv tool install 'onoats[macos,diarization]'
~~~

Both commands remove the extras they do not name, so add any other you use, such as
`portaudio`.

For the native app built from source with an explicit CLI:

~~~bash
make -C native install EXTRAS=macos,diarization
~~~

A later plain `make -C native install` resets the installed extras to
`macos`.

The app-managed recorder includes the diarizer packages. Turn on **Speaker labels**
in setup or Settings to download the model if it isn't cached.

For a CLI install, download the weights before recording with speaker labels.
This fetches the same model as the app.

~~~bash
onoats diarizer download
~~~

`onoats diarizer status` says whether the model is already in the local cache, with no
network (`--json` for one line a program can read).

If the extra, weights, service packages or required STT ordering contract is
missing, startup fails before audio capture and prints the remediation.

### Labels and limitations

- The more active speaker appears first in an overlap label.
- Labels remain unique within one recorder run and can exceed `S8`.
- A slot idle for more than 20 minutes receives a new number when it returns.
  Tune this with `[stt].diarization_idle_remint_sec` or
  `ONOATS_DIARIZATION_IDLE_REMINT_SEC`. A wrapper can set
  `ONOATS_DIARIZATION_IDLE_REMINT_SEC_DEFAULT` to supply a fallback that applies
  only when neither of those is set. The effective value is written to each
  file's `session_meta` as `diarization_idle_remint_sec`.
- A speaker may split across slots, and quiet or overlapped speech may remain
  unlabelled.
- A line has no label if the diarizer heard somebody else for 0.1 seconds or more in
  the last second before the line's speech was detected. That audio is transcribed with
  the line, so the line may hold their words too. The words are always kept.
  Change the 0.1 seconds with `[stt].diarization_other_speaker_sec` or
  `ONOATS_DIARIZATION_OTHER_SPEAKER_SEC`. A wrapper can set
  `ONOATS_DIARIZATION_OTHER_SPEAKER_SEC_DEFAULT`, as for the 20 minutes above.
  - A higher value keeps more labels, but more lines can then hold a word from
    somebody else under the wrong name. A lower value does the opposite.
  - A value above 1 turns the check off, because no more than 1 second is looked at.
    A value that is not a number above 0 is ignored with a warning.
  - The default was measured on synthetic speech, not on real calls.
- Runtime failure is fail-open: onoats logs once and continues transcription
  without labels.
- Labelling can delay a them-channel line by about 1.5 seconds.
- A continuation flush can move a line still awaiting a label into the next
  session file.

The [queue contract](queue-contract.md) defines persisted `speakers`,
`overlap`, and diarization provenance.

## Audio source

Onoats supports two capture backends:

- `socket`: recommended on macOS 14.4+. The native capturer writes framed
  PCM16 from microphone and system audio to separate Unix sockets. This path
  does not import or enumerate PortAudio devices.
- `portaudio`: the cross-platform default. It needs the `onoats[portaudio]`
  extra; without it the recorder stops with an error that names the extra.
  System audio needs a loopback device such as BlackHole.

Select a source in `config.toml`:

~~~toml
[audio]
source = "socket"                        # "portaudio" | "socket"
mic_socket = "~/onoats/mic.sock"         # or ONOATS_MIC_SOCKET
system_socket = "~/onoats/system.sock"   # or ONOATS_SYSTEM_SOCKET
# capturer_nonce = "..."                 # or ONOATS_CAPTURER_NONCE
~~~

Leave `capturer_nonce` out unless your capturer sends one: the capturer must then send
exactly this value, even an empty one. Rerunning `onoats init` keeps these values.

Or use `AUDIO_SOURCE` and `onoats bot --source socket`. The CLI flag has
the highest precedence.

In normal socket mode the supervisor creates a private socket directory and
generation nonce, exports both socket paths, and launches
`ONOATS_CAPTURER_BIN`. The transport never reconnects itself; EOF, framing
failure, read-idle timeout, staging failure, and consumer stall are fatal to
that session.

The [audio-socket contract](audio-socket-contract.md) defines framing,
handshake, endianness, backpressure, and versioning. Use the
[BlackHole guide](blackhole-fallback.md) for the PortAudio fallback.

## Data location

The default data root is:

~~~text
$XDG_DATA_HOME/onoats
~/.local/share/onoats
~~~

Its main paths are:

~~~text
sessions/{pending,claimed,done,failed}/
.active/
transcripts/{category}/{date}/
~~~

Set `[storage] data_dir`, `ONOATS_DATA_DIR`, or:

~~~bash
onoats init --data-dir ~/some/other/root
~~~

Keep the data directory path at most **75 bytes** (UTF-8, after `~`
expansion). The recorder's control socket lives at
`<data_dir>/.active/onoats-control.sock`, and macOS limits a Unix-socket path to
103 bytes; with a longer data directory, Start fails (non-zero exit) with
"control socket path exceeds Darwin's sockaddr_un limit; configure a shorter
ONOATS_DATA_DIR", and `onoats flush`/`onoats stop` fail the same way.

### Sharing a queue

Point `data_dir` at another worker's queue root:

~~~bash
onoats init --data-dir ~/koda-data
onoats bot
~~~

Onoats then writes sessions to `~/koda-data/sessions/pending/`. Let only
one consumer drain that queue. Do not run `onoats convert` against the same
root while another worker claims pending files.

Run only one recorder against a given data root. The recorder holds an atomic
single-instance lock for its entire lifetime.

## Native app

`[app].launch_at_login` is read by Onoats.app, not Python. Accepted TOML
values are `true` and `false`; quoted equivalents normalise to the same
value. Omission performs no action. Invalid values appear as warnings.

The app checks the setting at launch. Explicit `false` unregisters the login
item. There is no menu toggle; edit `config.toml`, relaunch the app, and
approve it in **System Settings → Login Items** if macOS requires approval.

## Audio heartbeat

The recorder warns when both audio branches stay silent for longer than a
threshold. The default is 120 seconds. Set the threshold with
`[tuning].audio_heartbeat_sec` or an environment variable. From
highest to lowest, the settings are:

1. `ONOATS_AUDIO_HEARTBEAT_SEC`;
2. `AUDIO_HEARTBEAT_SEC` (the older name, still honoured);
3. `[tuning].audio_heartbeat_sec`; and
4. the built-in 120 seconds.

A setting counts only when it is a finite number above zero. Otherwise the next
setting applies, so `0` never disables the heartbeat: `onoats init` writes
`audio_heartbeat_sec = 0.0` into a new config, and it means "use the default".
On a rerun it keeps a number already in the file, including one the recorder
skips (`nan`, `inf`, zero or negative), rewrites a numeric string as a number,
and turns a value that does not parse as a number into `0.0`. It
never copies the environment's value. A value that is not a finite number logs
one warning and is skipped. The recorder reads the threshold once at Start. A threshold at or above the silence timeout is
clamped to half of it.

## Silence timeout and segment hints

The silence timeout resolves from `SILENCE_TIMEOUT_SEC`, then
`[tuning].silence_timeout_sec`, then the built-in 300 seconds. The gap that
writes a `silence_gap` hint into the transcript resolves the same way from
`SEGMENT_HINT_THRESHOLD`, then `[tuning].segment_hint_threshold`, then 120
seconds. For either, a number that is not finite or not above zero logs one
warning and the default applies (it does not fall through to the next setting).
Text that is not a number and a boolean are ignored without a warning, and so is
a `[tuning]` that is not a table (an environment variable still applies in that
case); the default applies. `onoats init` keeps the number already in the file on
a rerun and never copies the environment's value. The recorder reads both once
at Start.

## Shutdown timing

Two runtime-only environment values control graceful shutdown:

- `SHUTDOWN_DRAIN_TIMEOUT_SEC` defaults to `8.0`; and
- `SHUTDOWN_CANCEL_TIMEOUT_SEC` defaults to `2.0`.

The first signal drains the pipeline so a final in-flight transcript can land
before rotation. If draining stalls, onoats asks the pipeline to cancel. Speech
already queued may still be transcribed first, so the stop can take longer than
the two values together. The second value limits only the cancel step itself. In
the menu-bar app, a stop that is still running after 30 s ends with exit code 1.

Speech that is still going on when you stop is transcribed too, with every
speech-to-text service and on both sides. Speech that began less than about 0.2
seconds before the stop is not: onoats does not yet count it as speech.
