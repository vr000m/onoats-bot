# Task: Diarization for every STT service (`them` channel)

**Status**: In Progress
**Component**: recorder, stt
**Plan format**: 2
**Assigned to**: Claude (separate worktree session)
**Priority**: Medium
**Branch**: `feature/diarization-all-stt`
**Created**: 2026-12-21
**Completed**: YYYY-MM-DD (fill when done)

## Objective

Make the Nemotron speaker diarizer label `them` speech for every STT service onoats can build (`websocket`, `whisper`, `deepgram`), not only `websocket`. The overlap contract stays as it is. The `me` channel is a separate plan, `docs/dev_plans/20261221-feature-diarization-me-channel.md` ("Part B"); this plan is "Part A".

## Context

The `them`-channel diarizer shipped in v1.4.0 (`docs/dev_plans/20261007-feature-them-channel-diarization.md`). Its startup preflight refuses any service but `websocket` (`runtime._preflight_diarization`), which the owner calls an oversight (`docs/decisions/20261221-managed-runtime-base-plus-diarizer.md`). The 1.9.0 managed runtime ships the diarizer in its default layer, so a Whisper first-run user gets an install they cannot yet use for labels. This plan must settle and merge before the 1.9.0 release PR (`docs/dev_plans/20261218-chore-release-upload-signed-app.md`). Part B does not gate 1.9.0.

How labelling works today, from the code:

- The labeler maps a transcript frame to a time span through two frame attributes, `onoats_segment_start_sample` and `onoats_segment_end_sample`.
- Only `WebSocketSTTService` sets them. It appends one span per VAD stop to an ordered `_span_queue` before delegating to pipecat, and pops the head at the top of `run_stt`. That only works because pipecat's `SegmentedSTTService` hands segments to `run_stt` in VAD-stop order; `segmented_stt_orders_spans` checks that shape at startup.
- `segmented_stt_orders_spans()` takes no argument and inspects only the base class. Its walker reads `vars(cls)`, so it returns False for any subclass, including today's `WebSocketSTTService`. It cannot be pointed at a concrete class as it stands.
- A frame with no span passes through unlabelled (`unstamped`).

What the other services are (pipecat 1.19.0 in `uv.lock`, `main` at `00ac764`):

- Whisper: on Apple Silicon onoats builds `RecorderWhisperSTTServiceMLX` (`src/onoats/stt/whisper_service.py`), a `WhisperSTTServiceMLX` subclass that loads its model at the start and reports each decode. It is a `SegmentedSTTService`, yields at most one `TranscriptionFrame` per segment and has no word timestamps. It decodes in the recorder process on another thread; `serialize_mlx_whisper` puts one process-wide lock around `mlx_whisper.transcribe`, because two decodes at once crash the process or corrupt the text. The CPU class `RecorderWhisperSTTService` is built only when MLX is unavailable, where the diarizer cannot run either.
- Deepgram: onoats builds `RecorderDeepgramSTTService` (`src/onoats/stt/deepgram_service.py`), a streaming `DeepgramSTTService` subclass that keeps reconnecting and reports its connection. It has no VAD-stop segments, and no onoats surface shows its interim text. pipecat 1.17.0 added `DeepgramSegmentedSTTService(SegmentedSTTService)`, which sends one pre-recorded request per segment, needs an `aiohttp.ClientSession` it does not close, takes a `settings` object and has none of the recorder class's reporting.
- Model, language and vocabulary for Deepgram come from one mapping, `runtime._deepgram_options`, which also masks the key in the logs. `runtime.check_stt_at_start` tests the key and model with the streaming request before capture starts.

Measured in Phase 0 (see `## Findings`): MLX Whisper and the MLX diarizer run side by side in one process without crashing when only Whisper is locked. Python fail-open code cannot catch a native Metal abort, so this rests on one 30-minute run and 8 short runs on one Mac.

## Requirements

1. **One stamping owner.** The span-queue logic leaves `WebSocketSTTService` and lives in one mixin in one leaf module that every stamped service uses. The mixin also writes the span onto the frames. No second copy.
2. **Whisper.** With diarization on, `RecorderWhisperSTTServiceMLX` stamps spans and the labeler labels its frames. Constructing it stays lazy: no `faster_whisper`, `mlx_whisper` or `mlx_audio` import at module import time. The CPU `RecorderWhisperSTTService` is refused by name when diarization is on. Whisper is accepted under the Phase 0 soak rule (p95 window time under 0.8x of audio time, no crash, no degrade, no queue drops) with the Whisper-only lock that is on `main`.
3. **Deepgram.** With diarization on, the `them` arm uses a stamped `DeepgramSegmentedSTTService`, so the same VAD-stop ordering applies. This is conditional on D1: the owner approves the Phase 0 latency, limit and price numbers. If D1 is rejected, Deepgram with diarization stays refused by name, Phase 3 is skipped, and this plan still merges. Mapping Deepgram word times onto the sample clock is out of scope and would need its own plan.
4. **Preflight.** One resolver returns the class for a service, and both `_preflight_diarization` and `_create_stt_service` use it. Preflight accepts a service only when the order check passes for that concrete class. Otherwise it refuses with a message naming the service. Refusal stays fatal (rc=1) before any capture side effect. With the flag on, preflight may import only the selected service's pipecat module; it never imports `mlx_audio`, loads a model or uses the network, and an `ImportError` becomes a named `DiarizationPreflightError` with an install hint. With the flag off it is not called.
5. **Fail open is unchanged.** A diarizer failure never loses a transcript. A frame the labeler cannot place is passed through unlabelled with a reason code.
6. **Off means absent, and `me` stays untouched.** The flag-off pipeline, the utterance JSONL and the `me` arm are byte-identical to today. The class choice depends on the per-arm `stamp_segment_samples` argument, never on the config flag, so the mic arm and `bot-single` keep today's classes when diarization is on.
7. **Overlap contract unchanged.** Labels stay per frame (`speakers`, `overlap`). This plan does not split a segment by speaker within a frame. Deepgram's own `diarize` setting stays off, so one segment yields at most one transcript frame.
8. **Word-timestamp matrix (record only).** Record, for each local-stt-server backend the toolbar exposes (`cohere`, `kyutai`, `mlx_whisper`, `moonshine`, `nemotron`, `parakeet`), whether the protocol or backend can return word timings. No implementation; the result decides whether a later plan is worth writing.
9. **Pipecat floor.** `pipecat-ai>=1.19.0,<2.0.0` for everyone. `DeepgramSegmentedSTTService` first appears in 1.17.0, and the recorder's Deepgram reporting and start check, and the managed runtime (`docs/decisions/20261223-deepgram-needs-no-runtime-add-on.md`), need 1.19.0. This branch makes the change in Phase 3, because it now lands before the 1.9.0 plan's Phase 2, and that plan never recorded it.
10. **No new dependencies.** The diarizer is already in the 1.9.0 default runtime layer, and Whisper is its only add-on. The three runtime dependency groups (`runtime-base`, `runtime-diarization`, `runtime-whisper`) are created later, by the 1.9.0 plan; this plan adds no package that they would need. That plan checks its groups when it creates them.
11. **Drift watch.** `.github/workflows/pipecat-drift.yml` and its probe cover each newly stamped class, and its `paths:` filter covers each new module.
12. **Docs move with the PR.** `AGENTS.md`, `CHANGELOG.md` (user-first, per the repo rule), `README.md`, `docs/configuration.md` and the decision record are updated in Phase 4, before the PR merges.

## Review Focus

- Mislabelling is worse than no label: every new stamping path must keep span-to-frame order exact, including pipecat's early-exit cases (`not is_usable`, empty segment) and a `run_stt` that yields nothing, yields an `ErrorFrame` or raises.
- MLX in one process: crash safety and the diarizer's real-time budget with two Whisper arms decoding.
- Import weight: `import onoats.cli` and the flag-off path must not pull in Whisper, `deepgram`, `mlx` or `mlx_audio`.
- The order check is fail-closed and must mean something for each concrete class, not only the base.
- Deepgram D1: latency, limits and price of one request per segment instead of streaming; the shutdown order of the HTTP session.

## Implementation Checklist

Order and gates:

| Phase | May start when |
|-------|----------------|
| 1 | now |
| 2 | this plan is reviewed again (the soak and order check are done, and the Whisper lock is on `main`) |
| 3 | the owner has approved D1 (Phase 0); the Deepgram fixes it needs are on `main` |
| 4 | Phases 2 and 3 are done or recorded as refused, and the word-timestamp matrix is recorded |

Phase 0 is hand-run research (not `/conduct`-driven). Each item blocks only the phase it names; tick Phase 0 in `## Progress` when all are recorded. Run `/conduct` from Phase 1. This plan merges before the 1.9.0 plan's Phase 2 starts, so the installer work builds on it.

### Phase 0: Resolve open facts (by hand)

**Goal:** Settle the MLX soak and D1 from measurements, not guesses.

- Done - order check (Whisper): no class between `RecorderWhisperSTTServiceMLX` and `SegmentedSTTService` overrides the queue methods named in the Integration Seams table. Checked on pipecat 1.18.0 and again on 1.19.0. Linux was simulated, not run.
- Done - MLX soak: `diar-worker` and two MLX Whisper services on real speech for 30 minutes on the reference Mac (the maintainer's M4 Max, 128 GB). Pass means no crash, no MLX stream or thread error, no diarizer degrade WARNING, no queue drops, and p95 window time under 0.8x of audio time. The worker shuts itself off after five windows in a row over 0.8x. With the Whisper-only lock the result was 0.697x with no crash, degrade or drop.
- The first rule was p95 under 0.6x, which both lock scopes missed. One lock around all MLX work was worse (0.971x), so it is not used.
- Blocks Phase 3 - D1: read how `DeepgramSegmentedSTTService` is constructed and which settings it takes (model, language, `keywords` or `keyterm` for the chosen model). With a live key, time the final text for short segments and for segments of several minutes. Read Deepgram's request limits and price against streaming. The owner approves or rejects the numbers.
- Due by Phase 4 - word-timestamp matrix for the six local-stt-server backends (Requirement 8): read each backend's source and the protocol; record yes/no/unknown with `file:line`.
- Write all results under `## Findings`. If a result changes a requirement, edit the contract above the marker and re-run `/review-plan` before the phase it blocks.

### Phase 1: Extract segment-span stamping into a leaf mixin

**Impl files:** `src/onoats/stt/segment_spans.py, src/onoats/stt/websocket_stt_service.py, src/onoats/processors/diarization_labeler.py`
**Test files:** `tests/test_segment_spans.py, tests/test_websocket_stt_stamping.py, tests/test_onoats_imports.py`
**Test command:** `uv run pytest tests/test_segment_spans.py tests/test_websocket_stt_stamping.py tests/test_onoats_imports.py tests/test_diarization_timeline.py tests/test_diarization_labeler.py -q`
**Goal:** Pure refactor. `WebSocketSTTService` behaves exactly as before and the span rules have exactly one implementation.

- New leaf module (no `onoats` imports beyond what `stt/` leaves already use) with one mixin, placed before the pipecat STT class. It counts samples, appends a span per VAD stop, undoes it when pipecat drops the segment, takes the head span when `run_stt` starts, delegates to `super().run_stt`, and stamps each `TranscriptionFrame` it yields. It owns the frame attribute names.
- The span is consumed when `run_stt` starts, whatever `run_stt` then yields or raises.
- `WebSocketSTTService` defines `run_stt` itself, so it calls the mixin's take-span and stamp helpers there. Keep the names `_span_queue`, `_sample_counter` and `_vad_start_sample`; existing stamping tests pass unchanged.
- `diarization_labeler.py` imports the attribute names instead of its own literals.
- Cover the early-exit cases (`not is_usable`, empty segment, pipecat 1.18's segment-count decrement) and the no-yield, `ErrorFrame` and raise cases in the new module's own tests.
- Import the new module in a clean subprocess and assert it loads no Whisper, `deepgram`, `mlx` or `mlx_audio` module.

### Phase 2: Whisper stamping and a service-aware preflight

**Impl files:** `src/onoats/stt/diarization_timeline.py, src/onoats/stt/whisper_service.py, src/onoats/runtime.py, src/onoats/dual.py`
**Test files:** `tests/test_whisper_stamping.py, tests/test_runtime_preflight.py, tests/test_stt_config_wiring.py, tests/test_dual_socket_source.py, tests/test_diarization_timeline.py, tests/test_onoats_imports.py, tests/test_diarization_integration.py`
**Test command:** `uv run pytest tests/test_whisper_stamping.py tests/test_runtime_preflight.py tests/test_stt_config_wiring.py tests/test_dual_socket_source.py tests/test_diarization_timeline.py tests/test_onoats_imports.py -q`
**Goal:** Whisper users get labels, and preflight refuses only services it cannot prove ordered.

- First step: give `segmented_stt_orders_spans` a class argument, with the meaning fixed in the Integration Seams table.
- Add the class resolver and use it in both `_create_stt_service` and `_preflight_diarization`. Run the per-class check on every call, before the extra-and-weights memo, so a memoized `websocket` success does not skip it.
- `RecorderWhisperSTTServiceMLX` gains `SegmentSpanMixin` as its first base, with stamping off by default, as `WebSocketSTTService` has it. The mixin wraps the outermost `run_stt`, so a decode is still reported exactly once. The model load at the start does not go through `run_stt` and must not consume a span. `whisper_service.py` is already imported only when Whisper is chosen.
- `dual.py`: pass `stamp_segment_samples` to the Whisper service the way it does for `websocket` today (`diarization_on` stays the single flag for stamping and labeler).
- Rewrite the refusal tests for the per-class rule: `test_diarization_preflight_hooks_rejects_non_websocket`, `test_diarization_preflight_memo_does_not_skip_backend_check`, and in `tests/test_stt_config_wiring.py` `test_diarization_with_non_websocket_backend_fails_loud` and `test_diarization_flag_with_non_websocket_backend_fails_loud`. Until Phase 3, Deepgram is the refused case.
- Tests: a missing Whisper package gives the named refusal; the preflight never loads `mlx_audio`; a Whisper class that overrides a queue method fails closed; the mic arm and `bot-single` get today's class and arguments with the flag on; a segment that yields nothing, yields an `ErrorFrame` or raises is followed by a segment that carries its own span and leaves the queue empty.
- Import tests: add `faster_whisper` to `_FORBIDDEN` and keep `onoats.stt.whisper_service` out of every flag-off and non-Whisper import.
- Add a local-only integration case (`-m diarization_integration`, `ONOATS_DIARIZATION_FIXTURE`) that runs Silero VAD, the feeder, the real stamped Whisper class and the labeler. It asserts that every transcript carries a span, that spans are in order and that at least two labels appear. Record the run in `### Test Results`.
- The order probe's older inline shape (pipecat below 1.9) is left alone, although the 1.19.0 floor makes it unreachable.

### Phase 3: Deepgram, if D1 is approved

**Impl files:** `src/onoats/stt/deepgram_stamped.py, src/onoats/stt/decode_reports.py, src/onoats/stt/whisper_service.py, src/onoats/runtime.py, src/onoats/dual.py, pyproject.toml, uv.lock`
**Test files:** `tests/test_deepgram_stamping.py, tests/test_runtime_preflight.py, tests/test_stt_config_wiring.py, tests/test_dual_socket_source.py, tests/test_onoats_imports.py`
**Test command:** `uv run pytest tests/test_deepgram_stamping.py tests/test_runtime_preflight.py tests/test_stt_config_wiring.py tests/test_dual_socket_source.py tests/test_onoats_imports.py -q`
**Goal:** Deepgram users get labels with the same correctness bar as `websocket`; anything weaker is refused.

- If D1 was rejected, skip this phase and keep the named refusal.
- When `stamp_segment_samples` is true, `_create_stt_service` builds a stamped `DeepgramSegmentedSTTService`. Otherwise it builds today's streaming class. With diarization on, `me` streams and `them` uses pre-recorded requests; that mix is accepted.
- Both classes get key, model, language and vocabulary from `runtime._deepgram_options`. Phase 0 checks that every model it accepts also works on the pre-recorded endpoint.
- Reporting: move `_ReportsDecodes` out of `whisper_service.py` into the leaf `decode_reports.py`, and use it on the stamped class, so a failed request shows in the panel and the `stt-system` warning. The class sends nothing until the first segment, so `_initial_stt_state` returns `unknown` for that arm; `starting` would promise an event that may never come.
- Raise the pipecat floor to 1.19.0 (range, `uv lock`, the `pyproject.toml` comment, one changelog bullet).
- The stamped class creates its `aiohttp.ClientSession` and closes it only after `super().stop()` has drained queued segments. `cancel()` and `cleanup()` close it too.
- Tests: a segment queued at stop is transcribed before the session closes; cancel closes the session; both arms get the right class with the flag on and off; construction with a model, language and vocabulary for both classes; the key stays masked in the log when a request fails; a failed request is reported and the next good one clears it; the no-yield, `ErrorFrame` and raise cases from Phase 2; `onoats.stt.deepgram_stamped` imports clean.
- Preflight accepts Deepgram only when the resolved class is the stamped segmented one.

### Phase 4: Docs, drift watch and close

**Impl files:** `AGENTS.md, CHANGELOG.md, README.md, docs/configuration.md, .github/workflows/pipecat-drift.yml, src/onoats/stt/diarization_timeline.py, docs/decisions/20261223-deepgram-needs-no-runtime-add-on.md, docs/dev_plans/20261007-feature-them-channel-diarization.md`
**Test files:** `tests/test_release_meta.py, tests/test_diarization_timeline.py`
**Test command:** `uv run pytest tests/test_release_meta.py tests/test_diarization_timeline.py tests/test_runtime_preflight.py -q`
**Goal:** The invariants, user docs, changelog and decision record describe what the code now does.

- `AGENTS.md`: rewrite the "Them-channel diarization invariants" bullets that say `websocket`-only (the stamping flag, the one-flag-two-consumers bullet) to the per-class rule. Narrow "Preflight is hoisted, import-free and non-downloading" to Requirement 4. Update the review-checklist entry about the pipecat floor. Add `segment_spans.py` to "Leaf modules".
- `docs/configuration.md` ("Diarization requires websocket STT") and `README.md` (the same statement): state the supported services, what is refused, and that Whisper with diarization was measured only on an M4 Max.
- `CHANGELOG.md`: one user-first bullet naming the services that shipped, and for Deepgram the change from streaming to one request per segment on the `them` channel. Maintainer detail in sub-bullets, no hard-wrap.
- Drift workflow: run the check against each real stamped class on Linux without loading a model, add the new modules and their tests to `paths:`, and add the same per-class loop as a normal test so CI runs it. Record one `workflow_dispatch` run.
- The coverage ring is sized from websocket limits. State at `RING_CAPACITY_SEC` that for other services a transcript later than the ring goes out unlabelled by design, compare it with the queue delay from the soak, and add one test of an evicted span.
- Decision record: replace "until it lands the startup preflight keeps refusing diarization for other services" with the shipped state, and correct its line that Deepgram needs word timings mapped onto the timeline (this plan uses segments instead); link this plan; record the word-timestamp matrix result and whether a follow-up plan is warranted.
- Them-channel plan: add this plan's path and the outcome to its "Follow-up: diarization for Whisper and Deepgram" note.
- Run the Whisper integration case once in a fresh venv with only the `macos` and `diarization` extras.

## Technical Specifications

### Files to Modify

- `src/onoats/stt/websocket_stt_service.py` - delegate span stamping to the mixin.
- `src/onoats/stt/diarization_timeline.py` - class argument for `segmented_stt_orders_spans`; ring comment.
- `src/onoats/stt/whisper_service.py` - span mixin on the MLX class; reporting mixin moves out.
- `pyproject.toml`, `uv.lock` - pipecat floor (Phase 3).
- `src/onoats/processors/diarization_labeler.py` - import the frame attribute names.
- `src/onoats/runtime.py` - class resolver, `_create_stt_service` (whisper, deepgram branches), `_preflight_diarization`.
- `src/onoats/dual.py` - stamping flag for the system STT.
- `tests/` files listed per phase; `AGENTS.md`, `CHANGELOG.md`, `README.md`, `docs/configuration.md`, `.github/workflows/pipecat-drift.yml`, decision record and them-channel plan.

### New Files to Create

- `src/onoats/stt/segment_spans.py` - the one stamping mixin (leaf module).
- `src/onoats/stt/decode_reports.py` - the decode-reporting mixin, moved from `whisper_service.py` (Phase 3).
- `src/onoats/stt/deepgram_stamped.py` - stamped Deepgram segmented class (if D1 is approved).
- `tests/test_segment_spans.py`, `tests/test_whisper_stamping.py`, `tests/test_deepgram_stamping.py`.

### Architecture Decisions

- Decision: only `mlx_whisper.transcribe` is locked, not all MLX work. The soak gated Phase 2 because fail-open code cannot catch a native abort; the wider lock slowed the diarizer more and prevented no extra crash.
- Decision (grilled): one mixin owns the span queue and stamps the frames. Whisper and Deepgram build their frames inside pipecat, so only a wrapper around `run_stt` can stamp them.
- Decision (grilled): one resolver picks the class for preflight and construction, and a flag-on preflight may import the selected service's module. The recorder runs in the same process and imports that module moments later; a check after that point would come after the capturer has started.
- Decision (grilled), D1 (Deepgram): segmented Deepgram on the `them` arm only, if the owner approves the Phase 0 numbers. One correlation mechanism (VAD-stop order) then serves all three services. No word-time fallback in this plan: the streaming class cannot pass the order check, and a second mechanism would need its own correctness check. Deepgram's own `.speaker` is rejected because the owner wants one diarizer everywhere.
- Decision (grilled): the stamped Deepgram class owns its HTTP session and closes it after the parent drain, matching the `WebSocketSTTService.stop()` rule. Closing earlier would drop the final transcripts.
- Decision: the pipecat floor rises to 1.19.0 for everyone, in Phase 3 of this plan, instead of a per-service refusal on older versions.
- Decision (grilled): Phase 0 items gate only the phase that needs them, so the Phase 1 refactor is not held up.
- Decision (grilled): docs change in Phase 4, before the PR merges. The branch ships as one PR, so `main` never carries stale docs.
- Decision: diarization lands before the 1.9.0 plan's Phase 2, not after it. Both edit the Whisper branch of `_create_stt_service`, so one has to go first.
- One flag, two consumers stays: `dual` derives one `diarization_on` for stamping and the labeler.
- Part B is its own plan file. `/conduct --autonomous` walks every unfinished phase of a plan, so one file would carry a run past Phase 4 onto the wrong branch.

### Dependencies

No new dependencies. Versions in use: `pipecat-ai` 1.19.0 (range becomes `>=1.19.0,<2.0.0`), `pipecat-local-stt-server` 0.7.2, `mlx` 0.31.2, `mlx-audio` 0.5.8, `mlx-whisper` 0.4.3, `faster-whisper` 1.2.1. pipecat 1.19 does not use `deepgram-sdk`.

Prerequisites already on `main`: PR #69 and PR #71 (Deepgram settings, reconnect and reporting), PR #70 (the MLX Whisper lock), PR #72 (the check at Start, the Whisper download and reporting).

### Integration Seams

| Seam | Writer (task) | Caller (task) | Contract |
|------|---------------|---------------|----------|
| Segment span on frame | `segment_spans` mixin via each stamped STT (Phases 1-3) | `DiarizationLabeler._on_transcription` | Exactly one span per VAD stop, in stop order; a dropped segment drops its span; the span is consumed when `run_stt` starts, whatever it yields; frame attrs `onoats_segment_start_sample` / `onoats_segment_end_sample` |
| Class-level order check | `segmented_stt_orders_spans(cls)` (Phase 2) | `_preflight_diarization` (Phase 2) | True only when the `SegmentedSTTService` shape passes today's probe and no class in the MRO between `cls` and `SegmentedSTTService` redefines `_handle_user_stopped_speaking`, `_segment_task_handler` or `_push_segment_frames`, or rebinds `_segment_queue`. Overrides of `run_stt`, `process_frame`, `start`, `stop`, `cancel` and `cleanup` are allowed. Unreadable source is False |
| Class choice | resolver in `runtime` (Phase 2) | `_preflight_diarization`, `_create_stt_service` | Same class for the same service, config and stamp flag; the stamp flag, not the config flag, selects a stamped class |
| Stamping flag | `dual` (`diarization_on`) | each stamped STT and the pipeline builder | One value feeds both, so stamping and labeler cannot disagree |

## Architecture & Call Flow

Component graph for a `them` utterance once this plan is done:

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

- Unit: the mixin's ordering rules; per-class order-check results on the real classes; per-service construction and stamping with fake decodes (no real model).
- Preflight matrix: service x flag x extra present/absent x weights cached/absent x service package present/absent, plus memo behaviour across two services.
- Pipeline shape and per-arm service class pins in `tests/test_dual_socket_source.py` for each service with the flag on and off.
- Local-only, real model: `-m diarization_integration` with `ONOATS_DIARIZATION_FIXTURE` on the Whisper path; Deepgram needs a live key and stays manual.

### Test Results

- (fill during implementation)

### Edge Cases to Test

- Empty segment and not-usable segment drop their spans.
- A segment whose `run_stt` yields nothing, yields an `ErrorFrame` or raises still consumes its span.
- Two segments closing back to back; a segment whose transcript arrives after the next VAD stop.
- A transcript that arrives after its span left the coverage ring goes out unlabelled.
- Flag on with a service the preflight cannot prove ordered: refused with the service named.
- Diarizer failure mid-session: frames pass through unlabelled, one WARNING.

## Acceptance Criteria

- With diarization on, `them` utterances from `whisper` and `deepgram` (if D1 was approved) carry `speakers` labels under the same rules as `websocket`, shown by pipeline-shape tests and the local real-model run for Whisper. A service whose gate failed is refused by name instead, and the docs say so.
- With diarization off, the pipeline, the JSONL and `import onoats.cli` weight are unchanged (`tests/test_onoats_imports.py`, the flag-off matrix). With it on, the `me` arm and `bot-single` are unchanged.
- `_preflight_diarization` accepts `websocket` and each service that passed its gate, and refuses every other one by name, including the CPU Whisper class.
- No Whisper, `deepgram`, `mlx` or `mlx_audio` import at import of `onoats.cli` or `segment_spans`.
- The MLX soak numbers, the D1 numbers with the owner's answer, and the word-timestamp matrix are recorded in `## Findings`.
- `AGENTS.md`, `CHANGELOG.md`, `README.md`, `docs/configuration.md` and the decision record match the code.
- Full local suite, `ruff format` and `ruff check` clean; code reviewed.

<!-- reviewed: YYYY-MM-DD @ <hash> -->

<!-- /review-plan writes the marker line above. Everything below is the workspace: edits here do NOT invalidate the marker. -->

## Progress

- [ ] Phase 0: Resolve open facts (by hand)
- [x] Phase 1: Extract segment-span stamping into a leaf mixin
- [ ] Phase 2: Whisper stamping and a service-aware preflight
- [ ] Phase 3: Deepgram, if D1 is approved
- [ ] Phase 4: Docs, drift watch and close

## Findings

- 2026-12-21 `/review-plan` (run 20261221T150335, five lenses plus the Contradiction Pass): 42 findings, 2 Critical, 30 Important, 10 Minor, all accepted and folded into the contract; none waived. The reconciler also merged two sequencing findings on one line and kept only the first; the second (`/conduct` would walk from Part A into Part B) led to the split into `docs/dev_plans/20261221-feature-diarization-me-channel.md`. The finding that the them-channel plan has no follow-up note was wrong (the note exists without this plan's path); Phase 4 adds the path.
- 2026-12-21 checked by hand: `from deepgram import LiveOptions` raises `ImportError` on the locked `deepgram-sdk` 7.3.1, so today's Deepgram branch cannot start with a model or vocabulary set.
- 2026-12-21 Decision (owner): the pipecat floor change moves to the 1.9.0 plan's Phase 2, so this branch does not touch `pyproject.toml` or `uv.lock`. Contract edited and re-signed with the owner's approval, without a new review.
- 2026-12-21 Phase 1 done: `SegmentSpanMixin` in `src/onoats/stt/segment_spans.py` owns the span rules; the review found no behaviour change in `WebSocketSTTService`. For Phase 2: the `_is_empty_segment_guard` docstring in `diarization_timeline.py` still names `WebSocketSTTService._drop_span_of_empty_segment`; point it at `SegmentSpanMixin`.
- 2026-12-21 Phase 0 order check (Whisper): passes on pipecat 1.18.0. The classes between `WhisperSTTServiceMLX` and `SegmentedSTTService` (`WhisperSTTServiceMLX`, `WhisperSTTService`) define only `__init__` and `run_stt` of the methods checked, and neither mentions `_segment_queue`. Linux: with the platform reported as Linux and the MLX packages blocked, the module imports and the class source is readable (simulated on macOS, not run on Linux). For Phase 2: on Apple Silicon, importing `pipecat.services.whisper.stt` loads `mlx`, `mlx_whisper` and `faster_whisper`, and raises `ImportError` when `mlx_whisper` is missing, so `whisper_stamped.py` must import it lazily and preflight must turn that error into the named one.
- 2026-12-21 Phase 0 MLX soak, no lock: **failed by crashing** (SIGSEGV) seconds after the start, on six real call recordings played back to back (about 40 minutes). Both Whisper threads were inside `mlx_whisper` `detect_language`; the diarizer thread was idle.
  - The crash does not need the diarizer. 0.4-minute repeats from the same start, up to seven processes at once: two `WhisperSTTServiceMLX` alone crashed in 5 of 6 runs, with the diarizer in 3 of 6, and with `language="en"` in 2 of 2 (one was a Metal command buffer error). So a recorder with `[stt].service = "whisper"` on Apple Silicon, which builds two of these services, is exposed today; this was shown with the pipecat services in a test script, not with the recorder itself.
  - A process-wide lock around `mlx_whisper.transcribe` gave 8 clean runs of 8 (4 with the diarizer), and one lock around all MLX work gave 4 of 4. These show no crash in short runs only; the 30-minute locked soak is separate.
  - Versions: mlx 0.31.2, mlx-whisper 0.4.3, mlx-audio 0.5.8, pipecat 1.18.0.
- 2026-12-21 Phase 0 MLX soak, locked, 30 minutes each on the same recordings (mic arm = the same audio rotated by half): **both fail the p95 < 0.6x rule**, neither crashed. The Mac was in normal use (load average about 5-10), not idle. Decode time includes waiting for the lock.

  | | lock on all MLX work (the plan's fallback) | lock on Whisper only |
  |---|---|---|
  | p95 window | 0.971x | 0.697x |
  | p95 while Whisper decoded / idle | 1.122x / 0.247x | 0.740x / 0.256x |
  | slowest window | 8.545x (cause unknown) | 1.387x |
  | diarizer degraded / queue drops | no / 0 | no / 0 |
  | transcripts / segments | 1057 / 1057 | 1057 / 1057 |
  | decode p95, mic / system | 0.880 s / 1.077 s | 0.710 s / 0.700 s |
  | longest queue delay | 2.097 s | 0.240 s |
  | peak RSS | 2.63 GB | 2.79 GB |

  By the contract, Whisper with diarization stays refused and Phase 2 keeps only the resolver, order check and refusal, unless the owner changes the lock scope and the pass rule and re-reviews the plan.
- 2026-12-21 The Whisper crash is confirmed in the real recorder on `main` at `9d0ab09` (stand-in capturer, different synthetic speech on each side, starting together): 1 of 3 runs crashed and the other 2 wrote "you" for every line. Mic only was correct. The trigger is both sides making the first MLX Whisper call together; after a warm-up call, concurrent decodes were correct in the short runs tried. Fixed on `bug/whisper-mlx-concurrency` with a process-wide lock around `mlx_whisper.transcribe` (4 of 4 runs correct). Phase 2 should build on that lock.
- 2026-12-23 Rebased onto `main` at `00ac764` (PRs #69-#72, pipecat 1.19.0). Full suite green, and the order probe accepts 1.19.0. Real recorder with a stand-in capturer and synthetic speech starting together on both sides: Whisper 12 of 12 lines correct per side in 3 of 3 runs; `websocket` with diarization 12 of 12 per side, every `them` line labelled.
- 2026-12-23 Contract brought in line with those PRs, so the review marker is removed until `/review-plan` runs again. Three points change earlier owner decisions, and the owner approved them on 2026-12-23: the soak rule (0.6x to 0.8x), the pipecat floor (1.17.0 in the 1.9.0 plan to 1.19.0 here) and the order (this plan now lands before the 1.9.0 plan's Phase 2).

## Promoted Decisions

Links to the `docs/decisions/` records `/update-docs` promoted from this plan, one line per approved record. This section sits below the marker, so adding a link does not invalidate the review.

## Issues & Solutions

### Issue 1: (none yet)

## Final Results

[Fill this section when the work is complete]
