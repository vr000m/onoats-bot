# Task: Diarization for the `me` channel (Part B)

**Status**: Not Started
**Component**: recorder, stt
**Plan format**: 2
**Assigned to**: Claude (separate worktree session)
**Priority**: Medium
**Branch**: `feature/diarization-me-channel`, cut from `main` after Part A merges
**Created**: 2026-12-21
**Completed**: YYYY-MM-DD (fill when done)

## Objective

Let the Nemotron speaker diarizer also label the `me` (mic) channel, off by default, without changing how `them` is labelled.

## Context

Split out of `docs/dev_plans/20261221-feature-diarization-all-stt-and-me-channel.md` ("Part A") during its first `/review-plan` run on 2026-12-21, so that a `/conduct` run of Part A cannot walk into this work. That review covered these phases, and its accepted findings are folded in below. This file still needs its own `/review-plan` before Phase 1, because Part A changes the code it builds on. It does not gate 1.9.0.

Today the `me` arm is structurally untouched: no processor in `mic_arm`, and `stamp_segment_samples` is set only on the system STT. `docs/queue-contract.md` says labels are unique within a run and `(run_id, speaker_label)` identifies one diarization slot.

## Requirements

1. **Separate switch.** `[stt].diarization_me` and `ONOATS_DIARIZATION_ME`, default off, parsed like `diarization`. It never reuses the `them` flag, and either switch works without the other.
2. **Own diarizer, shared numbering.** The mic arm has its own feeder, worker, timeline and re-mint clock. Both timelines draw label numbers from one shared per-run counter, so no label is used by both channels in a run and the published key `(run_id, speaker_label)` stays valid. `me` labels therefore need not start at `S1`.
3. **JSONL and render.** `speakers` and `overlap` are allowed on `me` utterances and rendered as `Me (S2)`. The fields are additive. `session_meta` records which channels were diarized; Phase 0 fixes the key's name.
4. **Preflight.** The extra, weights and Part A's per-class service check apply when either switch is on, in the supervisor before the capturer spawns and in `run_onoats_dual`.
5. **Affordable, or not built.** Phase 0 measures two diarizers with live STT. If the limits are missed, this plan is dropped or reshaped, not forced.
6. **Off means absent.** With the `me` switch off, the pipeline, JSONL and config behaviour are the same as after Part A.

## Review Focus

- A second model load: memory, and MLX contention between two diarizers and two STT arms.
- Label uniqueness across channels, including after an idle re-mint.
- The JSONL consumer is outside this repo; its tolerance for `me` labels is an assumption until Phase 0 checks it.
- The `me`-untouched pins are rewritten, not deleted.

## Implementation Checklist

Phase 0 is hand-run and blocks Phase 1.

### Phase 0: Go/no-go (by hand)

**Goal:** Decide from measurements whether this is worth building.

- In one process, run two diarizers at the same time with both STT arms active, for 30 minutes on the reference Mac (the maintainer's M4 Max, 128 GB). Measure with `websocket`, and with Whisper if Part A supports it. Pass means no crash, no degrade WARNING and p95 window time under 0.6x of audio time for each worker. Record peak RSS and have the owner accept it. Smaller Macs stay untested, and the docs say so.
- Read the session consumer's parser, or ask its owner: does it accept `speakers` on `me` utterances, and how does it key labels? Record the answer.
- Name the `session_meta` key that records the diarized channels.

### Phase 1: `me` channel diarization

**Impl files:** `src/onoats/dual.py, src/onoats/cli.py, src/onoats/runtime.py, src/onoats/__main__.py, src/onoats/init.py, src/onoats/config/__init__.py, src/onoats/stt/diarization_timeline.py, src/onoats/jsonl.py, src/onoats/display_labels.py, src/onoats/render.py, src/onoats/categories.py, src/onoats/processors/transcript_buffer.py, src/onoats/processors/live_terminal.py`
**Test files:** `tests/test_dual_socket_source.py, tests/test_socket_supervisor.py, tests/test_runtime_preflight.py, tests/test_speaker_labels.py, tests/test_diarization_timeline.py, tests/test_diarization_labeler.py, tests/test_diarization_feeder.py, tests/test_categories.py, tests/test_config.py, tests/test_stt_config_wiring.py, tests/test_init.py`
**Test command:** `uv run pytest tests/test_dual_socket_source.py tests/test_socket_supervisor.py tests/test_runtime_preflight.py tests/test_speaker_labels.py tests/test_diarization_timeline.py tests/test_diarization_labeler.py tests/test_diarization_feeder.py tests/test_categories.py tests/test_config.py tests/test_stt_config_wiring.py tests/test_init.py tests/test_onoats_imports.py -q`
**Goal:** The mic channel can be labelled by its own diarizer, off by default, with no interaction with the `them` timeline beyond the shared label counter.

- Config key and env switch, with the `onoats init` carry-over in the same commit: `init.py` names each `[stt]` key it keeps, so a rerun would otherwise drop the new one.
- One predicate on `RecorderSessionConfig` for "any diarization", used at the supervisor gate in `cli.py` and in `dual.py`, so a `me`-only run is refused before the capturer spawns. `bot-single` ignores the new switch with the same kind of WARNING.
- A second feeder and labeler on the mic arm in the same positions as on the `them` arm: feeder immediately before `mic_stt`, labeler after `SourceTagger("me")`. The stamping argument is set on `mic_stt` only when the switch is on.
- The shared label counter is written by two worker threads, so it needs its own lock.
- Tests: env over file, blank env, a bad value with one WARNING, and default off; preflight with `me` only, both and neither; both channels labelled in one run with every `(run_id, label)` unique, including after an idle re-mint; the `session_meta` header for each switch combination; a labelled `me` JSONL and render round trip. Rename `test_me_frame_never_persists_label_keys` to say it covers an unlabelled `me` frame.

### Phase 2: Docs and pins

**Impl files:** `AGENTS.md, CHANGELOG.md, README.md, docs/configuration.md, docs/queue-contract.md, docs/decisions/20261221-managed-runtime-base-plus-diarizer.md`
**Test files:** `tests/test_dual_socket_source.py, tests/test_release_meta.py`
**Test command:** `uv run pytest tests/test_dual_socket_source.py tests/test_release_meta.py -q`
**Goal:** Every document that says `me` is never labelled now states the switch.

- `AGENTS.md`: rewrite "The `me` branch is structurally untouched" as untouched unless the `me` switch is on, with the pinned matrix covering both switches.
- `docs/configuration.md` ("The **me** channel is never diarized") and `docs/queue-contract.md` (the `me` omission rule, and that labels are unique across both channels), plus the `session_meta` key.
- `CHANGELOG.md` entry and decision-record update.

## Technical Specifications

### Files to Modify

- The files listed per phase. No new files are planned.

### Architecture Decisions

- Decision (grilled): one shared per-run label counter. Separate numbering from `S1` on both channels would let two people share a published `(run_id, speaker_label)` key; the cost is that `me` labels may not start at `S1`.

### Integration Seams

| Seam | Writer (task) | Caller (task) | Contract |
|------|---------------|---------------|----------|
| Label number | shared per-run counter (Phase 1) | both `DiarizationTimeline` instances | Monotonic, thread-safe, never reused in a run |
| `me` labels | mic-arm labeler (Phase 1) | `jsonl`, `display_labels`, `render`, external consumer | Additive fields; `(run_id, speaker_label)` stays unique |
| Any-diarization predicate | `RecorderSessionConfig` (Phase 1) | `cli` supervisor gate, `dual` | Both call sites gate on the same value |

## Testing Notes

### Test Approach

- Both-switch matrix for pipeline shape, preflight and `session_meta`; label uniqueness; JSONL round trip; render.

### Edge Cases to Test

- Both channels active and talking at once; `me` switch on with `them` switch off; one diarizer degrades while the other keeps labelling.

## Acceptance Criteria

- `me` labels appear only with the `me` switch on, never equal a `them` label in the same run, and survive the JSONL and render round trip.
- With the `me` switch off, behaviour is the same as after Part A.
- A `me`-only run with a missing extra, missing weights or an unsupported service is refused before the capturer spawns.
- The Phase 0 measurement and the consumer check are recorded in `## Findings`.
- Docs match the code. Full local suite, `ruff format` and `ruff check` clean; code reviewed.

<!-- reviewed: YYYY-MM-DD @ <hash> -->
<!-- /review-plan writes the marker line above. Everything below is the workspace: edits here do NOT invalidate the marker. -->

## Progress

- [ ] Phase 0: Go/no-go (by hand)
- [ ] Phase 1: `me` channel diarization
- [ ] Phase 2: Docs and pins

## Findings

- (append findings here as work proceeds)

## Issues & Solutions

### Issue 1: (none yet)

## Final Results

[Fill this section when the work is complete]
