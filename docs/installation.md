# Installation

[Back to the project README](../README.md)

Choose the path that matches the platform and interface you want:

| Path | Command after cloning | Works on |
|---|---|---|
| Menu bar + native capture (recommended) | `make -C native setup` | Apple Silicon, macOS 14.4+ |
| CLI + native capture | `make -C native setup-cli` | Apple Silicon, macOS 14.4+ |
| CLI + PortAudio | `uv tool install 'onoats[portaudio]'` | Linux, Windows, Intel Mac, and older macOS |

The CLI is published on PyPI. The native macOS menu-bar app and capturer are
built from source and are not distributed through PyPI.

## Menu bar and native capture

### Prerequisites

Install the Xcode Command Line Tools and uv:

~~~bash
xcode-select --install
curl -LsSf https://astral.sh/uv/install.sh | sh
~~~

Open a new shell, or follow uv's PATH instructions, before continuing.

### Install

~~~bash
git clone https://github.com/vr000m/onoats-bot.git
cd onoats-bot
make -C native setup
~~~

`setup`:

1. creates or reuses the local signing certificate;
2. builds and signs the native capturer and **Onoats.app**;
3. installs the app in `~/Applications`;
4. installs the CLI in `~/.local/bin` and points the app at it (its `cliPath` setting); and
5. runs `onoats init` for guided configuration.

Launch `~/Applications/Onoats.app` through Finder, Spotlight, or
LaunchServices. A GUI launch matters because macOS grants microphone and system
audio permission to the app, not to the terminal.

The first Start requests **Microphone** and **Screen & System Audio Recording**
permission. Onoats triggers the system-audio prompt before opening the recorder
sockets and extends the startup wait while the prompt is visible.

### Update

After `git pull`, rebuild and reinstall with the same extras selected for the
current installation:

~~~bash
# Standard native installation
make -C native install EXTRAS=macos

# Native installation with speaker diarization
make -C native install EXTRAS=macos,diarization
~~~

`install-cli` replaces the managed tool environment, so omitting a previously
selected extra removes it. The native installation has no PyAudio; add `portaudio`
to `EXTRAS` if you also use `onoats devices` or record through PortAudio. Do not use
`uv tool install 'onoats[portaudio]'` for that: it replaces the CLI of your checkout
with the PyPI release.

### Which `onoats` the app runs

The app runs the `onoats` that its `cliPath` setting names. `make -C native setup`,
`install` and `install-cli` set it to `~/.local/bin/onoats`. If you installed the CLI
another way, set it yourself:

~~~bash
defaults write net.varunsingh.onoats cliPath "$(uv tool dir --bin)/onoats"
~~~

Without `cliPath` the app installs and runs its own copy, in
`~/Library/Application Support/Onoats/runtime`, and never looks for
`~/.local/bin/onoats`. To go back to that copy:

~~~bash
defaults delete net.varunsingh.onoats cliPath
~~~

The app's own copy is not on your `PATH`. To use it in a terminal, for example for
`onoats status`, `onoats stop` or `onoats flush`, link it once. The link follows app
updates:

~~~bash
mkdir -p ~/.local/bin
ln -s "$HOME/Library/Application Support/Onoats/runtime/current/venv/bin/onoats" ~/.local/bin/onoats
~~~

Remove the link before you install a CLI with `uv tool install` or `make`.

See [Setup](menu-bar.md#setup) for what it installs.

### Signing and configuration

The setup and install targets reuse the signing identity and preserve an
existing configuration. See the [native build and release guide](../native/README.md)
for signing, exact-byte staging, smoke, rollback, and TCC details.

## Native capture without the menu bar

Use the same prerequisites, then:

~~~bash
git clone https://github.com/vr000m/onoats-bot.git
cd onoats-bot
make -C native setup-cli
~~~

The target installs the CLI and signed capturer without installing the app. It
prints the exact command for a session, equivalent to:

~~~bash
AUDIO_SOURCE=socket \
ONOATS_CAPTURER_BIN=/path/to/onoats-bot/native/build/onoats-capturer \
onoats bot
~~~

When launched from a terminal, macOS attributes microphone and system-audio
permission to that terminal app.

## CLI and PortAudio

This is the cross-platform path and needs no Swift compiler, signing
certificate, or native app.

PyAudio has no prebuilt wheels for Linux or macOS, so install PortAudio first:

~~~bash
sudo apt-get install -y portaudio19-dev   # Debian or Ubuntu
brew install portaudio                    # macOS
~~~

Then install the CLI:

~~~bash
uv tool install 'onoats[portaudio]'
onoats init
~~~

From a development checkout:

~~~bash
git clone https://github.com/vr000m/onoats-bot.git
cd onoats-bot
uv tool install --editable '.[portaudio]'
onoats init
~~~

A plain `uv tool install onoats` installs no PyAudio, so it needs no PortAudio.
The default audio source is `portaudio`, and without PyAudio the recorder then
stops with an error that names `onoats[portaudio]`. To record with a plain
install, use the native capture path: the menu-bar app, or
`AUDIO_SOURCE=socket` with the native capturer. Neither a reinstall
nor `uv sync` keeps an extra you leave out, so repeat any you already use, for
example `uv tool install --reinstall 'onoats[portaudio,macos]'`.

PortAudio can capture a microphone directly. Capturing system audio needs a
loopback device and routing; follow the [BlackHole fallback guide](blackhole-fallback.md)
on macOS.

## Optional extras

| Extra | Purpose | Platform |
|---|---|---|
| `portaudio` | PyAudio capture (needs the system PortAudio library) | Any |
| `macos` | Whisper-MLX and Kokoro | Apple Silicon |
| `diarization` | them-channel speaker diarization | Apple Silicon |

Install extras with the tool:

~~~bash
uv tool install 'onoats[macos]'
uv tool install 'onoats[macos,diarization]'
~~~

Each command removes the extras it does not name, so add any other you use, such as
`portaudio`.

Or synchronise them in a checkout:

~~~bash
uv sync --extra portaudio
uv sync --extra portaudio --extra macos
uv sync --extra portaudio --extra macos --extra diarization
~~~

A development checkout needs `--extra portaudio` to run the whole test suite,
because some tests import the real PortAudio transport. On Apple Silicon it needs
`macos` and `diarization` too:

~~~bash
# Linux, Windows or an Intel Mac
ONOATS_REQUIRE_PORTAUDIO=1 uv run --extra portaudio pytest

# Apple Silicon
ONOATS_REQUIRE_PORTAUDIO=1 \
uv run --locked --extra portaudio --extra macos --extra diarization pytest
~~~

With `ONOATS_REQUIRE_PORTAUDIO=1` a missing PyAudio fails those tests instead of
skipping them; without it they skip.

The baseline package is MLX-free and PyAudio-free. It supports Deepgram and
`pipecat-local-stt-server` over TCP without Apple-specific dependencies.

## Version and the Whisper model

`onoats --version` prints `onoats X.Y.Z` and exits.

With the Whisper service (the default when `[stt].service` is unset), the model
is a Hugging Face download. `onoats model status` says whether it is in the local
cache (add `--json` for one line, `{"schema":1,"service":"whisper","repo_id":...,
"cached":...}`) and `onoats model download` fetches it. The recorder downloads a
missing model at Start anyway; these commands let you do it first. Any other
service exits 2: only Whisper has a local model. On Apple Silicon, Whisper needs
the `macos` extra; without it both commands exit 1 and say so, because the recorder
would not start either. On other platforms both commands accept only
faster-whisper's size names, such as `base` or `large-v3`; any other model setting,
a local model folder included, also exits 2. If `config.toml` cannot be read, or its
`stt` is not a table, both exit 1 instead of answering for the default model.

## Platform support

| Capability | Linux / Windows / Intel Mac | Apple Silicon Mac |
|---|---|---|
| PortAudio capture | ✅ `portaudio` extra | ✅ `portaudio` extra |
| Deepgram | ✅ baseline | ✅ baseline |
| Local STT over TCP | ✅ baseline | ✅ baseline |
| Local Whisper-MLX | — | ✅ `macos` extra |
| Kokoro TTS | — | ✅ `macos` extra |
| Native system audio | — | ✅ macOS 14.4+ |
| Speaker diarization | — | ✅ `diarization` extra |

On macOS 14.4+, native capture uses a Core Audio process tap and two Unix
sockets, so it needs no virtual-audio driver. On older macOS and other
platforms, use the PortAudio path with an appropriate loopback device.

## Next steps

- Configure STT, storage, and audio in the [configuration guide](configuration.md).
- Learn the app controls in the [menu-bar guide](menu-bar.md).
- Integrate another consumer through the [queue contract](queue-contract.md).
