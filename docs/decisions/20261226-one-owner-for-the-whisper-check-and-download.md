# One module owns the Whisper cache check and download

**Status**: active
**Date**: 2026-12-26
**Applies to**: src/onoats/stt/whisper_download.py, src/onoats/stt/whisper_model.py, src/onoats/cli.py, src/onoats/runtime.py, native/onoats-menubar/Sources/*
**Supersedes**: none
**Superseded by**: none
**Source plan**: docs/dev_plans/20261218-chore-release-upload-signed-app.md

## Decision

`src/onoats/stt/whisper_download.py` is the only owner of the Whisper cache check (`model_folder`) and download (`ensure_whisper_model`). The recorder and `onoats model status|download` both call it, and the app must go through the command (built in the Native step). `whisper_model.py` holds the model names, their fallback and the checks for MLX, and no cache check or download. `onoats model` is for Whisper only; the diarizer has its own `onoats diarizer` commands.

## Why

Two owners of the same check would drift. The existing one already runs the download in a child process that Stop can kill. Sharing one download environment makes an `HF_ENDPOINT` mirror work everywhere.

## Alternatives rejected

- A second cache check and download in `whisper_model.py` for the command: it could disagree with the recorder about whether a model is complete.

## Consequences

- A change to the required file set or the download environment is made once, in `whisper_download.py`.
- The app must not look in the Hugging Face cache itself.
