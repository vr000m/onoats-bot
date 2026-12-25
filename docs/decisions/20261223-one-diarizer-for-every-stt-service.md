# One diarizer labels every STT service, matched by segment order

**Status**: active
**Date**: 2026-12-23
**Applies to**: src/onoats/stt/*, src/onoats/processors/diarization_*, src/onoats/runtime.py, src/onoats/dual.py
**Supersedes**: none
**Superseded by**: none
**Source plan**: docs/dev_plans/20261221-feature-diarization-all-stt-and-me-channel.md

## Decision

The local Nemotron diarizer is the only source of speaker labels, whichever STT service is chosen. A transcript is matched to the diarizer's timeline by the audio span of its VAD segment, and segments are matched to spans by order: one span per VAD stop, taken when `run_stt` starts. `SegmentSpanMixin` is the only code that keeps those spans. An STT service may be used with diarization only if its class passes `segmented_stt_orders_spans`; any other class is refused by name before recording starts. For Deepgram this means that the `them` side sends one pre-recorded request per segment, while `me` keeps streaming.

## Why

One way of matching serves all three services, so there is one set of rules to test. A wrong match puts the wrong speaker on a line without any error, so a class that cannot be checked is refused. Whisper and Deepgram build their transcript frames inside pipecat, so only a wrapper around `run_stt` can add the span.

## Alternatives rejected

- Deepgram's own speaker labels (`diarize`): the owner wants one diarizer for every service.
- Streaming Deepgram on the `them` side, matched by word times: the streaming class cannot pass the order check, and a second way of matching would need its own proof.
- Separate span handling in each service: three copies of the same rules.

## Consequences

- A new STT service gets labels by putting `SegmentSpanMixin` first in its bases and passing the order check. It also joins the check in `.github/workflows/pipecat-drift.yml`.
- A pipecat release that changes how segments are queued makes the check refuse diarization until the check is extended. The drift workflow is there to find that first.
- With diarization on, Deepgram's text for `them` arrives after each segment ends, not while the person speaks.
- CPU Whisper has no labels.
