# The managed runtime ships base plus diarizer; only Whisper is an on-demand add-on

**Status**: active
**Date**: 2026-12-23
**Applies to**: pyproject.toml, uv.lock, native/*, src/onoats/runtime.py, src/onoats/stt/*, src/onoats/processors/diarization_*
**Supersedes**: 20261221-managed-runtime-base-plus-diarizer.md
**Superseded by**: none
**Source plan**: docs/dev_plans/20261218-chore-release-upload-signed-app.md

## Decision

The runtime that the menu-bar app installs has two layers. The default layer is the pipeline, Silero VAD, smart-turn, the WebSocket STT client, Deepgram and the Nemotron diarizer (`mlx`, `mlx-audio`, `huggingface-hub`, `transformers`). Whisper (`faster-whisper` plus `mlx-whisper`) installs on demand, when the user picks it in first run or in Settings. There is no Deepgram add-on. The base does not carry `pipecat-ai[webrtc]`, `[google]`, `[runner]` or `[soundfile]`, because nothing in `src/onoats` imports them. Diarization should work with every STT service, not only `websocket`, and later for the `me` channel too; `docs/dev_plans/20261221-feature-diarization-all-stt-and-me-channel.md` covers that, and until it lands the startup preflight keeps refusing diarization for other services.

## Why

The earlier record made Deepgram an add-on because pipecat 1.18.0 needed `deepgram-sdk` for it. pipecat 1.19.0, now in `uv.lock`, connects to Deepgram with `websockets`, and its `deepgram` extra lists no packages, so the add-on would install nothing. Checked on 2026-12-23 in a venv with only the base packages and pipecat 1.19.0 (45 packages, 182 MB): the recorder's Deepgram service is built there, and the check at Start reaches Deepgram and reports a refused key.

The rest is unchanged. Measured with pipecat 1.18.0, base plus diarizer is 571 MB and a full Whisper install 1.3 GB. The owner expects the diarizer to be used far more than the other options.

## Alternatives rejected

- An empty `runtime-deepgram` group, kept in case Deepgram needs packages again: an install step that installs nothing.
- One `macos` closure for everyone: 1.3 GB, mostly `torch`, `mlx-whisper` and their dependencies that WebSocket and Deepgram users never import.
- Diarizer as an on-demand add-on only: it would cost the main user an install step for the feature they rely on.
- Installing the diarizer for WebSocket users only: it contradicts the goal of diarization for every service.

## Consequences

- The layers will be three `pyproject.toml` dependency groups (`runtime-base`, `runtime-diarization`, `runtime-whisper`), planned and not in the repo yet. They are not published in the wheel, and the app's hashed requirements files will be exported from them. The published package, its extras and a plain `uv tool install onoats` do not change.
- The 1.9.0 plan still describes `runtime-deepgram`, `native/requirements-deepgram.txt` and a test that its closure holds `deepgram-sdk`. That text is under the plan's review marker, so it has to be changed and reviewed again before the installer is built.
- The managed runtime needs pipecat 1.19.0 or newer. With an older one, Deepgram would need `deepgram-sdk` again.
- Not verified: the diarizer's full `feed()` run in a base-plus-diarizer venv (only its contract tests pass), and the Whisper add-on's behaviour when installed after the version directory is published.
- Diarization for Deepgram needs a different way to map its word timings onto the diarizer timeline.
- With Whisper as the first-run default, the default click-through installs base, diarizer and Whisper, about 1.5 GB, more than the rejected single closure, and the diarizer cannot label Whisper output until the diarization plan lands. The owner accepted this on 2026-12-21.
