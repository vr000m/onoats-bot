# Only the MLX Whisper decode is locked, not all MLX work

**Status**: active
**Date**: 2026-12-23
**Applies to**: src/onoats/stt/whisper_mlx.py, src/onoats/stt/whisper_service.py, src/onoats/processors/diarization_feeder.py
**Supersedes**: none
**Superseded by**: none
**Source plan**: docs/dev_plans/20261221-feature-diarization-all-stt-and-me-channel.md

## Decision

One process-wide lock lets a single `mlx_whisper.transcribe` call run at a time. The diarizer does not take that lock, so it can run while Whisper decodes.

## Why

The recorder's two Whisper services share one MLX model, and two decodes at once crashed the process or turned every later line into the same wrong text. The crash happened without the diarizer too. Measured on 2026-12-21 on the maintainer's M4 Max, 30 minutes each on the same recordings: with the Whisper-only lock the diarizer's p95 window time was 0.697x of audio time, and with one lock around all MLX work it was 0.971x. Neither run crashed. The diarizer shuts itself off after five windows in a row over 0.8x.

## Alternatives rejected

- One lock around all MLX work: it slowed the diarizer past the 0.8x limit and prevented no extra crash.
- An asyncio lock around `run_stt`: cancelling `run_stt` does not stop its thread, so the lock would be free while the decode still runs.

## Consequences

- When both sides talk at once, one side's line waits for the other's decode.
- Any new code that calls `mlx_whisper.transcribe` must go through `serialize_mlx_whisper`.
- That the diarizer and Whisper can safely use MLX at the same time is measured, not guaranteed. Repeat the 30-minute test when `mlx`, `mlx-whisper` or `mlx-audio` changes version.
- Not measured: slower Macs and models larger than `large-v3-turbo`.
