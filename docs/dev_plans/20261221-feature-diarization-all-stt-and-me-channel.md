# Task: Diarization for every STT service, then the `me` channel

**Status**: Not Started
**Component**: recorder, stt
**Plan format**: 2
**Assigned to**: Claude (separate worktree session)
**Priority**: Medium
**Branch**: `feature/diarization-all-stt` (Part A, Phases 0-4); `feature/diarization-me-channel` (Part B, Phases 5-6), cut from `main` after Part A merges
**Created**: 2026-12-21
**Completed**: YYYY-MM-DD (fill when done)

## Objective

Make the Nemotron speaker diarizer label `them` speech for every STT service onoats can build (`websocket`, `whisper`, `deepgram`), not only `websocket`. Then let it label the `me` (mic) channel. The overlap contract stays as it is.

## Context

The `them`-channel diarizer shipped in v1.4.0 (`docs/dev_plans/20261007-feature-them-channel-diarization.md`). Its startup preflight refuses any service but `websocket` (`runtime._preflight_diarization`), which the owner calls an oversight (`docs/decisions/20261221-managed-runtime-base-plus-diarizer.md`). The 1.9.0 managed runtime ships the diarizer in its default layer, so a Whisper first-run user gets an install they cannot yet use for labels. Part A (Phases 0-4) must settle and merge before the 1.9.0 release PR (`docs/dev_plans/20261218-chore-release-upload-signed-app.md`). Part B (Phases 5-6) does not gate 1.9.0.

How labelling works today, from the code:

- The labeler maps a transcript frame to a time span through two frame attributes, `onoats_segment_start_sample` and `onoats_segment_end_sample`.
- Only `WebSocketSTTService` sets them. It appends one span per VAD stop to an ordered `_span_queue` before delegating to pipecat, and pops the head at the top of `run_stt`. That only works because pipecat's `SegmentedSTTService` hands segments to `run_stt` in VAD-stop order; `segmented_stt_orders_spans` checks that shape at startup.
- A frame with no span passes through unlabelled (`unstamped`).

What the other services are (pipecat 1.19.0 in `uv.lock`):

- Whisper (`WhisperSTTServiceMLX`, `WhisperSTTService`) are `SegmentedSTTService` subclasses that yield one `TranscriptionFrame` per segment and no word timestamps. The same stamping mechanism applies once something sets the span.
- Deepgram as built today (`RecorderDeepgramSTTService`, a `DeepgramSTTService` subclass that keeps reconnecting and reports its connection) is a streaming `STTService` with interim frames and no VAD-stop segments. Its words carry Deepgram's own `.speaker`. pipecat also ships `DeepgramSegmentedSTTService(SegmentedSTTService)`, which onoats does not use.

## Requirements

1. **One stamping owner.** The span-queue logic leaves `WebSocketSTTService` and lives in one leaf module that every stamped service uses. No second copy.
2. **Whisper.** With diarization on, both Whisper classes stamp spans and the labeler labels their frames. Constructing them stays lazy: no `faster_whisper`, `mlx_whisper` or `mlx_audio` import at module import time (`tests/test_onoats_imports.py`).
3. **Deepgram.** Resolve decision D1 in Phase 0, then implement it in Phase 3. Proposal: when diarization is on, build `DeepgramSegmentedSTTService` so the same VAD-stop ordering applies; fall back to mapping Deepgram word times onto the sample clock only if Phase 0 finds onoats depends on interim frames.
4. **Preflight.** `_preflight_diarization` accepts a service only when the concrete class it will construct is stamped and `segmented_stt_orders_spans` holds for it. Otherwise it refuses with a message naming the service. Refusal stays fatal (rc=1) before any capture side effect.
5. **Fail open is unchanged.** A diarizer failure never loses a transcript. A frame the labeler cannot place is passed through unlabelled with a reason code.
6. **Off means absent, and `me` stays untouched in Part A.** The flag-off pipeline, the utterance JSONL and the `me` arm are byte-identical to today until Part B.
7. **Overlap contract unchanged.** Labels stay per frame (`speakers`, `overlap`). This plan does not split a segment by speaker within a frame.
8. **Word-timestamp matrix (record only).** Phase 0 records, for each local-stt-server backend the toolbar exposes (`cohere`, `kyutai`, `mlx_whisper`, `moonshine`, `nemotron`, `parakeet`), whether the protocol or backend can return word timings. No implementation; the result decides whether a later plan is worth writing.
9. **`me` channel (Part B).** A separate default-off switch, its own diarizer instance and timeline, its own label numbering, additive JSONL fields, and a render form that does not collide with `them` (for example `Me (S1)`). Phase 0 measures the second diarizer's memory and CPU first; if it is not affordable on the target Macs, Part B is dropped or reshaped, not forced.
10. **No new dependencies.** The diarizer is already in the 1.9.0 default runtime layer; the Whisper add-on needs nothing extra. `uv export --only-group` output for the runtime groups does not change.
11. **Drift watch.** `.github/workflows/pipecat-drift.yml` and its probe cover each newly stamped class.
12. **Docs move with code.** The "Them-channel diarization invariants" in `AGENTS.md`, the `CHANGELOG.md` entry (user-first, per the repo rule) and the decision record are updated in the phase that changes the behaviour.

## Review Focus

- Mislabelling is worse than no label: every new stamping path must keep span-to-frame order exact, including pipecat's early-exit cases (`not is_usable`, empty segment).
- Import weight: `import onoats.cli` and the flag-off path must not pull in Whisper, `mlx` or `mlx_audio`.
- The `segmented_stt_orders_spans` probe is fail-closed and tied to `SegmentedSTTService` shapes; check it reads each new concrete class, not only the base.
- Deepgram D1: what changes for users if interim frames go away.
- Part B: second model load (memory, `coreaudiod`-style contention is not the issue here, MLX GPU contention is), label collision across channels, and the JSONL consumer's tolerance for new fields.
- The `me`-untouched pins in `tests/test_dual_socket_source.py` are rewritten in Part B, not deleted.

## Implementation Checklist

Order: Phase 0 is hand-run research (not `/conduct`-driven); tick it in `## Progress` when its findings are recorded. Run `/conduct` from Phase 1 for Part A. Part B is a second branch and a second `/conduct` run after Part A merges. Rebase onto `main` after Phase 2 of the 1.9.0 plan merges: both touch `runtime.py` and `dual.py`.

### Phase 0: Resolve open facts (by hand)

**Goal:** Decide D1 and the Part B go/no-go from measurements, not guesses.

- D1: search `src/onoats` for `InterimTranscriptionFrame` consumers (live terminal, panel telemetry, status). Record whether interim frames are used.
- D1: read pipecat's `DeepgramSegmentedSTTService` and record how it is constructed and what it needs (VAD, `LiveOptions`, language, vocabulary, endpointing) compared with today's `_create_stt_service` deepgram branch.
- Confirm the Whisper services' `run_stt` order matches VAD stop and that `segmented_stt_orders_spans` returns true for `WhisperSTTServiceMLX` and `WhisperSTTService` on pipecat 1.18.0.
- Word-timestamp matrix for the six local-stt-server backends (Requirement 8): read each backend's source and the protocol; record yes/no/unknown with `file:line`.
- Part B measurement: run the diarizer twice (two instances, two WAVs) with `tests/test_diarization_integration.py`-style harness; record peak RSS and per-window time against the worker budget.
- Write all results under `## Findings`. If D1 or the Part B measurement changes a requirement, edit the contract above the marker and re-run `/review-plan` before Phase 1.

### Phase 1: Extract segment-span stamping into a leaf module

**Impl files:** `src/onoats/stt/segment_spans.py, src/onoats/stt/websocket_stt_service.py`
**Test files:** `tests/test_segment_spans.py, tests/test_websocket_stt_stamping.py, tests/test_onoats_imports.py`
**Test command:** `uv run pytest tests/test_segment_spans.py tests/test_websocket_stt_stamping.py tests/test_onoats_imports.py tests/test_diarization_timeline.py -q`
**Goal:** Pure refactor. `WebSocketSTTService` behaves exactly as before and the span-queue rules have exactly one implementation.

- New leaf module (no `onoats` imports beyond what `stt/` leaves already use) holding the ordered span queue, the VAD-stop append, the head pop and the frame attribute names.
- `WebSocketSTTService` delegates to it. Existing stamping tests pass unchanged.
- Cover the early-exit cases (`not is_usable`, empty segment, pipecat 1.18's segment-count decrement) in the new module's own tests.

### Phase 2: Whisper stamping and a service-aware preflight

**Impl files:** `src/onoats/stt/whisper_stamped.py, src/onoats/runtime.py, src/onoats/dual.py`
**Test files:** `tests/test_whisper_stamping.py, tests/test_runtime_preflight.py, tests/test_dual_socket_source.py, tests/test_diarization_timeline.py`
**Test command:** `uv run pytest tests/test_whisper_stamping.py tests/test_runtime_preflight.py tests/test_dual_socket_source.py tests/test_diarization_timeline.py tests/test_onoats_imports.py -q`
**Goal:** Whisper users get labels, and preflight refuses only services it cannot prove ordered.

- Stamped subclasses (or a mixin) of the two Whisper classes, built lazily inside `_create_stt_service` so the module imports no Whisper package.
- `dual.py`: pass the stamping flag to the Whisper service the way it does for `websocket` today (`diarization_on` stays the single flag for stamping and labeler).
- `_preflight_diarization`: replace the `stt_service != "websocket"` check with a per-class check; update the refusal tests (`test_diarization_preflight_hooks_rejects_non_websocket` becomes a Whisper-accepts and an unsupported-refuses pair).
- Extend the probe tests so a Whisper class with a reordered queue fails closed.

### Phase 3: Deepgram per decision D1

**Impl files:** `src/onoats/stt/deepgram_stamped.py, src/onoats/runtime.py, src/onoats/dual.py`
**Test files:** `tests/test_deepgram_stamping.py, tests/test_runtime_preflight.py, tests/test_dual_socket_source.py`
**Test command:** `uv run pytest tests/test_deepgram_stamping.py tests/test_runtime_preflight.py tests/test_dual_socket_source.py tests/test_onoats_imports.py -q`
**Goal:** Deepgram users get labels with the same correctness bar as `websocket`; anything weaker is refused.

- Implement the Phase 0 outcome for D1. The text below is the proposal; replace it if Phase 0 says otherwise.
- Proposal: with diarization on, `_create_stt_service` builds a stamped `DeepgramSegmentedSTTService`, carrying over the model, language and vocabulary settings of today's branch. With diarization off the branch is unchanged.
- State the user-visible change (no interim text while a segment is open) in the code comment and in `CHANGELOG.md`.
- Preflight accepts Deepgram only when the class built is the stamped segmented one.

### Phase 4: Docs, drift watch and Part A close

**Impl files:** `AGENTS.md, CHANGELOG.md, .github/workflows/pipecat-drift.yml, docs/decisions/20261221-managed-runtime-base-plus-diarizer.md, docs/dev_plans/20261007-feature-them-channel-diarization.md`
**Test files:** `tests/test_release_meta.py, tests/test_diarization_timeline.py`
**Test command:** `uv run pytest tests/test_release_meta.py tests/test_diarization_timeline.py tests/test_runtime_preflight.py -q`
**Goal:** The invariants, changelog and decision record describe what the code now does.

- Rewrite the "Them-channel diarization invariants" bullets that say `websocket`-only (preflight, the stamping flag, the one-flag-two-consumers bullet) to the per-class rule.
- `CHANGELOG.md`: one user-first bullet (diarization now works with Whisper and Deepgram), maintainer detail in sub-bullets, no hard-wrap.
- Drift workflow: run the probe against each newly stamped class.
- Decision record: replace "until it lands the preflight keeps refusing" with the shipped state; link this plan; record the word-timestamp matrix result and whether a follow-up plan is warranted.
- Update the them-channel plan's note that pointed here.

### Phase 5: `me` channel diarization (Part B)

**Impl files:** `src/onoats/dual.py, src/onoats/runtime.py, src/onoats/config/__init__.py, src/onoats/jsonl.py, src/onoats/display_labels.py, src/onoats/render.py, src/onoats/categories.py, src/onoats/processors/live_terminal.py`
**Test files:** `tests/test_dual_socket_source.py, tests/test_speaker_labels.py, tests/test_diarization_labeler.py, tests/test_diarization_feeder.py, tests/test_categories.py, tests/test_tuning_config.py`
**Test command:** `uv run pytest tests/test_dual_socket_source.py tests/test_speaker_labels.py tests/test_diarization_labeler.py tests/test_diarization_feeder.py tests/test_categories.py tests/test_onoats_imports.py -q`
**Goal:** The mic channel can be labelled by its own diarizer, off by default, with no interaction with the `them` timeline.

- Config key and env switch (proposal: `[stt].diarization_me`, `ONOATS_DIARIZATION_ME`, default off), parsed like `diarization`.
- A second feeder, timeline and labeler on the mic arm, ahead of `mic_stt` and after `SourceTagger("me")` as on the `them` arm; stamping flag set on `mic_stt` only when the switch is on.
- Per-channel label numbering and re-mint clock; `me` labels never reuse `them` labels in a run.
- JSONL: `speakers`/`overlap` allowed on `me` utterances (additive, schema stays 2); render form `Me (S1)`; `session_meta` provenance records which channels were diarized.
- Preflight: the extra, weights and Part A service rule apply to the mic STT too.

### Phase 6: Part B docs and pins

**Impl files:** `AGENTS.md, CHANGELOG.md, docs/decisions/20261221-managed-runtime-base-plus-diarizer.md`
**Test files:** `tests/test_dual_socket_source.py, tests/test_release_meta.py`
**Test command:** `uv run pytest tests/test_dual_socket_source.py tests/test_release_meta.py -q`

- Rewrite "The `me` branch is structurally untouched" as: untouched unless the `me` switch is on, with the pinned matrix covering both switches.
- `CHANGELOG.md` entry and decision-record update.

## Technical Specifications

### Files to Modify

- `src/onoats/stt/websocket_stt_service.py` - delegate span stamping to the leaf module.
- `src/onoats/runtime.py` - `_create_stt_service` (whisper, deepgram branches), `_preflight_diarization`.
- `src/onoats/dual.py` - stamping flag for the system STT, mic arm wiring in Part B.
- `src/onoats/config/__init__.py` - `diarization_me` switch (Part B). Config is the package `config/`, not a `config.py`.
- `src/onoats/jsonl.py`, `src/onoats/display_labels.py`, `src/onoats/render.py`, `src/onoats/categories.py`, `src/onoats/processors/live_terminal.py` - `me` labels (Part B).
- `tests/` files listed per phase; `AGENTS.md`, `CHANGELOG.md`, `.github/workflows/pipecat-drift.yml`, decision record and them-channel plan.

### New Files to Create

- `src/onoats/stt/segment_spans.py` - the one span-queue implementation (leaf module).
- `src/onoats/stt/whisper_stamped.py` - lazily built stamped Whisper classes.
- `src/onoats/stt/deepgram_stamped.py` - stamped Deepgram segmented class (per D1).
- `tests/test_segment_spans.py`, `tests/test_whisper_stamping.py`, `tests/test_deepgram_stamping.py`.

### Architecture Decisions

- D1 (Deepgram): proposed `DeepgramSegmentedSTTService` under diarization, so one correlation mechanism (VAD-stop order) serves all three services. Alternatives: map Deepgram word times onto the sample clock (second mechanism, streaming kept); use Deepgram's own `.speaker` (does not give the diarizer's labels, and the owner wants one diarizer everywhere). To be confirmed in Phase 0. The segmented class does not inherit `RecorderDeepgramSTTService`'s connection reporting, so either add it or have `runtime._initial_stt_state` return `unknown` for that build; otherwise the panel's STT row stays at starting.
- One flag, many consumers stays: `dual` derives one `diarization_on` for stamping and the labeler. Part B adds a second flag for the mic arm, never reusing the first.
- Part A and Part B ship as separate branches and PRs so Part A can gate 1.9.0 alone.

### Dependencies

No new dependencies. Versions in use: `pipecat-ai` 1.19.0 (`>=1.3.0,<2.0.0`), `pipecat-local-stt-server` 0.7.2, `mlx-audio` 0.5.8, `mlx-whisper` 0.4.3, `faster-whisper` 1.2.1. pipecat 1.19 no longer uses `deepgram-sdk`.

### Integration Seams

| Seam | Writer (task) | Caller (task) | Contract |
|------|---------------|---------------|----------|
| Segment span on frame | `segment_spans` via each stamped STT (Phases 1-3) | `DiarizationLabeler._on_transcription` | Exactly one span per VAD stop, in stop order; a dropped segment drops its span; frame attrs `onoats_segment_start_sample` / `onoats_segment_end_sample` |
| Class-level order check | `segmented_stt_orders_spans` (existing, extended) | `_preflight_diarization` (Phase 2) | Fail closed on any shape the probe cannot read; checked per concrete class |
| Stamping flag | `dual` (`diarization_on`) | each stamped STT and the pipeline builder | One value feeds both, so stamping and labeler cannot disagree |
| `me` labels | mic-arm labeler (Part B) | `jsonl`, `display_labels`, `render` | Additive fields, no collision with `them` labels, schema version unchanged |

## Architecture & Call Flow

Component graph for a `them` utterance once Part A is done (the `me` arm is Part B):

```mermaid
graph LR
    CAP["Capturer socket (system audio)"] --> FEED[DiarizationFeeder]
    FEED --> STT["Stamped STT service: websocket, whisper or deepgram"]
    FEED -. "samples" .-> WORKER["diar-worker thread (Nemotron)"]
    WORKER -->|"coverage"| TL[DiarizationTimeline]
    STT --> TAG["SourceTagger them"]
    TAG --> LAB[DiarizationLabeler]
    TL -->|"label_for"| LAB
    LAB --> BUF[TranscriptBuffer]
    BUF --> JSONL["session JSONL"]
```

Trigger order for one segment:

```mermaid
sequenceDiagram
    participant V as VAD
    participant S as Stamped STT
    participant F as Feeder / worker
    participant L as Labeler
    V->>S: VAD stop (span appended to queue)
    F->>F: feed windows, record coverage
    S->>S: run_stt pops head span
    S->>L: TranscriptionFrame + span attrs
    L->>L: wait until coverage reaches span end (bounded)
    L-->>S: labelled frame pushed on (speakers, overlap)
```

Context lifecycle:

| Step | Trigger | Enters context | Cleared/persisted | Turn boundary |
|------|---------|----------------|-------------------|---------------|
| 1 | VAD stop | span (start, end samples) | queued in `_span_queue` | popped at `run_stt` |
| 2 | Feeder frame | PCM samples | worker reads; timeline keeps coverage ring | window evicted on ring bound |
| 3 | Transcript frame | text + span | held in labeler pending deque up to `HOLD_SEC` | pushed on label or fail-open |
| 4 | Utterance flush | labelled entry | persisted to JSONL | file rotation |

## Testing Notes

### Test Approach

- Unit: the leaf module's ordering rules; per-class probe results; per-service construction and stamping with fake STT classes (no real model).
- Preflight matrix: service x flag x extra present/absent x weights cached/absent.
- Pipeline shape pins in `tests/test_dual_socket_source.py` for each service with the flag on and off.
- Local-only, real model: `-m diarization_integration` with `ONOATS_DIARIZATION_FIXTURE` on a Whisper path; Deepgram needs a live key and stays manual.
- Part B: both-switch matrix, label collision, JSONL round trip, render.

### Test Results

- (fill during implementation)

### Edge Cases Tested

- Empty segment and not-usable segment drop their spans.
- Two segments closing back to back; a segment whose transcript arrives after the next VAD stop.
- Flag on with a service the preflight cannot prove ordered: refused with the service named.
- Diarizer failure mid-session: frames pass through unlabelled, one WARNING.
- Part B: both channels active and talking at once; `me` switch on with `them` switch off.

## Acceptance Criteria

- With diarization on, `them` utterances from `whisper` and `deepgram` carry `speakers` labels under the same rules as `websocket`, shown by pipeline-shape tests and the local real-model run for Whisper.
- With diarization off, the pipeline, the JSONL and `import onoats.cli` weight are unchanged (`tests/test_onoats_imports.py`, the flag-off matrix).
- `_preflight_diarization` refuses an unsupported service by name and accepts the three supported ones.
- No Whisper, `mlx` or `mlx_audio` import at module import.
- The word-timestamp matrix and the Part B measurement are recorded in `## Findings`.
- Part B: `me` labels appear only with the `me` switch on, never collide with `them` labels, and the JSONL and render round-trip.
- `AGENTS.md` invariants, `CHANGELOG.md` and the decision record match the code.
- Full local suite, `ruff format` and `ruff check` clean; code reviewed.

<!-- reviewed: YYYY-MM-DD @ <hash> -->
<!-- /review-plan writes the marker line above. Everything below is the workspace: edits here do NOT invalidate the marker. -->

## Progress

- [ ] Phase 0: Resolve open facts (by hand)
- [ ] Phase 1: Extract segment-span stamping into a leaf module
- [ ] Phase 2: Whisper stamping and a service-aware preflight
- [ ] Phase 3: Deepgram per decision D1
- [ ] Phase 4: Docs, drift watch and Part A close
- [ ] Phase 5: `me` channel diarization (Part B)
- [ ] Phase 6: Part B docs and pins

## Findings

- (append findings here as work proceeds)

## Promoted Decisions

Links to the `docs/decisions/` records `/update-docs` promoted from this plan, one line per approved record. This section sits below the marker, so adding a link does not invalidate the review.

## Issues & Solutions

### Issue 1: (none yet)

## Final Results

[Fill this section when the work is complete]
