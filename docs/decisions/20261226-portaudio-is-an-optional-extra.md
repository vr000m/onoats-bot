# PortAudio is an optional extra

**Status**: active
**Date**: 2026-12-26
**Applies to**: pyproject.toml, uv.lock, src/onoats/config/audio_devices.py, src/onoats/dual.py, src/onoats/__main__.py, src/onoats/cli.py, src/onoats/init.py
**Supersedes**: none
**Superseded by**: none
**Source plan**: docs/dev_plans/20261218-chore-release-upload-signed-app.md

## Decision

PyAudio is installed only by the `portaudio` extra. The base package and the app's runtime do not carry it. Code that needs it calls `audio_devices.require_portaudio()` first, before any check that can download a model.

## Why

The app records through the native capturer and never uses PyAudio. PyAudio has no macOS wheel, so it needs a compiler and Homebrew's PortAudio, which would defeat a one-click first run.

## Alternatives rejected

- Keep PyAudio in the base package: every app user would need a compiler and Homebrew.

## Consequences

- `portaudio` is still the default audio source, so a plain install that records through it stops with an error naming `onoats[portaudio]`.
- `onoats init` skips its device step without PyAudio and still writes the config.
- `import onoats.cli` and `import onoats.dual` must work without PyAudio.
