# Changelog

All notable changes to onoats are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

All listed versions — including the reconstructed pre-0.9 era — are licensed
under BSD-2-Clause (see [LICENSE](LICENSE)).

Versions before 0.9.0 were never published or tagged; they are reconstructed
retrospectively from the merged-PR history (nothing was ever distributed, so
no backdated tags exist). PR numbers `#1`–`#7` refer to this repository;
older history predates the extraction and is cited by merge-commit SHA.
Annotated tags exist from `v0.9.0` forward.

## [Unreleased]

### Added

- **Install Onoats from a disk image and update it from the menu bar.** Drag the app into Applications once. The signed release checks daily by default and asks before downloading an app update or updating the managed recorder.
  - Version 1.9.0 users need one manual download and copy to get the updater.
- **The install docs cover the downloaded app.** `docs/installation.md` has a "Downloaded app" section: requirements, how to download and check the app package, what the first run does and contacts, and what to do when an older command-line install is set as `cliPath`. The README links to it.
  - `AGENTS.md` and `native/README.md` now describe the release sequence for maintainers: a draft first, the upload script, the clean-machine smoke, then publish and verify the live update feed and download.
  - Not tested for 1.9.0 and stated as such in the docs: a first open of a browser download (quarantine), an install on a Mac without Homebrew, PortAudio and the Command Line Tools, and the Whisper and Deepgram first runs.

### Fixed

- **Installing `onoats[macos]` with uv works again.** The install stopped with "Failed to build `llvmlite`". The recorder that Onoats.app installs for itself was not affected.
  - The `macos` extra now asks for `numba>=0.61.0`. `mlx-whisper` names no version, so with numpy 2.6 uv chose numba 0.53.1, which does not build on Python 3.12. For 1.9.0, add `--with 'numba>=0.61'` to the command.

## [1.9.0] - 2026-12-29

### Added

- **Onoats.app installs its own recorder.** The app no longer needs a separate command-line install: a setup window asks where to keep recordings and which speech-to-text service to use, installs the recorder after you agree, and then tests your microphone and the sound of your Mac.
  - The app carries a pinned `uv` and hashed package lists, and installs into `~/Library/Application Support/Onoats/runtime`. It puts nothing on your `PATH`. Each app version has its own runtime: after an app update, Start is refused until you update the runtime, and the old one is deleted once the new one works and nothing uses it.
  - Whisper is an extra install, offered in setup and when you pick Whisper in Settings. Its model and the speaker-labels model are separate downloads.
  - Before each Start the app checks the recorder's version and, for Whisper, that the model is there. The panel says what is missing and has a button for it. It also says when Deepgram has no key, and when the `onoats` you set in `cliPath` has another version than the app or lacks its Whisper model; these are notices, and Start stays available.
  - Settings shows whether the Whisper model is downloaded and can download it. Diagnostics shows the state of the app's runtime.
  - The permissions step runs the recorder's own audio capture for five seconds, saves nothing, and opens the right page of System Settings for a side it did not hear. Settings opens it again (**Test Microphone and Mac Sound…**).
  - An unfinished or cancelled install is never used. Quitting the app ends it, except in its last step, which Quit waits for. The app does not use `HF_ENDPOINT`: to download a model from a Hugging Face mirror, run `onoats model download` in a terminal.
  - New: `RuntimeInstaller`, `SetupModel`, `PermissionsModel`, `CommandLineChecks`, and the capturer's `--levels` mode. `native/README.md` says how to change the pinned `uv` and the package lists.
- **`onoats --version` prints the installed version.** The output is one line, `onoats X.Y.Z`, so a script or the menu-bar app can read it.
  - Only `onoats --version` on its own does this; with anything else on the line, or shortened, it is a usage error (exit 2), except that `--help` still prints help. It reads `importlib.metadata` before any config or heavy import, and `tests/test_release_meta.py` pins it to the `pyproject.toml` version.
- **`onoats model status` and `onoats model download` check and fetch the Whisper model.** `status` says whether the model is already downloaded (`--json` gives one line the app can read), and `download` fetches it before you record.
  - Whisper only: another STT service exits 2 with no output on stdout. `status --json` is `{"schema":1,"service":"whisper","repo_id":...,"cached":...}`. Both import neither pipecat, `onoats.runtime` nor `mlx_whisper`.
  - On the CPU path `repo_id` is faster-whisper's own repo for a size name (`stt/whisper_model.py` `CPU_REPO_IDS`, pinned to `faster_whisper.utils._MODELS`). A configured name that is not one exits 2 with one fixed stderr line and empty stdout, and a service name that is not `whisper`, `websocket` or `deepgram` is never echoed, because a pasted key can land in either setting. A failed `download` writes only its one error line, no progress line.
  - On Apple Silicon without `mlx-whisper` both exit 1 and name `onoats[macos]`, because the recorder refuses that Start (`whisper_model.mlx_required`).
  - Nothing that `huggingface_hub` prints or raises is shown, only the type of its error, because its text can hold the value of an `HF_` setting and a token can be pasted into the wrong one. `onoats diarizer status` and `download` follow the same rule (`stt/hf_hub.py`).
  - They call `whisper_download.model_folder` and `ensure_whisper_model`, so the recorder's start check and the commands share one file-set check and one download environment (`whisper_download._download_env`, which now sets `HF_HUB_DISABLE_XET=1` for a download at Start too, unless you set it, because hf_xet can stall behind a custom root certificate). The name-to-repo table moved from `runtime._MLX_MODEL_MAP` into the leaf `stt/whisper_model.py`, and an unknown model name now logs a warning, without the name, that the default is used (before, it fell back silently).
  - They read a checkout's `src/.env` as the recorder does (`config.load_dev_env`). A `config.toml` that cannot be read, or whose `stt` is not a table, exits 1 with one line and empty stdout: the default model would be one you did not choose. Only a file that does not exist means no config.
  - A download that was killed starts over: `onoats model download` and `onoats diarizer download` first delete that model's partial files, if nothing changed them for an hour (`hf_hub.remove_old_partials`).
  - A folder in the working directory with the model's name exits 2: the recorder loads that folder, so nothing can be said about the Hugging Face model. Ctrl+C ends either command with one line and exit 130.
- **Pick your speech-to-text service, model, language and speaker labels in Settings.** The menu-bar app's Settings now lists the toolbar's ready WebSocket models, takes a Deepgram key, offers a language menu that matches the service and model, and switches speaker labels on once the model is downloaded.
  - A toolbar pick writes `[stt].ws_host` and `[stt].ws_port` only. Stopped models are greyed ("start it in the toolbar"); with no toolbar there is an address field. Notes appear when `ws_socket`, `ws_uri`, `STT_WS_*` or `launchd_label` outrank the pick, and the app edits none of them.
  - The Deepgram key goes to `onoats deepgram-key` on standard input only, is cleared from the field at once and is never logged. A key Deepgram refuses is not saved; one that cannot be checked can be saved without a check. Replace and Remove appear once a key is saved.
  - Speaker labels run `onoats diarizer status --json`, then `onoats diarizer download` (Cancel ends it), and write `[stt].diarization` only after the model reads as cached. The language menu writes `[stt].language`.
  - "Changes apply on next Start" in Settings now shows only while a recorder is running.
  - New: `onoats deepgram-key set|status|remove`, `onoats diarizer status|download`, `deepgram_proxy` (one proxy rule shared with diarized Deepgram), `SessionProcess` (one spawn runner; Quit ends and waits for its children), `ToolbarModels` (loopback `ws://` endpoints only), `SttLanguages` (tables pinned to Python by `tests/test_native_contract_parity.py`).
- **The run log now says why a spoken line got no speaker label.** With diarization on, short lines such as "Yeah." or "Mm-hmm." are often left unlabelled; the run log now gives the rule that fired for each, and a total when the session ends.
  - Per line (DEBUG): the reason, whether the diarizer had caught up (`caught_up`) and whether the line's hold had run out (`at_deadline`), both as of the moment the label was decided. At the end of the session (INFO): lines unlabelled, how many were 1-2 words, lines labelled, and a count per reason. Each delivered line is counted once, including lines forwarded unlabelled because diarization degraded (`degraded`), carried no span (`unstamped`) or arrived after shutdown began (`closed`), and lines whose label lookup raised (`label_error`).
  - `DiarizationTimeline.label_for_reason` returns `(label, why)` with `why` as `<code>: <numbers>` (`not_ready`, `empty_window`, `low_coverage`, `bad_rows`, `no_active_frames`, `no_mapped_slot`, `margin`, `other_speaker_before`). The log carries window length, coverage, peak or lead, active frames and the word count, never transcript text.
- **One command to smoke-test and install a signed build.** After `make -C native rebuild`, `native/release_install.sh` records the smoke and installs the same bundle, and puts your `config.toml` back after a failure or Ctrl-C.
  - It makes the release identity, swaps `[storage].data_dir` for a throwaway directory while the smoke records (writing through a symlinked `config.toml`), then runs `install-staged` with the receipt. It refuses an unsigned bundle, a dirty git tree, a running Onoats, or a config without exactly one `data_dir` line. A leftover `config.toml.bak-smoke` from an interrupted run, or any argument, stops it before it touches anything. It edits only `[storage].data_dir`, keeps any other change you make to `config.toml` while the smoke runs, and keeps the throwaway directory if the smoke did not finish (a recorder may still be using it).
  - It installs with `ONOATS_INSTALL_ROLLBACK_APPROVED=0`, so no rollback record is published; use the rollback-capable command in `native/README.md` for that.
  - If `install-staged` refuses because an old backup or a deleted build is still registered with LaunchServices, it unregisters those entries (the files stay) and retries the install once. It never unregisters the staged bundle or the install destination, or an existing app that is not Onoats (it says which it skipped and why), and when the install still fails it exits with `make`'s status instead of a flat 1.
- **A script that attaches the signed app to a draft release.** `native/release_upload.sh vX.Y.Z` checks that the tree is at the tag and that the app you built has the tag's version and the pinned signature, zips it with a SHA-256 file and uploads both to a draft GitHub release; `--dry-run` does everything but upload.
  - Gates, in order: tag shape, tools resolve, app version equals the tag and the app holds every file and the tag's package lists, `HEAD` is the tag and the tree is clean, `codesign --verify --deep --strict` and the pinned `uv` inside, the designated requirement equals the tracked `native/release-requirement.txt`, and `gh` is logged in with a draft release holding neither asset. The zip is unpacked and re-verified (same cdhash, nothing outside `Onoats.app`, no `._*` or `__MACOSX` entry) before the checksum is written, and the draft is checked again right before upload.
  - It ignores the caller's `PATH`, calls tools by absolute path, never overwrites or deletes an asset. `--selftest` (first argument only) is the one way to swap tools, and `gh` then comes only from a recording `fake-gh` fixture. `native/README.md` ("Publishing the signed build") holds the hand-typed fallback commands.
- **Install steps for the downloaded app.** [Downloaded app](docs/installation.md#downloaded-app-installs-its-own-recorder) says how to get `Onoats.app` from the release, check it and open it, and what the first run does.

### Changed

- **The data folder picker refuses folders that would not work.** It rejects a read-only folder, one whose path is too long for the recorder, and the folder of Onoats's own runtime.
- **Onoats.app no longer runs `~/.local/bin/onoats` by itself.** It runs its own recorder, unless you name another one. `make -C native install` and `setup` do that for you; if you installed the command-line tool another way, run `defaults write net.varunsingh.onoats cliPath "$(uv tool dir --bin)/onoats"`.
  - `defaults delete net.varunsingh.onoats cliPath` goes back to the app's own recorder. A `~/.local/bin/onoats` stays where it is.
- **`onoats status --json` is now `schema_version` 2.** A program that reads it and accepts only version 1 needs an update.
  - One key changed: `view.app_cli_path` is `null` when the app has no recorder to run, and its sources are `defaults` and `managed` (`docs/status-json-contract.md`).
- **A plain `uv tool install onoats` no longer installs PyAudio, so it needs no PortAudio.** If you record through PortAudio, install `onoats[portaudio]` (add any extras you already use). A bare install that still records through PortAudio now stops with an error that names the extra.
  - `make -C native install` has no PyAudio either: add it with `EXTRAS=macos,portaudio`, not with `uv tool install 'onoats[portaudio]'`, which replaces the checkout's CLI with the PyPI release.
  - `onoats init` on such an install no longer stops: it skips the device step with one line that says how to install `onoats[portaudio]`, leaves any saved or `--mic`/`--system` names unchecked and writes the config. A saved device index stays a number, and a saved value of any other type is dropped with a note. A name that only `MIC_INPUT_DEVICE` or `SYSTEM_INPUT_DEVICE` gives is not written. `onoats bot` and `bot-single` check for PyAudio before the speech-to-text check, so a bare install never downloads a model only to be refused, and print the refusal as one line (`audio_devices.PortAudioMissingError`; the status file keeps fixed text). A PyAudio that is installed but cannot load (usually the system PortAudio library) is reported as that, not as missing.
  - Every message that names an extra to install now also says how to install PortAudio first where PyAudio needs it, by platform, and has the commands for an install from PyPI and from a checkout (`_install_advice.install_advice`).
  - `pipecat-ai[local]` moved out of the base dependencies into a new `portaudio` extra; the socket (native capturer) path never needed it. `dual._build_portaudio_transports` and `__main__._record_single` check for PyAudio first (`audio_devices.require_portaudio`), and so does `onoats devices`.
  - The four workflows that install PortAudio on ubuntu sync `--extra portaudio` and set `ONOATS_REQUIRE_PORTAUDIO=1`, so the PortAudio tests fail instead of skipping when PyAudio is missing. The local full-suite command gains `--extra portaudio` (`AGENTS.md`).
  - Three dependency groups (`runtime-base`, `runtime-diarization`, `runtime-whisper`) hold the package sets of the app's managed runtime. They are not in the wheel, so the published package and its extras do not change.
- **onoats now needs pipecat 1.19 or newer.** An install or upgrade brings it in by itself; only a setup that holds pipecat at an older release has to move.
  - The range is `pipecat-ai>=1.19.0,<2.0.0`, up from `>=1.3.0`. The recorder's Deepgram reporting and start check, and the managed runtime, need 1.19.
- **Speaker labels now work with Whisper and Deepgram, not only the websocket server.** Whisper needs Apple Silicon, and Deepgram then gets the other side's audio one spoken segment at a time while your side still streams. If the diarizer hears somebody else just before a line, that line now has no label instead of a wrong one.
  - A segment holds up to 1 s of audio from before the detected start of speech. If the diarizer hears speakers there whom the label does not name, for 0.1 s or more in total, the line keeps its words and loses its label (`other_speaker_before` in the run log). In synthetic calls with two voices, 4 of 312 lines lost their label this way in ordinary turn-taking, and 2 of those labels were wrong. Of 78 lines that did hold another voice's short or quiet sound, 46 lost the label; in the others the diarizer mostly did not hear a second speaker.
  - `[stt].diarization_other_speaker_sec` or `ONOATS_DIARIZATION_OTHER_SPEAKER_SEC` changes the 0.1 s. A higher value keeps more labels but lets more wrong ones through, and a value above 1 turns the check off. `onoats init` keeps the setting, and the run log names the value in its total at the end of the session.
  - Whisper with diarization was measured only on an M4 Max with `large-v3-turbo`: on a slower Mac or with a larger model, labels may stop while transcription goes on. Whisper on a CPU is refused at startup.
  - With diarized Deepgram, a request that times out or gets a server error loses that line only, and the warning clears once a line is answered. If Deepgram refuses the key or model, transcription of the other side stops until you stop and start the recording. Each request has its own time limit (10 s plus a quarter of the segment), and at Stop all unanswered requests share 8 s by default; a second Ctrl+C ends them at once.
  - Diarized Deepgram never bypasses a proxy that it finds. It takes `wss_proxy`, then `https_proxy`, then `all_proxy`. Like the live stream, it reads the macOS settings only if no proxy variable is set, not even `no_proxy`, and it does not see an automatic proxy configuration there (a PAC file or auto-discovery). Nor does either side use a proxy that is only for `http://` addresses: `http_proxy`, or "Web proxy (HTTP)" in macOS. In all three cases set `https_proxy`, or the audio goes straight to Deepgram. It cannot use a SOCKS proxy: if that is the only kind set, Start fails and says so, and if the network changes to one during a recording, those lines are lost with a warning.
  - The address of an HTTP proxy must begin with `http://` or `https://` and name a host. With a wrong one, such as `proxy.example.com:3128` or a mistyped `htttps://`, Start fails and says how to fix it. If it becomes wrong during a recording, nothing is sent and those lines are lost with a warning. One function, `_env_proxy`, decides for both.
  - These requests never follow a redirect, and an error on the way through a proxy is logged with fixed text, because aiohttp's own can quote the proxy password. An HTTP error reaches the pipeline without its request headers, which hold the API key. `aiohttp` is now a declared dependency; pipecat already installs it.
  - The stamped classes are `WebSocketSTTService`, `RecorderWhisperSTTServiceMLX` and `RecorderDeepgramSegmentedSTTService`, all through `SegmentSpanMixin`. The preflight checks the chosen service's class, also that it takes each span once and leaves the span data to the mixin, and the pipecat drift workflow checks all three. A pipecat that no longer sends Deepgram's pre-recorded requests through the method that holds the time limits is refused too.

### Fixed

- **Ctrl+C at the very start or end of a model download no longer prints a Python warning or traceback.** `onoats model download` and `onoats diarizer download` could print one after their stop line, or instead of it.
  - The interrupt came while `asyncio.run` built its loop and its task, before it handles SIGINT, or while it closed the loop. `_event_loop.run_command_coroutine` now handles SIGINT itself for that whole time: an interrupt during the setup is noted, and the download does not start; one after the download has ended is noted until the loop is closed. One in the last instant before the download can still let it begin, and then stops it. Then the command always stops as interrupted, also when asyncio failed or the download had just finished. A second Ctrl+C ends a setup or a cleanup that hangs.
  - Found by sending a real SIGINT at random moments of the start. `tests/test_ctrl_c_before_coroutine_starts.py` sends one at steps of asyncio's own setup, in both commands, and one at every line that the helper and asyncio run. `onoats init`'s `asyncio.run` is not a Ctrl+C command and is unchanged.
- **The first recording no longer fails while macOS asks for the microphone.** Onoats used to give up after 10 seconds; it now waits for your answer, up to two minutes for each prompt, and then starts recording.
  - The capturer sends `waiting-for-permission` with `branch=mic` when the microphone status is not determined, and each announced prompt extends the supervisor's socket wait by 120 s. The status file names the prompt that was not answered.
- **Logging out or pressing Command-Q now stops your recording properly.** Both, and AppleScript, now run the same Quit as in Settings. The app stays open if the cleanup takes too long.
- **With two audio inputs of the same name, the one you choose is the one recorded.** Choosing the second one in `onoats init`, or when `onoats bot` asks, saved its name, and the next recording used the first. `onoats init` now saves its number, and `onoats bot` asks again.
  - `audio_devices.name_leads_to` decides it, and also catches a name that is a number. All other devices are still saved by name. A number can change when a device is connected or removed, so `onoats init` says that it saved one, and `onoats bot` does not remember such a device as last used.
- **`onoats bot` and `onoats init` say in one line what is wrong with your audio devices.** With PortAudio, a missing system input or default microphone ended in a traceback, and device number 0 in `config.toml` was ignored. The message now names the setting to change, and 0 works like any other number.
  - The user-fixable errors of both pickers (no system device, no default microphone, a device that does not take the pipeline's rate, the same device for both branches) are `ConfigError`, which `onoats bot` and `onoats bot-single` already print as one line and record in the status file. A missing system device is reported before a missing default microphone.
  - `onoats init` now refuses one device for both sides however it is named: `0`, `"0"` and the device's name are the same device. Before, it wrote such a pair and `onoats bot` refused to start. The refusal names the two settings that gave the device, not always `--mic` and `--system`. The guided setup asks until the two differ.
  - The guided setup says when `MIC_INPUT_DEVICE` or `SYSTEM_INPUT_DEVICE` is set, because `onoats bot` reads it before the device chosen there, and `onoats init --mic` and `--system` do too. A warning about a device that was offered names the setting that gave it. It lists only the inputs that can be recorded. A typed name is no longer taken for Enter when it only looks like the offered one. With no input device found, the saved devices are kept as they are without PyAudio: never one that only the environment gives.
  - `validate_audio_device`'s warnings say that the device is not used, and no longer promise the system default, which only the microphone has. A name from a setting that matches no device is not repeated, because it can be a key pasted into the wrong setting; the warning names the environment variable, the `[devices]` key or the `onoats init` flag that gave it. The name of the last used device is shown, because onoats saved it itself. A text that does match a device is still shown, as the device's own name is.
  - When a device cannot be used, `onoats init` now says that it leaves the `[devices]` key unset. The guided setup writes the device all the same, because it may only be unplugged, and now says that.
  - `config.device_or_none` now decides whether a setting names a device, for the recorder, `onoats init` and `onoats status`. `true` in `[devices]` was read as device 1; a boolean is now not used, with a warning, and `onoats status` says so. A negative index gets the same warning as one that is too high.
  - A device name that holds a line break is shown on one line, in messages and in every device list. Such a device is not remembered as the last used one.
  - Removed `audio_devices.select_audio_devices`, the picker for an input and an output device, which nothing called, what only it used in the validator, and the unused `get_device_tag`.
  - `onoats model` now ends through `_event_loop.exit_code_of`, as `onoats diarizer` does. Its download looks for the model in a daemon thread, and one that Ctrl+C left in native code could abort the interpreter's own shutdown. `whisper_model.published_or` stays exact on purpose and says so; `config.stt_model_owner` ignores case on purpose. Pinned by `tests/test_small_leftovers_after_pr_79.py`.
  - Not changed: a pasted key that is also a well-formed `launchd_label` is still shown in the kickstart messages. Such a label cannot be told from a real one, and a registered Deepgram key is masked there already.
- **What you or the other side are saying when you stop is now transcribed.** Before, speech that was still going on at Stop was missing from the transcript, with every speech-to-text service and on both sides. Speech that began less than about 0.2 seconds before the stop is still left out.
  - This covers `onoats bot` and `onoats bot-single`. `RecorderVADProcessor` reports the end of open speech when the `EndFrame` arrives, just ahead of it, so the last segment is transcribed and labelled like any other. A cancel still transcribes nothing more. The time limits of a Stop have not changed, but its last segment can now be a long one.
  - Deepgram's live stream lost the last words even when the speech had just ended, because pipecat stops listening before Deepgram answers. A Stop now waits for that answer, for at most 2 s after the request for the last words was sent.
- **A transcription warning is no longer lost when the status file cannot be written.** Onoats now tries again every 5 seconds until it is written, so a refused Deepgram key, for example, still shows up. The same goes for removing a warning that is over.
  - One owner for every STT service, `_branch_writer` in `runtime._create_stt_service`. A retry writes only into this recording's own running record.
- **The run log no longer holds what was said.** With Whisper, every transcribed line was also written to the run log, which the menu bar app keeps for its last recordings; now only its length is. Logs from before this version still hold the text; delete them if you do not want that.
  - pipecat logs the text after each decode at DEBUG. The live Deepgram stream and the websocket service did not, but diarized Deepgram would have. The log patcher that masks the Deepgram key now also replaces the words with a character count, for every service and every log sink, and is installed at every recorder Start. At TRACE, transcription frames and the messages made from them are covered too.
- **Whisper no longer crashes or writes nonsense when you and the other side talk at once.** On Apple Silicon, if both sides spoke at the start of a recording, the recorder could crash, or every line could come out as the same wrong word, such as "you". The two sides now take turns, so a line can appear slightly later when both talk.
  - Mic and system audio each run a Whisper service, and pipecat decodes each in its own thread. Two threads making the first MLX Whisper call together crashed the process or left the shared model giving wrong text. `onoats.stt.whisper_mlx.serialize_mlx_whisper` puts one process-wide lock around `mlx_whisper.transcribe`, model load included. Segments waiting for their turn when you stop are not dropped on purpose, so a stop can take longer, and one that outlasts the recorder's exit limits ends with exit code 1.
- **Whisper with speaker labels no longer stops transcribing because of a bug in MLX.** On Apple Silicon, a recording that used Whisper and speaker labels together could, rarely, stop being transcribed or crash. An install or upgrade brings in the fixed MLX by itself.
  - Up to mlx 0.32.0, two threads that used a new Metal kernel at the same moment changed one hash map together (ml-explore/mlx#4043). The Whisper decode and the diarizer are two such threads. It was seen once, as a hang, in seven runs of the end-to-end test with synthetic speech; it was not seen in a real recording.
  - The `macos` and `diarization` extras now need `mlx>=0.32.1`. Both already installed MLX, so no package is new.
- **Recording no longer starts when nothing could be transcribed.** If Deepgram rejects your key or model, or Whisper is not installed or its model cannot be downloaded, Start now fails and the menu bar says why. Before, the recording ran with no transcript. A missing Whisper model is downloaded before recording starts; the menu bar says so and has a Cancel button. A download that takes longer than an hour is stopped.
  - `runtime.check_stt_at_start` runs after the instance lock and before the capturer or an audio device. A refusal exits 1 and the status record gets `exit_reason: stt-check-failed`. Deepgram gets one live-stream connection with the recording's settings, for at most 5 s; only a permanent refusal (400, 401, 403 and similar) stops the Start. It needs pipecat 1.19.
  - The model downloads in a child process (`onoats.stt.whisper_download`), so Stop can end it, with every process it started. The model's files are looked for again afterwards, so a partial download does not pass, and Whisper loads the model from disk. A CPU model without a `tokenizer.json` also needs the one faster-whisper takes from `openai/whisper-tiny` or, for an English-only model, `openai/whisper-tiny.en`; only that one is downloaded.
  - The menu bar also offers Cancel while macOS waits for a permission answer.
- **A Start that fails before recording begins now says why.** The menu bar and `onoats status` show the reason, not only "exit code 1" or how the session before it ended. Ctrl+C or Stop before recording begins is now a clean stop, also while a Whisper model loads, a network name is looked up or the websocket STT server is restarted.
  - Two refusals leave the status file alone: another recorder is already running, and a `--category` that is not configured. An unexpected error is named by its type; its text stays in the run log.
  - `onoats.start_record.run_start` owns SIGINT/SIGTERM and the status file for `onoats bot` and `onoats bot-single`, from the instance lock until the recorder records. A clean stop with nothing to report leaves the last session's record in place.
  - A Stop that arrives while a failed Start is being cleaned up no longer hides the failure.
  - If the native capturer cannot be stopped after a recording, the reason is now `capturer-teardown-failed`; before, the menu bar said "failed: graceful".
  - `onoats bot` with PortAudio devices refuses a diarization setting that cannot work before it downloads a model, as it already did with the native capturer.
- **The menu bar shows when Whisper is not transcribing.** Its STT row used to say "status not reported". It now shows starting, ready or failed, with a warning while lines are being lost.
  - On Apple Silicon the model loads when the recording starts, not at the first spoken line. Stopping during that load ends the recorder within about a second, with its normal exit code. `onoats.stt.whisper_service` reports each decode; state goes to the panel's STT row and the `stt-mic` / `stt-system` warning branches.
- **Deepgram works again with a chosen model or a custom dictionary.** Setting either one made recording fail at Start. Your dictionary terms now also reach Deepgram's current models, and `[stt].language` applies to Deepgram.
  - deepgram-sdk v6 removed `LiveOptions`; `_deepgram_settings` now builds `DeepgramSTTService.Settings`.
  - Vocabulary goes to `keyterm` on Nova-3 and `keywords` on older models, capped below Deepgram's limits, with a WARNING when terms are dropped.
  - `auto` sends `multi` where the model supports it. A language the chosen model does not list gets English and a WARNING.
  - Tested with pipecat 1.19, now the locked version, which no longer uses the Deepgram SDK.
- **Deepgram comes back after a network drop, and the menu bar says when it is down.** With pipecat 1.19, an outage of about ten seconds ended transcription for the rest of the recording and nothing showed it. The recorder now keeps reconnecting and shows a warning until it succeeds; speech during the outage is still lost.
  - If your Deepgram account runs out of credit, the warning says so and the recorder keeps trying. If Deepgram refuses your key or model, the recorder stops trying and the panel shows it as failed.
  - The panel's STT row now shows Deepgram as starting, then ready, instead of "status not reported". With diarization on, see the speaker-labels entry above: the other side connects only when it has a line to send.
  - `onoats bot-single` now records STT warnings too, under the `stt` branch of its status record: these ones, and automatic restarts of the websocket STT server.
  - `onoats.stt.deepgram_service.RecorderDeepgramSTTService` treats pipecat's "out of attempts" as temporary. Only an error pipecat classes as permanent (400, 401, 403 and similar) ends the retries. State goes to the `stt-mic` / `stt-system` warning branches and the panel's STT row. The warning clears once a connection has lasted a second, so a server that accepts and drops each connection does not make it flicker. A `Retry-After` from Deepgram given in seconds is honoured on every attempt, up to 30 s.
- **A language set for one speech-to-text service no longer breaks another.** Whisper detects the language, with a WARNING, when the model you use does not have the one you set (Cantonese needs a large-v3 model). An English-only model on a CPU, such as `base.en`, transcribes English, with a WARNING, when another language is set. Names such as `German` now work on CPU Whisper too.
- **Your Deepgram API key no longer appears in the run log.** When Deepgram refused a connection, for example because of a wrong model name, the error in the log could include the key.
  - `runtime._keep_out_of_logs` masks it in every loguru sink, in what a Start writes to the status file and in the speech-to-text name there, whichever service you use, so a key pasted into the setting for a Whisper model does not show either, also not in the terminal when a Start is refused. Tracebacks no longer show local variable values once a key is set. The password of a malformed proxy URL is masked too, and a login typed into `STT_WS_HOST` is never shown.
- **Deepgram and Whisper each remember their own model.** Set them in `[stt.deepgram]` and `[stt.whisper]` in `config.toml`; switching service in the menu bar no longer hands one service the other's model. Deepgram uses Nova-3 unless you choose another.
  - The older shared `[stt].model` still works, and `onoats init` replaces it without changing either service's model. `docs/configuration.md` has the full order.
- **Choosing a speech-to-text service or data folder in the menu bar no longer breaks a hand-edited `config.toml`.** This happened when the file used dotted keys such as `stt.language = "de"`, or had a comment after a `[stt]` or `[storage]` header.
- **Rerunning `onoats init` can no longer write a `config.toml` that does not load.** This happened when a section header after `[app]` had a comment on its line.
- **`onoats init` no longer crashes on a device number saved in `config.toml`.** It keeps the number. A `devices` entry that is not a table now counts as no device, in `onoats init` and in the recorder.
- **Running `onoats init` again keeps your audio source.** It used to drop the `[audio]` section, so a setup that recorded with the native capturer went back to PortAudio.
  - `source`, `mic_socket`, `system_socket` and `capturer_nonce` are written back from the file, never from the environment. Text is kept exactly as it is, also when it is empty. A value that is not text is dropped with a note.
  - The last line of `onoats init` suggests `onoats bot` only if it can open the audio source of the next recording. Otherwise it points to the Onoats app and says what `onoats bot` needs: PyAudio, a native capturer that can be started, or a source that is `"portaudio"` or `"socket"`.
- **A mistake such as `stt = "deepgram"` in `config.toml` is now one clear line, not a Python traceback.** Recording does not start until a wrong `stt`, `audio` or `storage` is fixed, and the menu bar shows the reason. `onoats init` replaces the wrong setting and says so.
  - `OnoatsConfig.table()` is the one reader of `[stt]`, `[audio]`, `[storage]`, `[speakers]` and `[categories]`. A wrong `categories` stops only a Start with `--category`, and a wrong `speakers` only `onoats convert`. The Start is refused instead of using the defaults, which would record with another service or into another folder.
  - `onoats diarizer`, `onoats deepgram-key` and `onoats devices` use no data folder, so a broken `[storage]` does not stop them. `onoats status --json` reports the categories in `ONOATS_CATEGORIES` also when `[categories]` is broken.
- **A token or key pasted into the wrong setting no longer reaches the run log.** This covers an `HF_` setting that `huggingface_hub` prints when recording starts, and the speech-to-text model name, service and audio source.
  - `hf_hub.load_hub()` holds the output back while the recorder first imports `huggingface_hub`, with Whisper and with speaker labels. A setting that stops that import refuses the Start with a line that points at the `HF_` settings.
  - The start banner, the status file and errors name a model only if it is a published one; any other is shown as `custom` or described without its name, as in "the model you configured" or "the configured Whisper model".
  - An unknown `STT_SERVICE` or `AUDIO_SOURCE` refuses the Start with one line that lists the valid values and never repeats what was typed. It is checked before anything is downloaded and before the native capturer starts; an unknown audio source used to be refused only after the Whisper model was there.
  - A setting that is ignored because it is not valid (the heartbeat, the shutdown timeouts, the speaker label settings, `launchd_label`) is named in the warning without its value.
  - An `STT_WS_PORT` or `[stt].ws_port` that is not a number refuses the Start with one line, and so does such an `INPUT_DEVICE` with `onoats bot-single`. Both were a Python traceback that quoted the value. `onoats init` reports such a port and goes on. A `LOG_LEVEL` that `onoats bot-single` does not know gives a warning and INFO.
  - `onoats status --json` reports a service it does not know as `unknown`, with the valid names in `errors`, and `onoats init` prints `unknown` too. Both used to repeat what was typed.
  - `onoats init` names a `[stt]` setting that it does not carry over (`launchd_label`, the speaker label settings, `ws_host` and `ws_port`) without its value.
- **The recorder warns again when your speech-to-text token goes to another computer unencrypted.** With `STT_WS_TOKEN` set and a server elsewhere that is reached through `ws://`, the run log says so at Start. This warning had been missing since 1.6.0.
  - `RecorderSessionConfig.capture` resolves the endpoint for both STT services, and it had the warning turned off. It now gives it, once per Start.
- **`onoats diarizer` stops cleanly with Ctrl+C and reads a checkout's `src/.env`.** Ctrl+C gives one line and exit 130, as `onoats model` does, also while the settings are read.

## [1.8.0] - 2026-12-17

### Added

- **`onoats status --json [--app-view]`**: one machine-readable object with the effective data root (CLI rule and Onoats.app rule, with sources and `agree`), config path, category set, STT service and endpoint, recorder liveness, status-file and newest-session mtimes, warning branches, onoats version and `commit_id`. Exits 0 with problems listed in `errors`. `--app-view` resolves values as Onoats.app launched by launchd would, from an empty environment plus a fixed `launchctl getenv` allowlist. Versioned contract: [`docs/status-json-contract.md`](docs/status-json-contract.md) (`schema_version` 1, independent of the status-file schema). `recorder.stopped_at` and each branch's `warning_at` carry the times below (`null` when the status file has none). The human `onoats status` output is unchanged.
- `status.parse_warning_branches`, a public wrapper over the warning-grammar parser.
- `status --json` never prints a credential: the `STT_WS_TOKEN` value is masked in warning and error text, and a URI placed in a socket or host setting is redacted.

### Changed

- The status file is now read through a bounded, non-blocking, no-follow regular-file read. A FIFO, symlink or oversized file at `.active/onoats.status.json` reads as "no status" instead of blocking `onoats status`, `status --json` and the recorder's shutdown stamp forever. A regular file reads exactly as before.
- **The recorder and Settings have a more compact layout.** Switch between System, Light, and Dark while the panel is open. During recording, Flush is on the left and Stop Recording is on the right.
- **Manage Open at Login from Settings.** Onoats shows when macOS needs approval and waits for an in-progress login-item change before quitting.
- **The menu-bar icon is easier to read at a glance.** A wider ring marks a transition and a larger solid dot marks an active recording. VoiceOver names the current state.
- **Refreshed the speech-to-text dependencies.** The repository lockfile now uses Pipecat 1.18.0 and the local STT client from pipecat-local-stt-server 0.7.2.

### Fixed

- A warning left in the status file by a stopped run can now be told apart from a live one. The status file gains two optional fields, with no schema bump: `warning_at` (per branch, when its message was set or last changed; an unchanged re-set keeps the original time) and `stopped_at` (when the run first stopped; a supervisor verdict stamped later does not move it). `warning` still survives a stop. Older readers ignore the new keys, and a record without them reads as empty.
- `[tuning].audio_heartbeat_sec` and `ONOATS_AUDIO_HEARTBEAT_SEC` now set the audio-heartbeat threshold. Before, only the bare `AUDIO_HEARTBEAT_SEC` was read, so the config key had no effect and warnings fired at 120 s whatever it said. Precedence is `ONOATS_AUDIO_HEARTBEAT_SEC` > `AUDIO_HEARTBEAT_SEC` > config > 120 s. `0` (what `onoats init` writes) still means "use 120 s" and does not disable the heartbeat; a bare `AUDIO_HEARTBEAT_SEC` of `<= 0` no longer logs a warning.
- **`[tuning].silence_timeout_sec` and `[tuning].segment_hint_threshold` now work.** The recorder used to ignore both keys and read only the `SILENCE_TIMEOUT_SEC` and `SEGMENT_HINT_THRESHOLD` environment variables, so editing them in `config.toml` changed nothing. They now apply, and the environment variables still win.
  - `segment_hint_threshold` is the gap that writes a `silence_gap` hint into the transcript. It follows the silence timeout's rules: environment, then config, then 120 s, with `runtime.resolve_segment_hint_threshold` and both entrypoints reading the `RecorderSessionConfig` snapshot. `audio_heartbeat_sec` was wired earlier, so no `[tuning]` key is inert now.
  - Order is `SILENCE_TIMEOUT_SEC`, then `[tuning].silence_timeout_sec`, then 300 s, read once at Start through `RecorderSessionConfig` by both recorder entrypoints (`runtime.resolve_silence_timeout_sec`). A number that is not finite or not above zero logs one warning and the default applies; text that is not a number, a boolean, or a `[tuning]` that is not a table uses the default without a warning.
  - A config written by an older `onoats init` holds `silence_timeout_sec = 300.0` and `segment_hint_threshold = 120.0`, the same as the defaults, so existing installs see no change unless they edited a key or ran `onoats init` with one of the variables exported (an older rerun copied the environment's value into the file; it no longer does, `init._file_silence_timeout_sec`).

- **The menu bar no longer freezes when macOS audio is slow.** Picking a microphone now takes effect before a recording starts, and Settings warns when macOS microphone access is off for Onoats.
  - `RecorderModel` read the default input, default output and the full input-device list on the main actor every second, so one slow `coreaudiod` reply (3-8 s observed on macOS 27) stalled the menu click, and the polling added load while the capturer was starting.
  - `AudioDeviceMonitor` now reads them on a background queue, coalesces requests, refreshes on CoreAudio device/default-device notifications plus a 30 s fallback, and the 1 s lifecycle poll never touches CoreAudio. When `coreaudiod` itself restarts, everything known about devices is stale and the app's notification registrations are dropped, so they are registered again.
  - Changing the mic from the picker sets the default off the main thread. The picker moves at once and is not flipped back (to the old ID or name) by a slow read that was already running, and it always lists the mic it shows as selected (under a name that can be stale until the change's own read returns).
  - Start waits up to 3 s until macOS reports the picked mic as the default, so a recording does not bind the previous device while Settings shows the new one (the panel and the menu-bar icon read "Starting…" meanwhile). If macOS rejects the change, or it is not confirmed in time, the recording starts anyway and the panel says it uses, or may use, the previous microphone (a rejected change is reported as such even when the macOS default already was the picked mic, which then records). Only the first recording after a pick waits for it and carries that note, including when the change failed before the click.
  - The wait decides on what macOS reports at that moment. A mic unplugged after it showed, a device change since it showed, a change while the device list was being read, or an earlier pick landing late, does not count as the new mic, and after a device change even a rejected change waits for the next read. The outcome is read again in the step that launches the recorder, and a mic picked during the wait is waited for instead.
  - The waiting Start records in the data directory and with the Seminar choice of the click (Settings keeps showing a directory chosen since as the next one). It stands down for good, without a note, the moment the menu shows a recorder (that recorder stopping before the mic change lands does not restart it). Like any Start it otherwise relies on the menu's state (at most one poll old) and on the CLI's data-directory lock, which refuses a second recorder; a Start that lock refuses still uses up the pick's one wait. A device change after the Start decided, or a pick made while automatic recovery restarts capture, is not waited for.
  - Quit cancels a waiting Start, and Start stays unavailable while Quit waits for a helper. A mic change still queued when the app quits is dropped (one that runs while Quit waits for a Stop or Flush helper still applies). Opening Settings refreshes the device list, and the picker reads "reading devices…" until the first read returns. A failed mic change is logged.
  - The panel and Settings warn when macOS microphone access is off for Onoats (checked with `AVCaptureDevice.authorizationStatus`, read with the device snapshot, so a stalled device read delays a changed grant): recording then fails to start with `mic-denied`. A restricted grant (set by a management profile or Screen Time) gets its own warning, since the user cannot turn it on. System-audio access has no public check, so it is not covered.
  - The 1 s lifecycle poll no longer reads `config.toml`, the status and PID files or runs the `ps` identity probe on the main thread (a slow disk or a stalled `ps` could freeze the menu for up to a second per tick). A read stuck on an unresponsive volume no longer holds back the poll for a newly started recorder or a newly chosen data directory (unless four such reads are stuck at once; one stuck read still keeps an exited CLI recorder showing, with Start unavailable, until it returns).
  - A result that is overtaken by a spawn, an exit, a directory change or a newer identity probe is discarded, and a recorder that exited after the probe is usually not shown running (at most for one poll; Stop and Flush still carry the recorder's identity for the CLI to re-verify).

- **Starting a recording is less likely to stall on a slow macOS audio service, and a stall now shows in the log.** On the maintainer's machine (2026-12-14/15 capturer logs) Start took 9-11 s and occasionally 36-40 s, with `coreaudiod` itself waiting on one internal lock.
  - The capturer installs its device-change listener, its first CoreAudio call and the slow HAL client initialisation, on the bind thread and logs a WARNING every 5 s while it is pending (the Start fails loudly at 60 s), instead of blocking the main thread silently. The system-audio start still waits for that call to return (up to 60 s) and then for the first bind to commit or reach its 5 s bound, as before.
  - It does not start the background retry bind while the youngest bind is under 12 s old, only when a bind looks stuck, and a retry launched after another bind committed returns before any CoreAudio call.
  - It skips the post-start "is the default input still this device" round trip while a device-change listener is installed: a notification counted since the device lookup (compared when the bind commits) makes the bind yield to the rebind that notification queued, and the lookup still runs when no listener is installed.
  - It reads the device name and UID once per bind instead of repeating the reads and two default-device lookups for the `capturing from` line and status event, after the bind commits, so a slow `coreaudiod` no longer holds the tap start.
  - It retries at once when the first bind is discarded as stale and no device-change listener is installed, which previously left the mic on silence for the session.
  - Capturer log lines now carry a local timestamp, bind steps slower than 50 ms (was 1 s) are logged, and startup stages are logged with their offset from launch.
  - Every capturer stderr line (log or event) replaces control characters with spaces, so a newline in a device name can no longer forge an event line, and is written with `write(2)`, so a closed stderr pipe drops the line instead of aborting the capturer (SIGPIPE is ignored before the first stderr write).
  - While the supervisor's socket wait is extended, the status note and the timeout error now name a slow `coreaudiod` as well as the system-audio permission prompt.
  - `native/live_run_check.sh run` builds only the capturer, runs `onoats bot` with it and tees a log; `report <log>` lists which startup, rebind and stall paths that log exercised.
  - A Start no longer dies when `coreaudiod` is slow for the first few seconds. `AudioHardwareCreateProcessTap` is retried three times 0.5 s apart as before, then with a doubling delay (capped at 4 s) until 45 s after the first attempt, instead of giving up after about 1.5 s (rc=11, "system-audio capture unavailable"). A tap that still fails after that fails the Start loudly, and the error now names the attempt count and the time spent (`TapCreateRetry`, pinned by `make -C native test-capturer-watchdog`).

## [1.7.2] - 2026-12-14

### Fixed

- **Diarization would refuse to start on pipecat 1.18.** 1.18 added an early
  return to the VAD-stop handler for a stop that kept no audio (a turn spoken
  while the STT is muted): it queues no segment, so the span onoats had already
  recorded for that stop would have been paired with a later segment. The order
  probe (`segmented_stt_orders_spans`) now accepts exactly that guard and the STT
  drops the stranded span when it sees pipecat's segment count decrease. Any
  looser early exit is still refused.

### Changed

- The menu-bar Settings panel now shows the app version and build number
  (read from the bundle's Info.plist) above Quit, so you can tell which
  Onoats build is running.
- Update `pipecat-local-stt-server` to the 0.7 series (`>=0.7.0,<0.8`). The
  client API onoats uses is unchanged. Server behaviour that changes for
  `[stt].language`: a language code the active backend does not serve now fails
  that decode (onoats logs a `decode failed` warning, emits a non-fatal error frame and
  transcribes nothing for that utterance)
  instead of falling back, notably on Moonshine, which serves `en`. Use
  `language = "auto"` or a code the backend supports.

- The local-models page lists Cohere Transcribe 2 in the toolbar model table
  with its default model, port and licence, and links the v0.7.0 backend guide.

- `uv.lock` now pins pipecat-ai 1.17.0 (was 1.12.0), so CI and the release workflow run against the shape the diarization order probe was fixed for. The newest-pipecat drift job still covers releases after it.

## [1.7.1] - 2026-11-23

### Fixed

- **Diarization refused to start on pipecat 1.17.** The startup order probe
  (`segmented_stt_orders_spans`) expected `run_stt` inside the segment reader
  loop; 1.17 moved it into `_push_segment_frames` and queues `(audio, number)`
  tuples. Segment order is unchanged (one FIFO, one task), so the probe now
  accepts that shape, still failing closed when the helper or its single caller
  can skip, repeat or reorder a segment.

### Changed

- The diarization order probe now also refuses a segment reader that can
  `continue` past a segment, or that references `_push_segment_frames` more
  than once. Neither occurs in any pipecat release checked (1.3.0-1.17.0); both
  would strand a speaker span.
- The order probe now checks the reader's whole loop body and the helper's
  whole contract rather than matching statements anywhere: it refuses a check
  between `try` and the hand-off, a misplaced tuple unpack, a helper that
  calls itself or rebinds its audio, and a second `run_stt` site in a
  1.9-1.12-shaped class, and no longer refuses a reader or helper because of
  a local function's `return` or an inner loop's `continue`.

- A `pipecat-drift` workflow upgrades only `pipecat-ai` within the declared
  range, asserts the probe accepts it, and runs the full suite. It runs Monday
  and Thursday, on manual dispatch, and on PRs touching the probe,
  `pyproject.toml`, the STT service or their tests.

## [1.7.0] - 2026-11-23

### Added

- **Re-mint window in the queue contract.** `session_meta` now carries
  `diarization_idle_remint_sec` (the effective idle window, diarization on
  only), and `ONOATS_DIARIZATION_IDLE_REMINT_SEC_DEFAULT` supplies a fallback
  used only when neither the explicit env var nor `config.toml` sets one.
  Both are optional and backward compatible. A value too large for the
  diarizer's sample count (above 1e9 seconds) is now rejected with the usual
  warning instead of crashing the recorder at startup.
- **Speaker-naming prompt.** The prompts page has an optional `name_speakers.txt`
  that maps diarized labels (S1, S2) to participants from a calendar invite,
  using self-introductions and hand-overs in the call.
- **Prompts page diagram.** `/prompts/` now opens with a pipeline diagram of
  how the seven example prompts fit together (a single-column version on narrow
  screens), a "Returns" line under each prompt, and section anchors that the
  home page's "After the call" steps link to. The digest row starts from a
  "Markdown files" box, written per segment from prompts 1 and 2. Site only;
  the package is unchanged.
- **Coding-agent prompt.** `/prompts/` ends with a task to paste into a coding
  agent (`build_workflow.txt`, section `#build`): it reads the session JSONL
  files from the onoats data folder, fetches the seven prompts, builds a
  command for each stage of the diagram and asks which model to call.
  It accepts prompt 2's category only from that prompt's list, skips prompt 4
  for the categories `consolidate_action_items.txt` says upstream code skips,
  feeds the daily digest Markdown it writes per segment with its own id,
  prompt 2's category, local times and local date (onoats's own Markdown
  carries the recording's lock category and no times), stops a session when
  an utterance falls in no segment or in more than one, asks before it reads
  real sessions, writes its outputs owner-only and asks the user how to fill
  the placeholders onoats keeps no data for.
  The home page's "After the call" section links to it. `build_prompts.py
  --check` binds it to the page's step order, the placeholders each prompt takes
  and the claims the page makes about how they connect and what they return
  (`AGENT_FACTS`, `AGENT_RETURNS`). Its Input section's claims about onoats's
  files are checked against `src/onoats` by `tests/test_site_contract.py`.
- **`llms.txt`.** A new "After the call" section, ahead of "Optional", lists
  the coding-agent task (`/prompts/#build`, `/prompts/build_workflow.txt`) and
  the example prompts, which are served as plain text.

### Changed

- The local-models page now points to the standalone
  `pipecat-ai/pipecat-service-toolbar` repository, with its current build
  prerequisites and migration guide. `llms.txt` also links to the toolbar.

- Update `pipecat-local-stt-server` to the 0.6 series, which adds the Moonshine
  CPU backend. The local-models page lists Moonshine in the toolbar model
  table with its default model, port and licence.

- **Prompts page claims are checked.** `build_prompts.py --check` now also fails
  when a claim the page makes about a prompt's output drifts on either side: the
  page text changes, or the prompt stops backing it (`FACTS`: JSON keys, the
  15-item cap, metadata keys, Markdown output, section and heading counts and
  order). The same holds for the diagram caption (`CAPTION_FACTS`, one entry
  per step-numbered claim, read in the page's step order) and for words the
  page must not use in any letter case (`UNBACKED_WORDS`, `CAPTION_UNBACKED`).
  A `PROMPT_TABLES` entry for a prompt file that no longer exists also fails.
- **Fragment links are checked.** `check_site.py` now fails when a `#fragment`
  link on a published page, relative or on `https://onoats.dev`, names an id
  its target page does not carry. A link to `…/index.html` reaches the page
  served at its directory.

## [1.6.1] - 2026-11-08

### Added

- **Landing site.** `site/` holds the static source for onoats.dev: a home
  page, a `/local-models/` page for the Pipecat Service Toolbar and the local
  speech-to-text and text-to-speech servers, a `/prompts/` page of example
  post-call prompts, and a 404 page,
  served by Cloudflare Workers static assets. It is hand-written HTML and CSS
  with no JavaScript and no runtime build step (the prompts page is generated
  from its `.txt` files), and changes nothing in the package; `site/` is
  excluded from the source distribution.

### Changed

- **Landing-site release safety.** CI and `just check` now verify generated
  prompts, copied assets, shared page chrome (including where
  `aria-current` sits), versioned immutable images, the social-card tags, and
  the security headers and Content-Security-Policy. Deployment uses an
  integrity-locked local Wrangler after a credential-free npm install, passes
  it only the two Cloudflare values and never puts the token on a command line, and `public/.assetsignore` keeps local
  dotfiles out of the upload. Every example prompt that embeds transcript
  text, or text derived from it, labels that text as untrusted data and fences
  each such placeholder separately; `build_prompts.py --check` enforces it. The site's screenshots and social card are quantized with `pngquant`
  (about 2.1 MB down to 290 KB), and the card is rendered at a fixed 1200x630.

### Fixed

- **A flush no longer reports success when buffered transcript never reached
  disk.** If no session file could be created (unwritable data directory),
  `flush_and_rotate` logged "buffer was empty" and returned success while the
  in-memory utterances were discarded. It now logs the number of lost entries at
  ERROR and returns failure. If some entries failed to write, the partial file is
  still queued, but the flush is reported as failed with the count. A read-only
  `.active/` (path assigned, file never created) is reported the same way
  instead of as a session file that "vanished". The terminal-flush failure log no
  longer claims the session file was preserved in `.active/`.

## [1.6.0] - 2026-11-08

### Added

- **Menu-bar control panel.** The menu-bar icon now opens a recording panel
  (Start / Stop / Flush, Seminar lock badge, per-branch audio activity, STT
  health, optional latest-transcript preview) and a settings panel (microphone picker, STT service, data directory,
  transcript-preview preference, Open Config, diagnostics and logs). Every
  app-owned Start writes `~/Library/Logs/Onoats/onoats-bot-<spawnEpoch>.log`;
  the newest ten are kept. See [docs/menu-bar.md](docs/menu-bar.md).
- **Display-only UI telemetry** (`.active/onoats.ui.json`): fresh audio levels,
  per-branch STT state, the locked category and an opt-in transcript preview.
  It is fail-open: a telemetry failure never affects capture, control,
  transcript persistence or shutdown.
- **`onoats_contracts`**, a stdlib-only package shipped in the wheel beside
  `onoats`, holding the UI-telemetry schema constants shared by the recorder,
  the native smoke and (via parity tests) the Swift decoder.
- `make -C native install-staged` installs one verified, immutable snapshot of
  a signed staged app, and only with a matching release identity and installed
  recording smoke receipt; `make -C native rollback` restores the recorded
  archive; `make -C native verify-resources` checks the bundle resource
  allowlist. `native/installed_recording_smoke.py` is the interactive proof
  that produces the receipt. See [native/README.md](native/README.md).
  Release-identity, smoke-receipt and rollback-approval records are written
  privately (`0600`) and atomically and never follow a symlinked target;
  every installer child process is time-bounded, and a failed post-install
  verification always restores (or loudly retains) the previous app.
- STT self-healing (`[stt].launchd_label`) now bootstraps an unloaded job from
  the matching `~/Library/LaunchAgents/<label>.plist` after validating it
  (regular user-owned file, safe permissions, exact `Label`,
  `RunAtLoad=true`). Bootstrap reads a private snapshot of the validated
  bytes, because launchd cannot open an inherited `/dev/fd/N`.
- The menu-bar app reads `config.toml` with a size limit and without blocking,
  and no longer overwrites a config it could not read (too large, not UTF-8, not
  a regular file). Settings shows why a service change was refused. A symlinked
  `config.toml` is written through, so a dotfile-managed link stays a link.
- The installed recording smoke no longer signals an Onoats process it did not
  capture itself. After a failed or timed-out `open`, a process it cannot prove it
  launched is asked to quit (AppleScript, by exact app path, never a signal) only
  when no recorder is provably live in the data directory, under a lock held until
  the app is gone. Otherwise it reports the pid and asks you to quit the app by hand.
- `install-staged` and `rollback` hold an exclusive lock on the install directory
  for the whole transaction, so two runs at once can no longer undo a reported
  install; the second fails with "already running".
- The release identity now works on a real `uv tool` install. Its CLI check ran
  the venv's `python` after resolving the symlink to the base interpreter, which
  cannot see the venv's packages, so `import onoats` failed and no identity could
  be created. It now launches the shebang path and still hashes the resolved
  interpreter.

### Fixed

- The native system-audio tap can no longer remain silently dead after the
  capturer is suspended and resumed. A system-pacer heartbeat gap greater than
  2 s now exits with `capture-heartbeat-stalled` (rc 14) behind a separate 2 s
  hard deadline; the supervisor rotates the partial session. The menu-bar app
  automatically creates one fresh generation for the verified failure, with a
  60-second stability guard against restart loops; direct CLI sessions remain
  explicitly restarted.

### Changed

- **`onoats flush` and `onoats stop` use a recorder-owned control socket**
  (`.active/onoats-control.sock`) instead of sending SIGUSR1/SIGTERM to a PID.
  Each request names the full PID + start-epoch generation and is accepted
  only from the same user; a missing, legacy, replaced or recycled endpoint
  fails closed and the CLI never falls back to a signal. Windows control
  requests fail closed. Direct SIGUSR1/SIGTERM remain supported for terminals
  and service managers. See
  [docs/control-socket-contract.md](docs/control-socket-contract.md).
  The data directory path must now be at most 75 bytes: longer paths push the
  socket past macOS's 103-byte Unix-socket limit, and Start fails with
  "configure a shorter ONOATS_DATA_DIR".
- One lifecycle controller orders every Flush, Stop, signal and terminal
  rotation: a Stop admitted first — or a termination signal already
  received — rejects later Flushes; a Flush admitted first completes before
  Stop.
- Each Start captures one immutable session configuration used by both STT
  branches, status, telemetry, diarization and shutdown diagnostics; config
  edits apply at the next Start.
- Stale PID-file cleanup removes the record only when PID, command and start
  epoch all still match, so a draining recorder can no longer delete a
  successor's PID file.

## [1.5.1] - 2026-10-28

### Fixed

- A normal stop (`onoats stop`, Ctrl+C) in socket mode no longer exits rc=1 with
  a `capturer exited mid-session (rc=0)` ERROR. The recorder's drain closes the
  capture sockets, the capturer exits 0 on "peer closed" before the drain ends,
  and the supervisor read that as the capturer dying. A capturer `rc=0` exit
  after a stop signal is now a clean stop; a non-zero exit, or any exit before a
  signal, is still fail-loud. The session was always rotated into `pending/`;
  only the exit code and log were wrong.

### Changed

- `native/Makefile`: `install-cli` (and so `install`, `setup`, `setup-cli`) takes
  an `EXTRAS` variable, default `macos`. `uv tool install` replaces the tool
  env's extras, so a plain `make install` used to uninstall the `diarization`
  extra; use `make -C native install EXTRAS=macos,diarization` to keep it.

## [1.5.0] - 2026-10-28

### Changed

- Bumped `pipecat-local-stt-server` from `>=0.3.3,<0.4` to `>=0.5.0,<0.6`.
  The wire protocol (`PROTOCOL_VERSION == "0.1"`), `stt_server.client` and
  `stt_server.protocol` are unchanged, so the recorder's client code is too.
  0.4.0 adds a sibling `<socket>.lock` (single-server flock, left on disk) next
  to each STT socket; a second `serve` on a live socket now exits with
  `EADDRINUSE` instead of replacing the running server.
- `pipecat-local-stt-server` 0.5 moves the STT LaunchAgents from Unix sockets
  to loopback TCP (whisper 9565, kyutai 9665, parakeet 9765, nemotron 9865;
  point `ws_host`/`ws_port` at the one you run). With nothing configured,
  onoats connects to a live legacy `~/Library/Caches/pipecat-stt/stt.sock` if
  one exists (a 0.4.x agent), else to the whisper agent at `127.0.0.1:9565`;
  `STT_WS_DEFAULT_SOCKET` still overrides both. A lone `STT_WS_PORT` /
  `ws_port` (no host) is now reported as an incomplete endpoint instead of being
  silently replaced by the default. **Upgrade note:** a `[stt].ws_socket` left
  in `config.toml` outranks `ws_host`/`ws_port`, so remove it when you switch an
  agent to TCP. Loopback TCP has no peer-uid check, unlike the 0700 Unix socket;
  set `STT_WS_TOKEN` (with the server's `--auth-token-file`) if that matters.

### Fixed

- `onoats init` no longer drops a hand-set `[stt].ws_host` / `ws_port` on re-run
  (and its preflight now probes that endpoint). A lone host, a lone port or an
  out-of-range port is dropped with a note.

## [1.4.0] - 2026-10-12

### Added

- **Opt-in live speaker diarization on the "them" channel.** New
  `[stt].diarization` (env `ONOATS_DIARIZATION`, which takes precedence;
  default off) labels each `them` utterance with a speaker (`S1`, `S2`, … in
  order of first speech) and flags overlap; the labels persist in the session
  JSONL (`speakers` / `overlap`) and render as `**Them (S1):**` (or
  `Them (S1 / S2, overlapping)`). The `me` channel is never labelled. Websocket
  STT only. Needs the optional extra (`uv sync --extra diarization`, or
  `uv tool install 'onoats[macos,diarization]'`) and the model weights, which
  are never auto-downloaded: `uvx --from huggingface_hub hf download mlx-community/Nemotron-3-Diarization`
  (a `uv tool install` links only `onoats` onto PATH, so a bare `hf` may not exist).
  A startup preflight (right after the single-instance lock, before any capture
  side effect) exits non-zero with the remedy if the STT backend is not
  websocket, the extra is missing, or the weights are not cached. After startup
  it fails open: a runtime diarizer failure logs one WARNING and the session
  continues with unlabelled `them` lines, never losing a transcript.
  `onoats bot-single` ignores the flag with one WARNING.
- **`session_meta` header on every session file.** The first line now always
  carries a per-run `run_id` (opaque random token, stable across the files one
  recorder run rotates through), `category` only when `--category` locks one
  (never defaulted), and `diarization: {model, version}` when diarization is
  configured on. A consumer can treat equal `run_id`s as "same run" and a
  missing one as unknown.
- **Speaker labels are never reused within a run.** A model slot idle for more
  than 20 minutes (`SLOT_IDLE_REMINT_SEC`, 1200 s; override with
  `[stt].diarization_idle_remint_sec` or `ONOATS_DIARIZATION_IDLE_REMINT_SEC`) is given a fresh label on its next
  speech, so `S1` cannot silently move to a different person; numbers continue
  past `S8`. Errs toward splitting one person in two; a swap while both speakers
  are active is not detected. First activity and each re-mint of a model slot log
  at INFO with the slot number and label.
- **`onoats init` carries `[stt].diarization` and
  `[stt].diarization_idle_remint_sec` over** when re-run over an existing
  `config.toml`, so re-running init does not silently turn diarization off or
  drop a tuned re-mint threshold.

### Changed

- **pipecat floor raised to `>=1.3.0`.** The segment-sample stamping that
  diarization relies on needs `SegmentedSTTService` to hand segments to
  `run_stt` in VAD-stop order: inline on 1.3.0-1.8.x, through one in-order
  queue task from 1.9 (the STT keeps an ordered span queue, so both work). CI
  runs the real-pipecat stamping tests (`tests/test_websocket_stt_stamping.py`)
  and the `segmented_stt_orders_spans` preflight probe tests
  (`tests/test_diarization_timeline.py`) against the locked pipecat 1.12.0, the
  queue shape; the inline shape (1.3.0-1.8.x) is covered in CI only by that
  probe's source fixtures, not by a real pipecat run. The diarization tests
  were additionally run by hand in isolated pipecat 1.9.0, 1.11.0 and 1.12.0
  environments (not in CI). The diarization startup preflight exits non-zero
  on a pipecat that does neither; a checkout's `uv.lock` pins 1.12.0. For the
  queue shape the probe also requires one segment `put` per VAD stop and a
  single reader loop that awaits `run_stt` once per segment until the finish
  sentinel; a reader that transcribes one segment and returns, or skips or
  repeats `run_stt`, is refused. For the inline shape it likewise requires one
  unconditional `await self.process_generator(self.run_stt(...))` per stop: a
  handler that returns early, or calls `run_stt` under a branch, loop or `try`,
  is refused.
- **Diarization needs a 160-sample model row hop.** The worker's load-time
  check now also requires the model's `processor_config.hop_length` to be
  exactly the integer 160, not only `output_subsampling_factor == 1`. A model
  revision with `hop_length=320`, which passed before, now logs one WARNING and
  the session carries on with unlabelled `them` lines.
- **`scripts/release_check.sh` gained a diarization-contract check (check 5).**
  It runs `tests/test_diarization_contract.py` under
  `ONOATS_REQUIRE_DIARIZATION_CONTRACT=1` via `uv run --extra diarization`,
  so a missing or drifted `mlx-audio` fails instead of skipping. Unlike checks
  1-4 it runs against the working tree, so it fails unless `HEAD` equals the
  commit under check and the tree is clean. The weights-dependent contract
  tests still skip when the model is not in the local HF cache; pre-cache it on
  the release machine. The contract checks the model's row rate against the
  audio fed: N whole 160-sample frames plus the final flush must yield exactly N
  rows.

### Fixed

- **Final transcript lost at shutdown on pipecat 1.9+ (websocket STT).** The
  websocket STT's graceful `stop()` closed the session before pipecat's own
  `stop()` drained its queued segments, so a segment still decoding at shutdown
  never got its transcript and the shutdown drain timed out. The session now
  closes only after pipecat's drain returns (a cancelled drain still takes the
  hard-cancel path). No change on pipecat 1.3.0-1.8.x, which queue nothing.

## [1.3.0] - 2026-09-26

### Added

- **Capturer mic stalled for tens of seconds at start.** `AudioDeviceStart` on the
  built-in mic blocks when a system-audio tap already exists in the process, so the
  capturer now starts the mic before the tap.
- **Capturer mic-bind timing diagnostic.** The capturer now logs any `bind()`
  step slower than 1 s, a `WARNING mic: bind still blocked in '<step>'` after 5 s
  if a CoreAudio call has not returned, and the total bind time on the
  `mic: capturing from …` line. Diagnostic only (the fixes below change behaviour separately).
- **Menu-bar Seminar toggle.** A "Seminar (next recording)" toggle makes the
  next Start run `onoats bot --category seminars`; it resets when that session
  ends. Requires `seminars` in `config.toml` `[categories] set`.
- **STT server self-healing.** New optional `[stt].launchd_label` (env
  `STT_LAUNCHD_LABEL`) names the `launchctl` job onoats may restart when the
  STT server is unreachable. When set, both the startup preflight and a live
  session's exhausted reconnect backoff fire one
  `launchctl kickstart -k gui/$UID/<label>`, capped by a process-wide,
  label-keyed cooldown shared by the mic and system pipelines. Recovery is
  reported only after a handshake actually succeeds (never on `launchctl`'s
  exit code) and surfaces in `onoats status` / the menu bar via the `stt`,
  `stt-mic` and `stt-system` warning branches. Absent by default — today's
  behaviour is unchanged for existing installs.
- **Onoats.app launch at login.** New optional `[app].launch_at_login` (Swift
  side only; the Python config reader never reads it) registers or unregisters
  the menu-bar app with `SMAppService` at launch. Absent means *no action at
  all* — an out-of-band login-item registration is never touched; an explicit
  `false` unregisters. A malformed config value or a failed register/unregister
  call surfaces as a `⚠` login-item warning line in the menu bar (does not
  block Start/Stop).

### Changed

- `status.warning` is now written per branch (`set_warning_branch`) instead of
  whole-field, so the capturer's `mic`/`system` warnings and the new `stt*`
  warnings coexist and clear independently. On-disk format and
  `STATUS_SCHEMA_VERSION` are unchanged.
- `onoats init` no longer drops `[stt].launchd_label` or the `[app]` section
  when regenerating `config.toml` on a re-run.
- **Credential redaction (`onoats._redact`) rewritten.** The tiered scanner
  (three widening searches, each with its own accept conditions and its own
  vetoes) is replaced by a single candidate scan behind positive gates.
  Four credential leaks are closed — a veto added for one tier had been
  silently disabling a protection another tier relied on, which is why each
  previous round's patch reopened an older leak from a new angle. Also
  closed: a password containing `://` leaked its username and password
  prefix verbatim. The specification is now a generated sweep in
  `tests/test_redact.py` (every combination of scheme, username shape,
  password delimiter, host shape and trailing prose — ~2000 cases), not a
  hand-picked case list; hand-picked lists are what missed every gap.
- `safe_exc_text()` now drops a URI's query string as well as its userinfo,
  matching what the whole-URI display call sites already did. A
  `?token=...` in an operator-supplied `STT_WS_URI` was reaching the
  reconnect warning and the status-file warnings verbatim inside
  `websockets.InvalidURI`'s message. New `display_uri()` is the single
  owner of the redact-then-strip-query composition both display call sites
  had been open-coding.

### Fixed

- **Capturer mic no longer wedges when the first CoreAudio bind stalls.** The
  first `bind()` runs off the main thread with a 5 s bounded wait, so the
  capturer reaches `streaming` and handles signals even if `AudioDeviceStart`
  blocks in coreaudiod (seen 60+ s on the built-in mic). While unbound it
  retries on fresh threads (every 10 s, up to 3); a late bind that loses the race
  discards its own IOProc. A bound mic that delivers no real data for 10 s is
  rebound (mic only — the system tap legitimately goes quiet).
- Redaction no longer destroys the hostname it was protecting. A ported,
  path-and-query-bearing URI (`wss://host:443/v1?redirect=user@example.com`)
  had its real host discarded and one fabricated from the query's tail; so
  did any message where a real credential was followed by an unrelated
  email address in trailing prose. Both reached `onoats status` and every
  STT log line.
- STT shutdown no longer burns the full reader-join timeout on every close.
  `_graceful_close` cleared the reader's ownership handle before sending
  `session.close`, so the reader discarded the `session.closed` ack the
  close was waiting for — several seconds of dead shutdown time per
  pipeline, doubled for the mic/system pair.
- Cancelling an STT connect between the handshake and the `session.update`
  ack no longer leaves the instance marked connected on an unconfigured
  session.

## [1.2.0] - 2026-06-28

### Changed
- Bumped `pipecat-local-stt-server` from `>=0.1.2,<0.2` to `>=0.3.3,<0.4`,
  keeping the bundled client library in lockstep with the running server
  generation. 0.3.3 adds server-side UDS trust-boundary hardening (0700
  socket-directory enforcement + peer-credential `403` for cross-uid
  connections); the wire protocol stays `"0.1"`, so the recorder's client
  code is unchanged. `websockets` now resolves to 16.0 (satisfies onoats's
  `>=13` and the server's new `>=16,<17`). **Operator note:** the 0.3.3
  server refuses to start on a legacy `0755` socket dir — re-run the
  server installer (don't `git pull` + bare `launchctl kickstart`) so it
  self-heals `0755`→`0700` and restarts in one step.

### Added
- `onoats stop` subcommand: signal the running recorder to stop gracefully
  (SIGTERM → drain + final flush, then exit). It is a behavioural twin of
  `onoats flush` and reuses the same identity gate (`resolve_flush_target`:
  marker + cmdline-fingerprint + liveness), so it only ever signals the verified
  recorder and never a recycled pid — which matters more than for flush because
  SIGTERM kills by default. Returns on signal delivery, not confirmed exit; like
  flush, `onoats stop --help` resolves without booting a service.
- Menu-bar **Stop now works for orphaned/external sessions**: a GUI-started
  recorder orphaned by an app crash (seen as `running(ours: false)` on relaunch),
  or any terminal-started session, can be stopped from the menu. Owned sessions
  keep the in-handle `Process.terminate()`; verified external sessions route
  through `onoats stop`. The menu shows "stopping (draining)…" for the whole
  drain and flips to Stopped only when the supervisor actually exits (polled),
  never faking a terminal state. (Completes the stoppable-orphan-session fix.)

### Fixed
- **Stop→immediate-start pid-file race.** `onoats stop` returns on signal
  delivery, not exit, so a new `onoats bot` launched during the old recorder's
  drain could overwrite the draining recorder's pid file — and the drainer would
  then unlink the *new* recorder's file, leaving it invisible to
  `status`/`stop`/`flush`. Guards close this: (1) an **atomic `flock`
  single-instance lock** acquired before any capture side effect — the socket
  supervisor takes an exclusive `flock(LOCK_EX|LOCK_NB)` on `.active/onoats.lock`
  *before spawning the capturer*, `run_onoats_dual` *before opening PortAudio*, and
  `run_onoats` (`bot-single` / `python -m onoats`) *before importing the native
  deps*, so of N racing starts exactly one wins and the rest raise
  `RecorderAlreadyRunningError` **before touching CoreAudio/TCC/a device**; held
  for the whole process lifetime and released by the kernel on exit (graceful or
  crash), so there is no stale lock to reclaim, and a chained `onoats stop &&
  onoats bot` cleanly refuses until the drainer's process exits; (2) the identity
  check (`resolve_flush_target`) remains as a secondary guard refusing a verified
  or indeterminate-but-live recorder (legacy/cross-version), never blocking on a
  stale/recycled/foreign pid; (3) pid-file writes are atomic (temp + `os.replace`,
  never a truncating in-place write) so a concurrent reader never sees an
  empty/partial file; (4) pid-file removal is ownership-checked and fails closed —
  a recorder unlinks only a file that still records *its own* pid, and leaves an
  unreadable/foreign record in place rather than deleting a newer recorder's
  (possibly in-progress) file; (5) `stop`/`flush` stale cleanup is
  **compare-and-unlink** (not a blind `unlink`) so a fresh recorder that won the
  lock and wrote its pid in the resolve→cleanup window is never deleted. The menu's external Stop also re-enables itself if
  the `onoats stop` subprocess fails or exits non-zero (e.g. a stale installed
  CLI), rather than wedging the only Stop control until app restart.

## [1.1.0] - 2026-06-12

First PyPI release (`pip install onoats` / `uv tool install onoats`).

### Changed
- `pipecat-local-stt-server` is now consumed from PyPI (`>=0.1.2,<0.2`)
  instead of a git-URL pin — `0.1.2` is the release of the exact commit
  previously pinned (`5062b98` == tag `v0.1.2`). This removes the
  direct-reference metadata PyPI rejects, unblocking publication. Packaging
  metadata (readme, authors, URLs, classifiers) added for the PyPI page.

### Added
- Tag-triggered PyPI publish via GitHub Actions trusted publishing
  (`.github/workflows/release.yml`): pushing a `v*` tag runs the full suite
  plus two guards (tag == pyproject version; no direct-URL deps in wheel
  metadata), then publishes via OIDC behind the `pypi` GitHub environment —
  no stored token.
- `[stt] language` in `config.toml`: the STT decode language is now a
  first-class config key (env `STT_LANGUAGE` > legacy alias `STT_WS_LANGUAGE`
  > `[stt].language` > `en`),
  shared by every launch path (CLI, menu-bar app, `onoats init`). `auto`
  means auto-detect and maps to `None` at the backend boundary. The local
  whisper/MLX branches now honour it too (they previously hardcoded `en`);
  Deepgram does not consume it. `onoats init` prompts for it in the local
  STT branch. (PR #22)

### Fixed
- Review fixes on the language key (PR #22): a whitespace-only
  `[stt].language` now falls back to `en` instead of reaching the backend as
  `language=""`; non-interactive `onoats init` re-runs carry an existing
  `language` forward instead of silently erasing it; switching the wizard to
  Deepgram preserves the key for a later switch back.

## [1.0.0] - 2026-06-12

First stable release. Closes out the 0.9.x series' 1.0.0 gates: pre-socket
tap preflight (PR #17), BlackHole prose pruning + the `setup-cli` install
path (PR #18), and the ConfigStore TOML-subset parity suite with its CRLF
fix (PR #19).

### Added
- `make -C native setup-cli` (release-plan Phase 8): one-command CLI +
  native-capture install (cert → capturer build/sign → CLI shim → `onoats
  init`) that skips the menu-bar app bundle. README now documents the three
  install paths side by side: menubar (`setup`), CLI + native capture
  (`setup-cli`, macOS 14.4+), and CLI + PortAudio (toolchain-free, see
  `docs/blackhole-fallback.md`).

### Changed
- BlackHole prose pruned to the conservative keep-list (release-plan
  Phase 8): redundant README mentions and the `pyproject.toml` `[macos]`
  comment now point at `docs/blackhole-fallback.md`; the `_LOOPBACK_HINTS`
  auto-detection, no-loopback NOTE, backend help text, and all config-wiring
  tests are unchanged.
- Pre-socket tap preflight (release-plan Phase 7, PR #17): the capturer makes
  the TCC-prompting tap call **before** binding its sockets, announced by
  `ONOATS-EVENT waiting-for-permission`. A first Start with the Screen &
  System Audio Recording dialog unanswered no longer dies at ~10 s — the
  supervisor extends its socket wait once (+120 s) and surfaces "waiting for
  the system-audio permission prompt" in the status file / menu bar.
- rc=11 `exit_reason` renamed `system-audio-denied` → `system-audio-failed`:
  a TCC denial never exits the capturer (denied taps deliver zeros and
  surface as the zero-run warning); rc=11 fires only on genuine tap API
  failure.

### Fixed
- Menu-bar settings edits no longer corrupt a `config.toml` with CRLF line
  endings (release-plan Phase 9): ConfigStore's line scan trimmed with a
  whitespace set that excludes `\r`, so CRLF section headers were never
  matched and `writeValue` appended a duplicate section that fails TOML
  parsing. Untouched lines keep their CRLF bytes verbatim; the edited line
  is written with LF. Pinned by the new TOML-subset parity suite
  (12 cases: comments, whitespace variants, absent section/key, duplicate
  keys, non-string neighbours, byte-identity, CRLF).
- Mic silence pacer now activates before the HAL bind, so a slow bind
  (pending TCC dialog, Bluetooth device activation) can no longer trip the
  recorder's 10 s read-idle and kill the session.
- Latent start-timeout stamping bug: the prestart failure stamp read the
  capturer's exit code after reaping it, so a hung-but-alive capturer was
  mislabeled `capturer-start-failed`; `capturer-start-timeout` is now
  reachable end-to-end.

## [0.9.0] - 2026-06-11

Milestone B: native macOS capture + menu-bar app (PR #5, `16da012`; docs
ride-alongs PR #6 `6aa0025`, PR #7 `8db8840`).

### Added
- Native macOS system-audio capture via a Core Audio process tap
  (`onoats-capturer` Swift binary); no loopback driver needed on macOS 14.4+.
- SwiftUI menu-bar app (`Onoats.app`): Start/Flush/Stop, inline mic picker
  (sets the macOS default input), STT service picker, data-dir chooser,
  status display.
- Per-chunk capture-generation stamping — each queued audio chunk carries its
  generation's format and resampler, preventing stale-format races on device
  switch.
- Self-signed signing identity workflow: `make -C native cert` (refuses to
  regenerate an existing cert) + `make -C native install` / `install-cli`.
- Sustained all-zero-input detector (30 s) in the capturer — surfaces a
  denied system-audio grant as a WARNING instead of silent empty recordings.
- Kill-×3 tap/aggregate residue smoke (`native/residue_check.sh`) and
  one-command wire smoke (`native/smoke_wire_check.sh`).

### Changed
- The native capturer is the default macOS capture story;
  BlackHole/PortAudio demoted to the documented fallback (macOS 13.x–14.3 /
  off-mac).
- `ConfigStore` (menu bar) writes TOML with correct basic-string escaping;
  data-dir handling made canonical and per-session.

### Fixed
- Pre-start capturer death now writes a status record — a denied grant no
  longer surfaces as "failed: graceful".
- Realtime-thread logging and state races; fail-loud flush path; IOProc
  zero-guard.

### Notes
- The runtime dependency `pipecat-local-stt-server` is intentionally
  git-pinned (`pyproject.toml`) — correct for the from-source install story;
  revisit only if PyPI publishing is ever taken up.

## [0.8.0] - 2026-06-09

Milestone A: socket audio transport + supervisor (PR #4, `1f9dfdc`).

### Added
- `UnixSocketAudioTransport` — framed-PCM16 Unix-socket audio input pipeline
  with bounded staging, downstream-queue gating, and fail-loud fatal errors.
- `AUDIO_SOURCE=portaudio|socket` backend switch, branched in exactly one
  place per layer.
- CLI supervisor: private `0700` socket dir, per-session generation nonce
  (handshake-enforced), bounded socket-appearance wait, process-group
  teardown on both crash and graceful paths.
- Audio-socket wire contract document (`docs/audio-socket-contract.md`) with
  a parity test that fails CI when doc and code constants drift.
- `AGENTS.md` contract notes; dev-plan review-marker CI gate
  (`scripts/check_review_markers.py`).

### Changed
- Capturer environment built from a deny-by-default allowlist (blocks DYLD
  injection); capturer spawned in an isolated session so terminal signals
  don't trip the fail-loud path.

### Fixed
- Transport failures are fatal upstream errors, so the recorder terminates
  instead of hanging; handshake reads bounded by the idle watchdog; tilde
  expansion on socket paths; capturer group swept on the crash path.

## [0.7.0] - 2026-06-08

Packaging and extraction era: standalone `onoats` package (untagged;
PR #1 `7f33e72`, PR #2 `645d90b`, PR #3 `8e6c165`, plus direct commits).

### Added
- `src/onoats/` installable package layout, extracted from the `bot/`
  monolith; `onoats init` CLI; CI with ruff + PortAudio build steps.
- Configurable `[storage].data_dir` (`config.toml` + `onoats init
  --data-dir`); XDG data paths.
- `STT_WS_LANGUAGE` env to control the websocket decoder language.

### Changed
- `config.toml` honoured in the recorder process for STT and device
  settings; SQLite overlay removed; transcript date grouping uses local
  date, not UTC.
- STT server renamed `onoats-stt` → `pipecat-stt` (server v0.2.0): socket
  paths and labels updated.

### Fixed
- STT RSS probe resolves `stt_server` from the config-layered env (PR #1).
- Flush (SIGUSR1) verifies live process identity before signalling — a stale
  PID file can no longer kill an unrelated process (PR #2).
- Shutdown drains the final transcript segment before flush; Ctrl+C cancel
  timeout capped (no more ~20 s hang); device provenance logged accurately
  (PR #3).

## [0.5.0] - 2026-05-21

Dual-input diarization and STT-service era (untagged; pre-extraction
history, cited by merge SHA).

### Added
- Standalone Whisper WebSocket transcription server with a Pipecat
  `STTService` wrapper and launchd auto-restart (`c4f08d5`).
- STT health preflight, status probe, and `./onoats stt` wrapper
  (`e40f2de`).
- Live passive transcript view with rotation and orphan guards (`2536687`).
- SmartTurn V3 read-only shadow observer on the `me` branch + raw PCM dump
  for offline A/B testing (`0e4ae64`).
- Parakeet ASR backend with per-server multi-ASR selection (`21ebfae`).
- Cron-driven post-processing worker decoupled from the bot harness; the
  bot rotates session files instead of processing in-flight (`4d54b88`,
  the `stt-extraction-base` tag's commit).

### Changed
- Dual-input pipeline became the default bot path — coarse Me/Them
  diarization via two PortAudio branches (`196aef2`).
- Post-processing queue rebuilt as an FSM; the bot harness no longer owns
  worker state (`4d54b88`).

### Fixed
- Continuation-flush session-file swap race; speaker-label plumbing and
  source resolution; STT reconnect backoff made exponential (0.5 → 8 s);
  long turns chunked.

## [0.3.0] - 2026-04-16

Processing-pipeline era (untagged; pre-extraction history).

### Added
- Topic discovery, collation, and management pipeline (`6124d56`).
- Multi-task LLM benchmark, LM Studio provider, per-task LLM routing, and
  manual transcript flush via Ctrl+T / `./onoats flush` (`ced152a`).
- "seminars" processing category + `--category` bot CLI flag (`81afbc0`).

### Fixed
- Timeline corruption: ownership-aware rollback + cross-midnight concat in
  segmenter/classifier/merge (`7b97d7e`).
- PID-file identity hardened; pipeline cancel interruptible on Ctrl+C
  (`ced152a`).
- `ONOATS_DATA_DIR` tilde expansion across all entry points.

## [0.1.0] - 2026-04-04

Initial recorder (untagged; root commit `d645650`, 2026-03-30).

### Added
- Pipecat-based meeting recorder: PortAudio input, silence detection,
  transcript buffering, Ctrl+C graceful shutdown with the current session
  processed before exit.
- SQLite overlay, web intelligence layer, and transcript management
  (`3d36ae3`).
- Collation service: living documents aggregated from related idea
  transcripts (`5cd908c`).
- LLM transcript cleanup + dictionary/provenance plumbing (`9d974c1`).
