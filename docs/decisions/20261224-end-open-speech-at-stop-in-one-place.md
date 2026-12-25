# Speech still open at Stop is ended in one place

**Status**: active
**Date**: 2026-12-24
**Applies to**: src/onoats/processors/recorder_vad.py, src/onoats/dual.py, src/onoats/__main__.py, src/onoats/stt/*
**Supersedes**: none
**Superseded by**: none
**Source plan**: docs/dev_plans/20261221-feature-diarization-all-stt-and-me-channel.md

## Decision

Every recorder pipeline uses `RecorderVADProcessor`, never pipecat's `VADProcessor`. When the session ends with speech open, it reports the end of that speech just before the `EndFrame`. After that it lets no audio and no VAD frame through.

## Why

pipecat's segmented STT services throw away a segment that has no VAD stop when the session ends, so the last words before a Stop were lost. To the rest of the pipeline the added stop is an ordinary one, so the STT services, the span queue and the labeler need no rule of their own.

## Alternatives rejected

- Leave it and document it: the owner chose to keep the last words.
- Handle it in each STT service: the same rule several times, and the span queue could get out of step with the segments.

## Consequences

- A new pipeline or STT service gets this by using `RecorderVADProcessor`.
- Speech that the VAD has not confirmed yet (its first 0.2 s) is still not transcribed, and a cancel still drops open speech.
- Streaming Deepgram also waits at Stop for its last answers, at most 2 s after the last request.
