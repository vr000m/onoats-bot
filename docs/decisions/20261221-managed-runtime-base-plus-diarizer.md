# The managed runtime ships base plus diarizer; Whisper and Deepgram are on-demand add-ons

**Status**: superseded
**Date**: 2026-12-21
**Applies to**: pyproject.toml, uv.lock, native/*, src/onoats/runtime.py, src/onoats/stt/*, src/onoats/processors/diarization_*
**Supersedes**: none
**Superseded by**: 20261223-deepgram-needs-no-runtime-add-on.md
**Source plan**: docs/dev_plans/20261218-chore-release-upload-signed-app.md

## Decision

The runtime that the menu-bar app installs has three layers. The default layer is the pipeline, Silero VAD, smart-turn, the WebSocket STT client and the Nemotron diarizer (`mlx`, `mlx-audio`, `huggingface-hub`, `transformers`). Whisper (`faster-whisper` plus `mlx-whisper`) and Deepgram install on demand, when the user picks that service in first run or in Settings. The managed runtime's base does not carry `pipecat-ai[webrtc]`, `[google]`, `[runner]` or `[soundfile]`, because nothing in `src/onoats` imports them. Diarization should work with every STT service, not only `websocket`, and later for the `me` channel too; that is a separate plan (`docs/dev_plans/20261221-feature-diarization-all-stt-and-me-channel.md`) that settles before 1.9.0 is released, and until it lands the startup preflight keeps refusing diarization for other services.

## Why

Measured in scratch venvs with pipecat 1.18.0: the base is 185 MB, base plus diarizer 571 MB, and a full Whisper install 1.3 GB, against 1.3 GB for everyone under the single `macos` closure. Whisper and Deepgram users pick a service after install, so the app needs a way to add packages later anyway. The owner expects the diarizer to be used far more than the other options. The refusal for non-`websocket` services was an oversight, not a design goal.

## Alternatives rejected

- One `macos` closure for everyone: 1.3 GB, mostly `torch`, `mlx-whisper` and their dependencies that WebSocket and Deepgram users never import.
- Diarizer as an on-demand add-on only: it would cost the main user an install step for the feature they rely on.
- Installing the diarizer for WebSocket users only: it contradicts the goal of diarization for every service.

## Consequences

- The 1.9.0 plan carries this layering (requirements 3, 5, 7, 8 and 14), reviewed through three `/review-plan` passes. The spike's size numbers still come from the single `macos` closure and are folded in when the spike reports.
- The layers are `pyproject.toml` dependency groups (`runtime-base`, `runtime-diarization`, `runtime-whisper`, `runtime-deepgram`), which are not published in the wheel, and the app's hashed requirements files are exported from them. The published package, its extras and a plain `uv tool install onoats` do not change. Verified with `uv export --only-group` against the pinned `uv`: the base group exports 51 packages.
- Not verified: the diarizer's full `feed()` run in a base-plus-diarizer venv (only its contract tests pass), and the Whisper add-on's behaviour when installed after the version directory is published.
- Diarization for Whisper and Deepgram needs its own plan. The Deepgram path in particular needs a different way to map its word timings onto the diarizer timeline.
- With Whisper as the first-run default, the default click-through installs base, diarizer and Whisper, about 1.5 GB, more than the rejected single 1.3 GB closure, and the diarizer cannot label Whisper output in 1.9.0. The owner accepts this: the diarizer work is its own plan, runs in a separate worktree and settles before 1.9.0 is released, so the default path gains a working diarizer before the release goes out.
