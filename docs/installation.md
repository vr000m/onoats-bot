# Installation

[Back to the project README](../README.md)

Choose the path that matches the platform and interface you want:

| Path | How to install | Works on |
|---|---|---|
| Downloaded app (installs its own recorder) | download `Onoats-X.Y.Z.zip` from the [release](#downloaded-app-installs-its-own-recorder) | Apple Silicon, macOS 14.4+ |
| Menu bar + native capture (recommended) | `make -C native setup` | Apple Silicon, macOS 14.4+ |
| CLI + native capture | `make -C native setup-cli` | Apple Silicon, macOS 14.4+ |
| CLI + PortAudio | `uv tool install 'onoats[portaudio]'` | Linux, Windows, Intel Mac, and older macOS |

The CLI is published on PyPI. The native macOS menu-bar app and capturer are not
on PyPI: either download the signed app from the GitHub release, or build it from
source.

## Downloaded app (installs its own recorder)

Each release from 1.9.0 can attach `Onoats.app` as a zip. It needs no checkout, no
Homebrew, no compiler and no PortAudio by design (see "Not tested" below). On first
run the app installs the recorder for you.

**Needs:** an Apple Silicon Mac on macOS 14.4 or later. The 1.9.0 check ran on macOS
27.2.1; 14.4 was not tested.

### Download and check

Download `Onoats-X.Y.Z.zip` and `Onoats-X.Y.Z.zip.sha256` from **Assets** on the
[Onoats release page](https://github.com/vr000m/onoats-bot/releases/latest). In
Terminal, change to the folder containing both files. For 1.9.0, run
`shasum -a 256 -c Onoats-1.9.0.zip.sha256`. Use the version you downloaded.
Continue only if it prints `Onoats-1.9.0.zip: OK` for your version.

To download from Terminal instead, run one of these in an empty folder. These
examples use 1.9.0.

~~~bash
gh release download v1.9.0 --repo github.com/vr000m/onoats-bot \
  --pattern 'Onoats-1.9.0.zip' --pattern 'Onoats-1.9.0.zip.sha256'
# or
curl -LO https://github.com/vr000m/onoats-bot/releases/download/v1.9.0/Onoats-1.9.0.zip
curl -LO https://github.com/vr000m/onoats-bot/releases/download/v1.9.0/Onoats-1.9.0.zip.sha256

shasum -a 256 -c Onoats-1.9.0.zip.sha256
~~~

### Open it

In Finder, open the verified ZIP, then move **Onoats.app** to **Applications**.
If you already have a copy, quit Onoats before replacing it. For an install into
your own `~/Applications` folder from Terminal, run the following next to the ZIP.

~~~bash
ditto -x -k Onoats-1.9.0.zip .
mkdir -p ~/Applications
mv Onoats.app ~/Applications/
~~~

Open Onoats from the folder where you moved it. Its signature uses a self-signed
certificate, and Apple has not notarized the app. If macOS says it can't verify
the developer or check the app, confirm you downloaded it from the official
release and the checksum passed. After the first open attempt, go to **System
Settings → Privacy & Security**. If **Open Anyway** is available, follow
[Apple’s first-open instructions](https://support.apple.com/en-us/102445). Stop
if macOS reports that the app is damaged or will harm your Mac.

### What the first run does

On first launch, click **Continue** in the **Set up Onoats** window. The
[setup guide](menu-bar.md#setup) walks through permissions and shows
[what each speech-to-text option downloads](menu-bar.md#what-each-speech-to-text-option-downloads).

<img width="492" src="../assets/screenshots/onoats-1.9.0-setup-welcome.png" alt="Set up Onoats shows Continue to begin setup and Not Now to defer it">

The app ZIP, recorder, and models come from these hosts.

- To install the recorder: `pypi.org`, `files.pythonhosted.org` and
  `releases.astral.sh` (the list is `native/runtime-hosts.txt`).
- To download the models for Whisper and for speaker labels: `huggingface.co` and
  `us.aws.cdn.hf.co` (the list is `native/model-hosts.txt`).
- To download the app itself: `github.com` and `release-assets.githubusercontent.com`.

The recorder goes into `~/Library/Application Support/Onoats/runtime`, which is not on
your `PATH`. **Settings → Diagnostics → Command line** shows the executable path.
To remove the runtime, quit the app and delete that folder.

Speaker labels with Whisper require MLX Whisper. With CPU Whisper, leave
**Speaker labels** off. See [speaker diarization](configuration.md#speaker-diarization-opt-in).

The app and its recorder have the same version. An app update installs the new recorder,
then deletes the old one, so going back means installing the older app.

### If you already run a command-line install

Replacing the app is not enough when `cliPath` names a recorder of another version. The
app then refuses to start and says which version it found. Either update that recorder
with every extra you use, or delete `cliPath` so that the app installs its own:

~~~bash
uv tool install --python 3.12 'onoats[macos]==1.9.0'
defaults write net.varunsingh.onoats cliPath "$(uv tool dir --bin)/onoats"
# or: use the app's own recorder instead
defaults delete net.varunsingh.onoats cliPath
~~~

The first command replaces the extras of the tool, so name each one you had, for
example `onoats[macos,diarization]`. A stale `~/.local/bin/onoats` is never run by the
app unless `cliPath` names it. See [Which `onoats` the app runs](#which-onoats-the-app-runs).

### Not tested

On macOS 27.2.1, the 1.9.0 ZIP downloaded in Chrome passed the checksum. The
app retained its quarantine mark after extraction, and Gatekeeper rejected it
in a policy assessment. A first launch via **Open Anyway** on a clean Mac
remains unverified.

The original release check used a Mac that already had Homebrew, PortAudio and
the Command Line Tools. It did not cover the Whisper or Deepgram first runs, the
Deepgram key field, a cancelled install followed by a retry, or the manual
`uv tool install` line above.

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

Most tests wait for timers and child processes, so add `-n 8 --dist worksteal` to run
the suite in 8 processes. For one test file, leave it out.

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
