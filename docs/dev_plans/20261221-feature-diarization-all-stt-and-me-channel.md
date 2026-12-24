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

Measured in the research step (see `## Findings`): MLX Whisper and the MLX diarizer run side by side in one process without crashing when only Whisper is locked. Python fail-open code cannot catch a native Metal abort, so this matters. The evidence is one 30-minute run and 4 short runs with the diarizer (4 more ran without it), all with a test script, pipecat 1.18.0, pipecat's own Whisper class and the `large-v3-turbo` model on one Mac. Assumption, checked by the Phase 2 recorder gate: this carries over to pipecat 1.19.0 and `RecorderWhisperSTTServiceMLX`, which also decodes silence while the diarizer loads.

## Requirements

1. **One stamping owner.** The span-queue logic leaves `WebSocketSTTService` and lives in one mixin in one leaf module that every stamped service uses. The mixin also writes the span onto the frames. No second copy.
2. **Whisper.** With diarization on, `RecorderWhisperSTTServiceMLX` stamps spans and the labeler labels its frames. Importing `onoats.stt.whisper_service` may load the Whisper packages; importing `onoats.cli`, `onoats.runtime` or `onoats.dual` may not, and `mlx_audio` is never loaded outside the worker. The CPU `RecorderWhisperSTTService` is refused by name when diarization is on, because it does not stamp spans. Whisper is accepted under the soak rule (p95 window time under 0.8x of audio time, no crash, no degrade, no queue drops) with the Whisper-only lock that is on `main`, plus the Phase 2 recorder gate. The soak covers one Mac and one model. Every MLX model is accepted all the same: on a slower Mac or with a larger model the worker may shut itself off, and then labels stop while transcription goes on. The docs say so.
3. **Deepgram.** With diarization on, the `them` arm uses a stamped `DeepgramSegmentedSTTService`, one pre-recorded request per segment, so the same VAD-stop ordering applies; `me` keeps streaming. The owner approved this (D1) on 2026-12-23 from the measured numbers in `## Findings`. Mapping Deepgram word times onto the sample clock is out of scope and would need its own plan.
4. **Preflight.** One resolver returns the class for a service, and both `_preflight_diarization` and `_create_stt_service` use it. Preflight accepts a service only when the concrete class has `SegmentSpanMixin` before `SegmentedSTTService` in its bases and the order check passes for it. Otherwise it refuses with a message naming the service. Refusal stays fatal (rc=1) before any capture side effect. With the flag on, preflight may import only the selected service's pipecat module; it never imports `mlx_audio`, loads a model or uses the network. The Whisper import goes through `run_in_own_thread`, so a Stop can abandon it. Any failure of that import, not only an `ImportError`, becomes a named `DiarizationPreflightError` with the text of `_whisper_packages_missing`. With the flag off it is not called.
5. **Fail open is unchanged.** A diarizer failure never loses a transcript. A frame the labeler cannot place is passed through unlabelled with a reason code.
6. **Off means absent, and `me` stays untouched.** The flag-off pipeline, the utterance JSONL and the `me` arm are byte-identical to today, with one allowed change: speech that is still going on at Stop is transcribed, for every service, on both arms and in `bot-single`. The class choice depends on the per-arm `stamp_segment_samples` argument, never on the config flag, so the mic arm and `bot-single` keep today's classes when diarization is on.
7. **Overlap contract unchanged.** Labels stay per frame (`speakers`, `overlap`). This plan does not split a segment by speaker within a frame. Deepgram's own `diarize` setting stays off, so one segment yields at most one transcript frame.
8. **Word-timestamp matrix (record only).** Record, for each local-stt-server backend the toolbar exposes (`cohere`, `kyutai`, `mlx_whisper`, `moonshine`, `nemotron`, `parakeet`), whether the protocol or backend can return word timings. No implementation; the result decides whether a later plan is worth writing.
9. **Pipecat floor.** `pipecat-ai>=1.19.0,<2.0.0` for everyone. `DeepgramSegmentedSTTService` first appears in 1.17.0, and the recorder's Deepgram reporting and start check, and the managed runtime (`docs/decisions/20261223-deepgram-needs-no-runtime-add-on.md`), need 1.19.0. This branch makes the change in Phase 2, whatever happens to Deepgram, because it now lands before the 1.9.0 plan's Phase 2, and that plan never recorded it.
10. **No new dependencies.** The diarizer is already in the 1.9.0 default runtime layer, and Whisper is its only add-on. The three runtime dependency groups (`runtime-base`, `runtime-diarization`, `runtime-whisper`) are created later, by the 1.9.0 plan; this plan adds no package that they would need. That plan checks its groups when it creates them.
11. **Drift watch.** `.github/workflows/pipecat-drift.yml` and its probe cover each newly stamped class, and its `paths:` filter covers each new module.
12. **Docs move with the PR.** `AGENTS.md`, `CHANGELOG.md` (user-first, per the repo rule), `README.md`, `docs/configuration.md` and the decision record are updated in Phase 4, before the PR merges.

## Review Focus

- Mislabelling is worse than no label: every new stamping path must keep span-to-frame order exact, including pipecat's early-exit cases (`not is_usable`, empty segment) and a `run_stt` that yields nothing, yields an `ErrorFrame` or raises.
- MLX in one process: crash safety and the diarizer's real-time budget with two Whisper arms decoding.
- Import weight: importing `onoats.cli`, `onoats.runtime` or `onoats.dual`, and a flag-off recorder on another service, must not pull in Whisper, `deepgram` or `mlx`. No flag-off run loads `mlx_audio`.
- The order check is fail-closed and must mean something for each concrete class, not only the base.
- Deepgram: a stuck or refused request, what the user is told, and the shutdown order of the HTTP session.

## Implementation Checklist

Order and gates:

| Phase | May start when |
|-------|----------------|
| 1 | now |
| 2 | this plan is reviewed again (the soak and order check are done, and the Whisper lock is on `main`) |
| 3 | Phase 2 is done (D1 is approved, and the Deepgram fixes it needs are on `main`) |
| 4 | Phases 2 and 3 are done, and the word-timestamp matrix is recorded |

The research step below is by hand and is not a `/conduct` phase, so its heading and its Progress entry do not use the word "Phase". Older text and `## Findings` call it Phase 0. Run `/conduct` one phase at a time, without `--autonomous`: Phases 2 and 3 end with a hand-run gate, and a phase is ticked only when its gate is recorded.

This plan merges before the 1.9.0 plan's Phase 2 starts, so the installer work builds on it. The 1.9.0 plan still says the opposite (its "Order" paragraph) and does not name the pipecat floor. Gate for merging this plan: that text is corrected, in the 1.9.0 plan's own branch, after its owner is told.

### Research (by hand)

**Goal:** Settle the MLX soak and D1 from measurements, not guesses.

- Done - order check (Whisper): no class between `RecorderWhisperSTTServiceMLX` and `SegmentedSTTService` overrides the queue methods named in the Integration Seams table. Checked on pipecat 1.18.0 and again on 1.19.0. Linux was simulated, not run.
- Done - MLX soak: `diar-worker` and two MLX Whisper services on real speech for 30 minutes on the reference Mac (the maintainer's M4 Max, 128 GB). Pass means no crash, no MLX stream or thread error, no diarizer degrade WARNING, no queue drops, and p95 window time under 0.8x of audio time. The worker shuts itself off after five windows in a row over 0.8x. With the Whisper-only lock the result was 0.697x with no crash, degrade or drop.
- The first rule was p95 under 0.6x, which both lock scopes missed. One lock around all MLX work was worse (0.971x), so it is not used.
- Done - D1, approved: `DeepgramSegmentedSTTService` takes the same settings as the streaming class. Time from a sent segment to its text for 2, 5, 10, 60, 180 and 360 s of speech, the same for streaming at 5 s, price and limits, all 28 models in `DEEPGRAM_LANGUAGES` with and without a vocabulary, `multi` on the three models that offer it, and silent, tiny, noisy and 20-minute segments. A custom model name cannot be checked ahead of time: Start tests it with the streaming request only, and a refusal on the pre-recorded endpoint shows as the "stopped" warning. That gap is accepted.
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

**Impl files:** `src/onoats/stt/diarization_timeline.py, src/onoats/stt/whisper_service.py, src/onoats/runtime.py, src/onoats/dual.py, src/onoats/cli.py, pyproject.toml, uv.lock, CHANGELOG.md`
**Test files:** `tests/test_whisper_stamping.py, tests/test_runtime_preflight.py, tests/test_stt_config_wiring.py, tests/test_dual_socket_source.py, tests/test_diarization_timeline.py, tests/test_onoats_imports.py, tests/test_start_record.py, tests/test_socket_supervisor.py, tests/test_release_meta.py, tests/test_diarization_integration.py`
**Test command:** `uv run pytest tests/test_whisper_stamping.py tests/test_runtime_preflight.py tests/test_stt_config_wiring.py tests/test_dual_socket_source.py tests/test_diarization_timeline.py tests/test_onoats_imports.py tests/test_start_record.py tests/test_socket_supervisor.py tests/test_release_meta.py tests/test_websocket_stt_stamping.py -q`
**Goal:** Whisper users get labels, and preflight refuses only services it cannot prove ordered.

- First step: give `segmented_stt_orders_spans` an optional class argument, with the meaning fixed in the Integration Seams table. Without it the function checks the base class as today, so the drift workflow and the existing tests keep working.
- Add the class resolver and use it in both `_create_stt_service` and `_preflight_diarization`. The class check runs before the checks for the extra and the weights, and for the service of that call.
- `_preflight_diarization` becomes async and both callers (`cli.py`, `dual.py`) await it, because the Whisper import runs through `run_in_own_thread`. Reuse `_whisper_packages_missing`; add no second install hint.
- Raise the pipecat floor to 1.19.0: the range, `uv lock`, the `pyproject.toml` comment and one changelog bullet. Pin the range in `tests/test_release_meta.py`.
- Point the `_is_empty_segment_guard` docstring in `diarization_timeline.py` at `SegmentSpanMixin`.
- `RecorderWhisperSTTServiceMLX` gains `SegmentSpanMixin` as its first base, with stamping off by default, as `WebSocketSTTService` has it. The mixin wraps the outermost `run_stt`, so a decode is still reported exactly once. The model load at the start does not go through `run_stt` and must not consume a span. `whisper_service.py` is already imported only when Whisper is chosen.
- `dual.py`: pass `stamp_segment_samples` to the Whisper service the way it does for `websocket` today (`diarization_on` stays the single flag for stamping and labeler).
- Rewrite the refusal tests for the per-class rule: `test_diarization_preflight_hooks_rejects_non_websocket`, and in `tests/test_stt_config_wiring.py` `test_diarization_with_non_websocket_backend_fails_loud` and `test_diarization_flag_with_non_websocket_backend_fails_loud`. Until Phase 3, Deepgram is the refused case.
- Preflight tests: a missing Whisper package, and one that is installed but fails to import, each give the named refusal; a Stop during the Whisper import ends the Start promptly; the preflight never loads `mlx_audio`; the CPU Whisper class is refused by name; two calls for two services each check their own class.
- Order-check tests on small subclasses: refused for each shape the seam table forbids, for a class without the mixin, for the mixin after `SegmentedSTTService`, for a class that is not a `SegmentedSTTService`, and for unreadable source; accepted for each allowed override and for the real `WebSocketSTTService` and `RecorderWhisperSTTServiceMLX`.
- Stamping tests: the mic arm and `bot-single` get today's class and arguments with the flag on; each decode is reported once; the model load consumes no span; a segment that yields nothing, yields an `ErrorFrame` or raises is followed by a segment that carries its own span and leaves the queue empty.
- Import tests: add `faster_whisper`, `mlx`, `deepgram`, `pipecat.services.whisper` and `pipecat.services.deepgram` to the guard for `onoats.cli`, `onoats.runtime`, `onoats.dual` and `onoats.__main__`, and to the flag-off build of `onoats.dual` with a service that is not Whisper or Deepgram.
- Add a local-only integration case (`-m diarization_integration`, `ONOATS_DIARIZATION_FIXTURE`) that runs Silero VAD, the feeder, the real stamped Whisper class and the labeler. It asserts that every transcript carries a span, that spans are in order and that at least two labels appear. It also compares the length of the audio each `run_stt` call received with the length of its span (allowing for pipecat's pre-roll and the VAD's trailing silence), and asserts one span per call and an empty queue at the end, because a shift by one segment passes the first three checks. Record the run in `### Test Results`.
- Recorder gate (by hand, before this phase is ticked): the real recorder with Whisper on both arms, diarization on and speech on both sides. At least 8 starts with speech from the first second, and one session of 30 minutes. Pass is the soak rule of Requirement 2. Record it in `### Test Results`.
- The order probe's older inline shape (pipecat below 1.9) is left alone, although the 1.19.0 floor makes it unreachable.

### Phase 3: Deepgram stamping

**Impl files:** `src/onoats/stt/deepgram_stamped.py, src/onoats/stt/decode_reports.py, src/onoats/stt/whisper_service.py, src/onoats/runtime.py, src/onoats/dual.py`
**Test files:** `tests/test_deepgram_stamping.py, tests/test_bot_single_warnings.py, tests/test_runtime_preflight.py, tests/test_stt_config_wiring.py, tests/test_dual_socket_source.py, tests/test_onoats_imports.py`
**Test command:** `uv run pytest tests/test_deepgram_stamping.py tests/test_bot_single_warnings.py tests/test_runtime_preflight.py tests/test_stt_config_wiring.py tests/test_dual_socket_source.py tests/test_onoats_imports.py -q`
**Goal:** Deepgram users get labels with the same correctness bar as `websocket`; anything weaker is refused.

- When `stamp_segment_samples` is true, `_create_stt_service` builds a stamped `DeepgramSegmentedSTTService`. Otherwise it builds today's streaming class. With diarization on, `me` streams and `them` uses pre-recorded requests; that mix is accepted.
- Both classes get key, model, language and vocabulary from `runtime._deepgram_options`. Deepgram's own `diarize` stays off.
- Reporting: move `_ReportsDecodes` out of `whisper_service.py` into the leaf `decode_reports.py`, and let a service turn an `ErrorFrame` into its own event. Whisper keeps its bare failed event. The stamped Deepgram class reports one of three cases, each with its own fixed text in `runtime`:
  - a failure that the next line can recover from (timeout, network, HTTP 429 or 5xx): recovering; this line is lost and the next one is tried.
  - no credit (HTTP 402): recovering with the no-credit reason, as the streaming class has it.
  - a refusal that makes the service unusable (HTTP 400, 401, 403, 404, 422; pipecat then drops every later segment): failed; check the key and model, then stop and start recording.
- The adapter in `runtime` writes the status file only when the case changes. A transcribed line, or a segment with no speech in it, clears the warning.
- `dual` derives `diarization_on` before it sets the panel's first STT state, and asks `_initial_stt_state` once per arm. The stamped Deepgram arm sends nothing until the first segment, so it gets `unknown`; `starting` would promise an event that may never come.
- The stamped class owns its `aiohttp.ClientSession` and gives each request its proxy itself, from `wss_proxy`, `https_proxy` or `all_proxy`, or from the macOS settings if no proxy variable is set. It never passes by a proxy that is set, unless `no_proxy` or a macOS exception covers the address. It does not use `trust_env`, which also reads `~/.netrc`. It cannot use a SOCKS proxy: if that is the only kind set, Start is refused, and if the network changes to one during a recording, those lines are lost with a warning. It closes the session only after `super().stop()` has drained queued segments, in a `finally`; `cancel()` and `cleanup()` close it too, and closing twice is harmless.
- One time limit covers a segment's whole request, pipecat's one re-send included: 10 s plus a quarter of the segment's length. That allows a 6-minute segment (11.5 MB) on an uplink of about 1 Mbit/s. A request over the limit is the first case above, and the next segment goes on. At Stop the class gives all unanswered requests together one limit, `SHUTDOWN_DRAIN_TIMEOUT_SEC` (8 s): when it ends, nothing more is sent, the session closes, and the class logs how many segments were not transcribed. The recorder's own cancel cannot do this, because it waits behind the unfinished stop. Each request opens its own connection, because Deepgram closes an idle one after 5 s.
- Shutdown tests: a segment queued at stop is transcribed before the session closes; the session also closes when the parent stop raises, when the drain is cancelled, on `cancel()`, and through `cleanup()` alone; a second close does nothing; a stuck request times out and the next segment is transcribed with its own span.
- Other tests: both arms get the right class with the flag on and off; construction with a model, language and vocabulary for both classes; `diarize` is off; the key, and a proxy password, stay masked in the log when a request fails; a request goes through a configured proxy; each of the three cases gives its text, and only the first two clear by themselves; `_initial_stt_state` differs per arm; the no-yield, `ErrorFrame` and raise cases from Phase 2; `onoats.stt.deepgram_stamped` imports clean.
- Preflight accepts Deepgram only when the resolved class is the stamped segmented one.
- Live gate (by hand, before this phase is ticked): the real recorder with Deepgram, diarization on and synthetic speech from two voices. Check that every `them` line has a span, at least two labels appear, audio length and span length agree per request, and a segment still queued at Stop is transcribed. Record it in `### Test Results`.

### Phase 4: Docs, drift watch and close

**Impl files:** `AGENTS.md, CHANGELOG.md, README.md, docs/configuration.md, .github/workflows/pipecat-drift.yml, src/onoats/stt/diarization_timeline.py, docs/decisions/20261223-deepgram-needs-no-runtime-add-on.md, docs/dev_plans/20261007-feature-them-channel-diarization.md`
**Test files:** `tests/test_release_meta.py, tests/test_diarization_timeline.py`
**Test command:** `uv run pytest tests/test_release_meta.py tests/test_diarization_timeline.py tests/test_runtime_preflight.py -q`
**Goal:** The invariants, user docs, changelog and decision record describe what the code now does.

- `AGENTS.md`: rewrite the "Them-channel diarization invariants" bullets that say `websocket`-only (the stamping flag, the one-flag-two-consumers bullet) to the per-class rule. Narrow "Preflight is hoisted, import-free and non-downloading" to Requirement 4. Update the review-checklist entry about the pipecat floor. Add `segment_spans.py` and `decode_reports.py` to "Leaf modules". Say in "Deepgram reconnects for as long as the recording runs" and in the bullet about the "starting" row that the stamped `them` arm works per request instead.
- `docs/configuration.md` ("Diarization requires websocket STT") and `README.md` (the same statement): state the supported services, what is refused, and that Whisper with diarization was measured only on an M4 Max with `large-v3-turbo`: on a slower Mac or with a larger model, labels may stop while transcription goes on.
- `CHANGELOG.md`: beside the floor bullet from Phase 2, one user-first bullet naming the services that shipped, and for Deepgram the change from streaming to one request per segment on the `them` channel. Maintainer detail in sub-bullets, no hard-wrap.
- Drift workflow: run the check against each real stamped class on Linux without loading a model, add the new modules and their tests to `paths:`, and add the same per-class loop as a normal test so CI runs it. Record one `workflow_dispatch` run.
- The coverage ring is sized from websocket limits. State at `RING_CAPACITY_SEC` that for other services a transcript later than the ring goes out unlabelled by design, compare it with the queue delay from the soak, and add one test of an evicted span.
- Decision record: replace "until it lands the startup preflight keeps refusing diarization for other services" with the shipped state, and correct its line that Deepgram needs word timings mapped onto the timeline (D1 was approved, so this plan uses segments instead); link this plan; record the word-timestamp matrix result and whether a follow-up plan is warranted.
- Them-channel plan: add this plan's path and the outcome to its "Follow-up: diarization for Whisper and Deepgram" note.
- Run the Whisper integration case once in a fresh venv with only the `macos` and `diarization` extras.

## Technical Specifications

### Files to Modify

- `src/onoats/stt/websocket_stt_service.py` - delegate span stamping to the mixin.
- `src/onoats/stt/diarization_timeline.py` - class argument for `segmented_stt_orders_spans`; ring comment.
- `src/onoats/stt/whisper_service.py` - span mixin on the MLX class; reporting mixin moves out (Phase 3).
- `pyproject.toml`, `uv.lock` - pipecat floor (Phase 2).
- `src/onoats/cli.py` - await the diarization preflight.
- `src/onoats/processors/diarization_labeler.py` - import the frame attribute names.
- `src/onoats/runtime.py` - class resolver, `_create_stt_service` (whisper, deepgram branches), `_preflight_diarization`.
- `src/onoats/dual.py` - stamping flag for the system STT; await the preflight; first STT state per arm.
- `tests/` files listed per phase; `AGENTS.md`, `CHANGELOG.md`, `README.md`, `docs/configuration.md`, `.github/workflows/pipecat-drift.yml`, decision record and them-channel plan.

### New Files to Create

- `src/onoats/stt/segment_spans.py` - the one stamping mixin (leaf module).
- `src/onoats/stt/decode_reports.py` - the decode-reporting mixin, moved from `whisper_service.py` (Phase 3).
- `src/onoats/stt/deepgram_stamped.py` - stamped Deepgram segmented class.
- `tests/test_segment_spans.py`, `tests/test_whisper_stamping.py`, `tests/test_deepgram_stamping.py`.

### Architecture Decisions

- Decision: only `mlx_whisper.transcribe` is locked, not all MLX work. The soak gated Phase 2 because fail-open code cannot catch a native abort; the wider lock slowed the diarizer more and prevented no extra crash.
- Decision (grilled): one mixin owns the span queue and stamps the frames. Whisper and Deepgram build their frames inside pipecat, so only a wrapper around `run_stt` can stamp them.
- Decision (grilled): one resolver picks the class for preflight and construction, and a flag-on preflight may import the selected service's module. The recorder runs in the same process and imports that module moments later; a check after that point would come after the capturer has started.
- Decision (grilled), D1 (Deepgram): segmented Deepgram on the `them` arm only; the owner approved the measured numbers. One correlation mechanism (VAD-stop order) then serves all three services. No word-time fallback in this plan: the streaming class cannot pass the order check, and a second mechanism would need its own correctness check. Deepgram's own `.speaker` is rejected because the owner wants one diarizer everywhere.
- Decision (grilled): the stamped Deepgram class owns its HTTP session and closes it after the parent drain, matching the `WebSocketSTTService.stop()` rule. Closing earlier would drop the final transcripts.
- Decision: the pipecat floor rises to 1.19.0 for everyone, in Phase 2 of this plan, instead of a per-service refusal on older versions.
- Decision (grilled): research items gate only the phase that needs them, so the Phase 1 refactor is not held up.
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
| Segment span on frame | `segment_spans` mixin via each stamped STT (Phases 1-3) | `DiarizationLabeler._on_transcription` | Exactly one span per VAD stop, in stop order; a dropped segment drops its span; the span is consumed when `run_stt` starts, whatever it yields; frame attrs `onoats_segment_start_sample` / `onoats_segment_end_sample`, and `onoats_segment_audio_start_sample` for where the transcribed audio begins (up to 1 s before the start) |
| Class-level order check | `segmented_stt_orders_spans(cls)` (Phase 2) | `_preflight_diarization` (Phase 2) | True only when all of these hold. The `SegmentedSTTService` shape passes today's probe. `cls` is a subclass of it with `SegmentSpanMixin` earlier in the MRO. No class in the MRO before `SegmentedSTTService` redefines or names `_handle_user_stopped_speaking`, `_segment_task_handler`, `_segment_task`, `_push_segment_frames` or `_segment_queue`, or calls `self.run_stt`. Overrides of `run_stt` (through `super().run_stt`), `process_frame`, `start`, `stop`, `cancel` and `cleanup` are allowed. Unreadable source is False |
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
- Preflight matrix: service x flag x extra present/absent x weights cached/absent x service package present/absent/broken.
- Pipeline shape and per-arm service class pins in `tests/test_dual_socket_source.py` for each service with the flag on and off.
- Local-only, real model: `-m diarization_integration` with `ONOATS_DIARIZATION_FIXTURE` on the Whisper path. The two recorder gates (Phases 2 and 3) are run by hand; the Deepgram one needs a live key.

### Test Results

- 2026-12-23 Phase 2 recorder gate, Whisper: **passed**. The real recorder at `7fb15bf` (pipecat 1.19.0, `large-v3-turbo`, the M4 Max in normal use), a stand-in capturer, synthetic speech from the first frame on both sides, two voices on `them`, diarization on.

  | Run | Lines `me` / `them` | Missing | `them` labelled right | p95 window time | Exit |
  |-----|--------------------|---------|-----------------------|-----------------|------|
  | 8 starts of 30-40 s | 42 / 42 | 0 | 42 of 42 | 0.47-0.50x | 0 each |
  | 30 minutes | 331 / 352 | 0 | 352 of 352 | 0.42x | 0 |

  No crash, no degrade and no queue drop. In the long run 2 of 1827 windows were over 0.8x, not next to each other; one took 4.4 s, 21 minutes in, cause unknown, and no line or label was lost. "Missing" compares the sentence numbers in order. The script and the audio stay local, not committed.
- 2026-12-23 Phase 3 live gate, Deepgram: **passed** after one fix. The real recorder (pipecat 1.19.0, nova-3-general, the M4 Max), the same stand-in capturer and synthetic voices, diarization on.

  | Run | Lines `me` / `them` | Missing `them` | `them` labelled right | Exit |
  |-----|--------------------|----------------|-----------------------|------|
  | 40 s | 13 / 7 | 0 | 7 of 7 | 0 |
  | Stop with one request unanswered and one segment queued | 7 / 5 | 0 | 5 of 5 | 0 |
  | 10 minutes, before the fix `8403e9e` | 219 / 115 | **2** | 115 of 115 | 0 |
  | 2 sessions of 5 minutes, after the fix | 218 / 116 | 0 | 116 of 116 | 0 each |
  | 45 s through a proxy that never answers, then Stop | 0 / 0 | all, as expected | none | 0; Stop took 8 s and logged 5 lines cut off |

  Every request had a span, and its audio was 1.5 s longer than the span (pipecat's 1.0 s before and 0.5 s after), less for the first one. `me` has more lines because the streaming service splits a sentence. The API key was in no log. After the fix the answer took 0.4-0.6 s in the median and 0.9 s at worst.
- 2026-12-23 Phase 3 tests: the full suite passed at `ae713b3` (13,548 passed, 0 failed), apart from two wording changes made after it; the phase's Deepgram test files passed again after those and after the fix.
- 2026-12-23 Phase 2 tests: the full suite passed with 0 failures before two small review fixes; the phase's test files passed again after them. The real-model Whisper case in `tests/test_diarization_integration.py` passed on the same two-voice audio.

### Edge Cases to Test

- Empty segment and not-usable segment drop their spans.
- A segment whose `run_stt` yields nothing, yields an `ErrorFrame` or raises still consumes its span.
- Two segments closing back to back; a segment whose transcript arrives after the next VAD stop.
- A transcript that arrives after its span left the coverage ring goes out unlabelled.
- Flag on with a service the preflight cannot prove ordered: refused with the service named.
- Diarizer failure mid-session: frames pass through unlabelled, one WARNING.
- A Deepgram request that hangs, is refused, or fails once; a Stop while one is in flight.

## Acceptance Criteria

- With diarization on, `them` utterances from `whisper` and `deepgram` carry `speakers` labels under the same rules as `websocket`, shown by pipeline-shape tests, the local real-model run for Whisper, and the recorder gates of Phases 2 and 3.
- With diarization off, the pipeline, the JSONL and `import onoats.cli` weight are unchanged (`tests/test_onoats_imports.py`, the flag-off matrix). With it on, the `me` arm and `bot-single` are unchanged. The one exception to both is Requirement 6's: speech still going on at Stop is transcribed (`tests/test_speech_open_at_stop.py`).
- `_preflight_diarization` accepts `websocket`, MLX Whisper and Deepgram, and refuses every other class by name, including the CPU Whisper class.
- `pyproject.toml` requires `pipecat-ai>=1.19.0,<2.0.0`, pinned by `tests/test_release_meta.py`.
- No Whisper, `deepgram`, `mlx` or `mlx_audio` import at import of `onoats.cli` or `segment_spans`.
- The MLX soak numbers, the D1 numbers with the owner's answer, and the word-timestamp matrix are recorded in `## Findings`.
- `AGENTS.md`, `CHANGELOG.md`, `README.md`, `docs/configuration.md` and the decision record match the code.
- Full local suite, `ruff format` and `ruff check` clean; code reviewed.

<!-- reviewed: 2026-12-23 @ c717ffab8963d24031fb663c56fefeda83d7f746 -->

<!-- /review-plan writes the marker line above. Everything below is the workspace: edits here do NOT invalidate the marker. -->

## Progress

- [x] Research (by hand)
- [x] Phase 1: Extract segment-span stamping into a leaf mixin
- [x] Phase 2: Whisper stamping and a service-aware preflight
- [x] Phase 3: Deepgram stamping
- [x] Phase 4: Docs, drift watch and close

## Findings

- 2026-12-23 Phase 4 done in `0d7420c`. The full suite passed on that commit's content (13,552 passed, 0 failed). The review gave five minor findings; four are fixed. The fifth asked to drop "or could not be reached" from the streaming "Deepgram stopped" warning. The text stays, because it is not checked whether a proxy that blocks the connection ends that way; only the review note that explained it with pipecat 1.18 is gone.
- 2026-12-23 Whisper with the real models in a fresh venv (Python 3.13, `uv sync --locked --extra macos --extra diarization`, which also installs the test tools): both cases of `tests/test_diarization_integration.py` passed on the synthetic two-voice audio.
- Open after Phase 4: record one `workflow_dispatch` run of `pipecat-drift.yml`, which needs the branch on GitHub and is the first run of the new check on Linux.
- Follow-up, not in this plan: branches for pipecat older than 1.19 (such as `pipecat_connects_to_deepgram`) can no longer be reached and could be removed.
- 2026-12-23 Word-timestamp matrix. Read from the source, nothing was run. STT server at `d3e9ee5` (`stt_server/`), libraries as installed in its venv. **The protocol cannot carry word times for any backend:** a `TranscriptEvent` holds only `kind` and `text` (`backend.py:21-25`). So the answer today is no for all six; the table says what each backend has before it drops it.

  | Backend | Could the backend get word times? | Where |
  |---------|-----------------------------------|-------|
  | `cohere` | yes, `generate(word_timestamps=True)`, only for a model that has the timing layer | `backends/cohere.py:116-122`; mlx-audio 0.6.11 `cohere_asr_v2.py:539-545` |
  | `kyutai` | only derived: one token for each 80 ms frame, delayed by the model | `backends/kyutai.py:212-221` |
  | `mlx_whisper` | yes, `transcribe(word_timestamps=True)` | `backends/mlx_whisper.py:123`; mlx-whisper 0.4.3 `transcribe.py:73` |
  | `moonshine` | yes, the `word_timestamps` option fills `line.words` | `backends/moonshine.py:251-293`; moonshine-voice 0.1.6 `transcriber.py:262-272, 936` |
  | `nemotron` | yes, tokens with a start and a duration; only the text is kept | `backends/_nemotron_oneshot.py:167` |
  | `parakeet` | yes, tokens with a start and a duration; only the text is kept | `backends/parakeet.py:95-103`; parakeet-mlx 0.8.0 `alignment.py:7-25` |

  No follow-up plan is warranted now. Labels need only the segment's span, which all three services have. Word times would matter only for splitting one segment between two speakers, which the overlap contract rules out, and the work would start with a protocol change in the STT server.
- 2026-12-23 Facts for the Phase 4 docs that are not in the phase text:
  - The three stamped classes are `WebSocketSTTService`, `RecorderWhisperSTTServiceMLX` and `RecorderDeepgramSegmentedSTTService`. The drift check and its test loop over exactly these.
  - `pipecat-drift.yml` `paths:` must gain `segment_spans.py`, `decode_reports.py`, `deepgram_stamped.py`, `test_segment_spans.py`, `test_whisper_stamping.py` and `test_deepgram_stamping.py`. The `workflow_dispatch` run needs the branch on GitHub, so it is recorded after the push, not in the phase commit.
  - The stamped Deepgram class: one limit for all unanswered requests at Stop (`stop_drain_sec`, 8 s), because the recorder's cancel waits behind the unfinished stop; a new connection for each request; its own time limit for each segment; its own HTTP session, closed after the parent drain; `https_proxy` but not `wss_proxy` (replaced on 2026-12-24: it takes `wss_proxy` first).
  - Review Checklist: the "Unclosed client session" won't-fix below belongs there.
  - pipecat older than 1.19.0 can no longer be installed with onoats, so a sentence that says older versions are allowed is stale.
  - Ring: the longest queue delay in the soak was 0.24 s against a ring of 761.5 s.
- 2026-12-23 Phase 3 done in `ae713b3` and `8403e9e`. The text above the marker changed in two places, so it was re-hashed: the gate record, and the sentence on Stop and connections in Phase 3, which now says what the code does.
- 2026-12-23 Deepgram closes an idle connection after 5 s, about the length of a sentence. A request sent as it closes is dropped, or never answered. Synthetic speech, 25-35 requests side by side for about a minute; "hung" is no answer in 8 s:

  | Audio | Gap | Reused: sent / dropped / hung | New: sent / failed |
  |-------|-----|-------------------------------|--------------------|
  | 2 s | 4.60-5.40 s | 369 / 20 / 0 | 369 / 0 |
  | 2 s | 4.88-5.02 s | 342 / 49 / 0 | 332 / 0 |
  | 5 s | 3.70-4.70 s | 316 / 0 / 0 | 293 / 0 |
  | 5 s | 4.89-5.01 s | 219 / 46 / 7 | 226 / 0 |

  pipecat's own `DeepgramSegmentedSTTService` has this with any shared session. Not reported upstream yet.
- 2026-12-23 For Phase 4, from the Phase 3 review: say in the docs that diarized Deepgram takes its proxy from `https_proxy` (the streaming side also reads `wss_proxy`) (replaced on 2026-12-24: it takes `wss_proxy` first). Won't fix: a Start that fails after the service is built logs one "Unclosed client session" line, because the process is exiting.
- 2026-12-23 Phase 2 done in `7fb15bf`; the gate is in `### Test Results` (its text is above the marker, so the marker was re-hashed for that record only). For Phase 4: `pipecat-drift.yml` must also list `segment_spans.py`, and `diarization_timeline.py` now imports `segment_spans` inside one function, so AGENTS.md should say it has no `onoats` imports at import time.
- 2026-12-23 Decision (owner): D1 is approved. With diarization on, the `them` side sends Deepgram one pre-recorded request per segment.
- 2026-12-23 D1 numbers (nova-3, synthetic speech, a new connection for each request, from this Mac). From sending a segment to its text:

  | Speech | Median | Worst | Runs |
  |--------|--------|-------|------|
  | 2 s | 0.13 s | 0.19 s | 8 |
  | 5 s | 0.17 s | 0.59 s | 8 |
  | 10 s | 0.21 s | 0.76 s | 8 |
  | 60 s | 0.35 s | 0.38 s | 4 |
  | 180 s | 0.40 s | 0.40 s | 3 |
  | 360 s | 0.58 s | 0.59 s | 2 |
  | 5 s, streaming, from Finalize | 0.05 s | 0.07 s | 5 |

  All 28 models in `DEEPGRAM_LANGUAGES` were accepted on the streaming check and on the pre-recorded endpoint, with and without a vocabulary term; `multi` was accepted on nova-3, nova-3-medical and nova-2, also with a full vocabulary. No samples, one sample, 10 ms, silence of 0.1, 2 and 60 s, 2 s of noise and 20 minutes of speech (2.2 s to answer) all returned HTTP 200, so none of them would make the service unusable.
- 2026-12-23 Deepgram's price and limits, from https://deepgram.com/pricing.md and https://developers.deepgram.com/reference/api-rate-limits: Nova-3 pay as you go is $0.0043 a minute pre-recorded ($0.0052 multilingual) against $0.0048 streaming at a promotional price, normally $0.0077 ($0.0058, normally $0.0092). A vocabulary costs $0.0013 a minute on both. Billing is per second with no minimum. 50 pre-recorded requests at once per project (the pre-recorded guide says 100), 150 streaming. Files up to 2 GB, 10 minutes of processing.
- 2026-12-23 `/review-plan` (run 20261223T141605, five lenses plus the Contradiction Pass): 39 findings, 0 Critical, 23 Important, 16 Minor, all accepted; none waived. The contract changed in these ways: the Whisper import in the preflight runs on its own thread; the order check also requires the stamping mixin; recorder gates for Whisper and Deepgram; a time limit, proxy settings and three warnings for Deepgram; the pipecat floor moved to Phase 2; the research step is no longer a `/conduct` phase. Finding 28 (what the decision record says if D1 is rejected) fell away with the approval. Two entries below are history: `whisper_stamped.py` was never created (the mixin went onto the class in `whisper_service.py`), and `deepgram-sdk` is no longer in the lock file.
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
- 2026-12-23 Contract brought in line with those PRs, so the review marker is removed until `/review-plan` runs again. (It ran the same day and signed the plan: see the entry for run 20261223T141605.) Three points change earlier owner decisions, and the owner approved them on 2026-12-23: the soak rule (0.6x to 0.8x), the pipecat floor (1.17.0 in the 1.9.0 plan to 1.19.0 here) and the order (this plan now lands before the 1.9.0 plan's Phase 2).
- 2026-12-23 From the code review: the stamped Deepgram class no longer uses aiohttp's `trust_env=True`, which the Requirements name. It also reads `~/.netrc`, where a `default` entry or one for Deepgram made every request fail, and it ignores an `https://` proxy and sent the audio directly. Each request now gets its proxy from `_env_proxy` (environment, then the macOS settings with their exceptions). The intent is unchanged: the same proxy settings as the streaming connection, except `wss_proxy` and SOCKS. An `https://` proxy was tested only with a local server, not against Deepgram.

- 2026-12-23 From the review gauntlet, round 1. Three points go beyond or against the contract's text:
  - `aiohttp` is declared in `pyproject.toml`, with pipecat's own bounds, because `deepgram_stamped.py` imports it. Requirement 10 says no new dependencies; the resolved package set is unchanged.
  - The per-class order check is stricter than the seam table: no class but the mixin may name the span data or redefine its helpers, and each span is taken exactly once.
  - The status file is written on a change of case, and again with each further event until a write succeeds.
  - Open, for the owner: speech still going on at Stop is not transcribed, by any service that works per segment; and a proxy set only in `wss_proxy` hides the macOS proxy from the diarized requests, which then go straight to Deepgram. The docs now say both.
- 2026-12-24 From the review gauntlet, round 2:
  - The per-class order check reads the mixin's names from the mixin instead of a copied list, which had missed `_stamp_segment_samples`. Other classes may call only its three span methods, and a `run_stt` override ahead of it has exactly one `super().run_stt` or one take.
  - A pipecat whose `DeepgramSegmentedSTTService.run_stt` does not call `_transcribe` is refused before recording, because the time limits and the proxy-error text live in an override of it.
- 2026-12-24 From the review gauntlet, round 3: a segment that the limit at Stop cuts off, sent or not, no longer reports "did not transcribe a line". That warning stayed in the stopped record after a clean Stop. The log still counts these segments, and an earlier warning stays. Every other outcome during Stop is reported as before.
- 2026-12-24 Decisions (owner) on the points the review gauntlet left open. "Fix all", with four choices made one at a time:
  - Speech still going on at Stop is transcribed, for every service that works per segment and on both sides. This is the one allowed change to the flag-off pipeline (Requirement 6).
  - Diarized Deepgram never bypasses a proxy that is set for `https://` addresses (`http_proxy` is not: see round 7). It uses `wss_proxy` as the live stream does. With only a SOCKS proxy, Start refuses; if the network changes to one during a recording, those lines are lost with a warning.
  - No limit on the finished segments that wait while Deepgram is slow. Non-stop speech is about 115 MB an hour, and a limit would drop speech that can still be transcribed.
  - A line gets no label when the diarizer hears another speaker in the audio kept from before the VAD reported speech (up to 1 s). This changes `websocket` too, and replaces the 20261007 plan's choice to ignore that audio.
  - Fixed without a choice to make: the API key in the exception on Deepgram's error frame, a failed status write after a permanent refusal, the second Ctrl+C during Deepgram's drain, and `trust_env=True` in this plan's Phase 3 text.
- 2026-12-24 Limit for the other speaker before the VAD start (`OTHER_BEFORE_MIN_SEC`, 0.1 s). Measured with the cached Nemotron model, the real Silero VAD and `say` voices; no recording was used.
  - Ordinary turn-taking: 6 pairs of voices, 7 pauses from 0 to 1.3 s, 10 sentences each, 313 segments, 312 with a label. The activity of other speakers before the VAD start was 0 ms on 307 lines, 20 ms on one, and 180, 280, 370 and 390 ms on four. Any limit from 30 to 180 ms takes the label from those same four; two of the four labels were wrong. With pauses under 0.2 s the VAD joins the turns, so there are only 13 lines for those.
  - A short or quiet sound of the other voice before the line (100-200 ms cut from a word, or a word at 5-10% of its level): 78 lines held one, all with a label. The number that lose it, by limit: 51 at 30 ms, 49 at 50 ms, 46 at 100 ms, 25 at 200 ms. In 27 of the 32 lines that keep the label at 100 ms, the diarizer heard no second speaker at all.
  - 0.1 s and not less: the only noise measured was 20 ms on one line, but these voices are clean and a call is not. Below 0.1 s there is hardly a word to hear.
- 2026-12-24 Contract edited and re-signed with the owner's approval, without a new review, as on 2026-12-21. Requirement 6 and the acceptance criterion that repeats it now allow one change with the flag off: speech still going on at Stop is transcribed. The Phase 3 sentence on `trust_env=True` now says how the requests take their proxy. The seam row for the span names the third frame attribute, which the rule for the audio before the VAD start needs.
- 2026-12-24 Beyond the owner's wording: streaming Deepgram lost its last words at Stop too, also when the speech had just ended, because pipecat stops listening before Deepgram answers. `RecorderDeepgramSTTService.stop` now waits for that answer, at most until 2 s after the end of speech was reported. It covers `me` and `bot-single` with the flag on or off.
- 2026-12-24 From the review gauntlet, round 4: how a Stop knows that streaming Deepgram's last words are in. Each request had its own 2 s deadline, so an answer that came after it was counted for the next request, and Stop ended before that one's words. Now nothing expires: requests and answers are counted per connection, and Stop ends early only when none is open.
  - Deepgram's page on `Finalize` says an answer is not guaranteed when little audio is left. After a missing one, a Stop within 2 s of speech waits until the limit, for as long as that connection lasts. Waiting costs at most 2 s; ending early loses words.
- 2026-12-24 Also from round 4: diarized Deepgram would have written each line it transcribed to the run log, as Whisper has done in released versions. pipecat logs the text at DEBUG. The log patcher now puts a character count in its place, for every service.
- 2026-12-24 MLX can hang when the diarizer and Whisper run together: found, and fixed by a floor of `mlx>=0.32.1`.
  - One of seven runs of `tests/test_diarization_integration.py` hung on mlx 0.31.2. One thread looped inside an insert into MLX's kernel map, and another waited for its lock. Up to 0.32.0, `Device::get_kernel` inserts into that map while it holds only a shared lock (ml-explore/mlx#4043, first released in 0.32.1).
  - Reproduced without onoats: 8 threads that use the same 200 new kernels failed in 14 of 20 processes on 0.31.2 (8 crashes, 6 hangs). `tests/test_mlx_threads.py` runs up to five such processes. It failed in 16 of 16 runs on 0.31.2 and passed in 15 of 15 on 0.32.5.
  - Requirement 10 says no new dependencies. This is a floor on a package that both extras already install; in `uv.lock` only `mlx` and `mlx-metal` changed. The lock holds 0.32.5, because 0.33.0 has no macOS 14 wheels and onoats supports macOS 14.4. An install on macOS 15 or newer gets 0.33.0, so that was tested too.
  - Streams and compile caches belong to one thread since 0.32. Whisper loaded in one thread and used in 160 fresh ones, with the diarizer in its own: no stream error and every text right, on 0.31.2, 0.32.5 and 0.33.0. Memory grew the same way on all three, to about 11 GB, nearly all of it MLX's cache of freed buffers. So the growth is not from this change; no limit on that cache is set.
  - The 30-minute test again, on the same Mac, with the Whisper lock as shipped and the language detected per line. Synthetic speech from `say`, different on each side, both sides talking nearly all the time from the first second. The old run used real recordings, so its numbers do not compare directly; the 10 minutes on 0.31.2 used the new audio and show no change in speed.

  | | 0.31.2, 2026-12-21, recordings | 0.31.2, 10 min | 0.32.5, 30 min | 0.33.0, 30 min |
  |---|---|---|---|---|
  | p95 window | 0.697x | 0.588x | 0.582x | 0.589x |
  | p95 while Whisper decoded / idle | 0.740x / 0.256x | 0.647x / 0.329x | 0.636x / 0.332x | 0.640x / 0.328x |
  | slowest window | 1.387x | 0.784x | 0.818x | 0.877x |
  | crash, stream error, degrade, queue drops | none | none | none | none |
  | transcripts / segments | 1057 / 1057 | 239 / 239 | 720 / 720 | 720 / 720 |
  | lines with the wrong text | not checked | 0 | 0 | 0 |
  | decode p95, mic / system | 0.710 s / 0.700 s | 0.489 s / 0.618 s | 0.596 s / 0.718 s | 0.560 s / 0.706 s |
  | longest queue delay | 0.240 s | 1.12 s | 1.00 s | 0.96 s |
  | peak RSS | 2.79 GB | 2.63 GB | 3.65 GB | 3.63 GB |
  | load average | 5-10 | 7-17 | 6-65 | 6-26 |

  - The queue delay is the audio waiting for the diarizer. It was 0.8 to 1.4 s in the 24 s starts too, so the model load at the start most likely sets it. How the old run measured it is not recorded. Other programs caused the load peaks. "Wrong" means that fewer than half of a line's words were in what the voice said.
  - 12 starts of 24 s on 0.32.5 and 12 on 0.33.0, with speech on both sides from the first second: 114 of 114 lines each, none wrong, no crash, degrade, drop or stream error; the highest p95 was 0.70x and 0.72x. `tests/test_diarization_integration.py`: 12 of 12 on 0.32.5 and 10 of 10 on 0.33.0.
  - Not tested: real calls, slower Macs, other models, macOS 14 and 15.
- 2026-12-24 From the review gauntlet, round 5: the 2 s for streaming Deepgram's last words now start once the request has been sent (owner decision: keep the wait, simplify it). They started before the send, and a send into a stalled connection can take up to 5 s, so the limit could be over before Deepgram had the request. The code that marked the later of several open answers as final is gone, because it could mark one after new speech had begun. Then pipecat marks at most the first of them, which only `--live-terminal` shows.
- 2026-12-24 Also from round 5: a proxy setting without a host, such as `http://` or a blank, sent diarized audio straight to Deepgram, because aiohttp takes an empty URL for no proxy. The request now fails with the fixed text for an invalid address, and the line is lost. The next proxy is not tried; `websockets` does not try it either (`get_proxy` takes the first one that is set, and `parse_proxy` refuses it).
- 2026-12-24 The limit for the other speaker before a line is now a setting, with 0.1 s as the default (owner decision: "make this configurable, and use 0.1 as a default"). `[stt].diarization_other_speaker_sec`, `ONOATS_DIARIZATION_OTHER_SPEAKER_SEC` and its `_DEFAULT` variable follow `diarization_idle_remint_sec` in every layer. It is not in `session_meta`, because that would change the queue contract; the session total in the run log names it. The same synthetic calls as above give, by limit:

  | limit | wrong-speaker risks caught, of 78 | ordinary labels lost, of 312 |
  |---|---|---|
  | 0.03 s | 51 | 4 |
  | 0.1 s | 46 | 4 |
  | 0.15 s | 36 | 4 |
  | 0.2 s | 25 | 3 |
  | 0.3 s | 9 | 2 |
  | 0.4 s | 6 | 0 |
  | 0.5 s | 0 | 0 |

  - The longest sound of another speaker in these calls was 0.49 s, so 0.5 s acts like no check at all. Real calls are not measured.
- 2026-12-24 From the review gauntlet, round 6: one rule for a usable proxy (owner decision). For diarized Deepgram a proxy must be `http://` or `https://` with a host name. `_env_proxy` decides, for the check before recording and for every request. It replaces the separate host check from round 5, which only the requests had.
  - Before, `proxy.corp:3128` passed the check, and then every line from the other side was lost with a warning that did not name the proxy. `htttps://user:password@proxy` sent the password to that proxy unencrypted, because aiohttp uses plain HTTP for a scheme it does not know.
  - A refused address is not skipped for the next proxy, also when a SOCKS proxy comes first. With SOCKS first, a bad address second and a good one third, onoats used the third before; now it refuses.
- 2026-12-24 Also from round 6: a limit just above 1 s could still remove a label. The diarizer's 10 ms rows count whole, so an unaligned second of audio touches 101 rows and counted as 1.01 s. The count is now at most the length of that audio. No label changes at a limit up to 1 s, unless the old count was longer than the audio itself.
- 2026-12-24 From the review gauntlet, round 7:
  - The time of another speaker before a line was rounded down to whole milliseconds before the comparison with the limit, so 100.5 ms kept the label at a limit of 0.1005. The exact time is compared now. Counts of whole 10 ms rows give the same result as before, so the default and the measurements above stand.
  - With only `http_proxy` set, or in macOS only "Web proxy (HTTP)", diarized Deepgram and the live stream both go straight to Deepgram, because its addresses are `https://`. This stays, as Python's rule (owner decision). The docs now name it as the third such case.
  - After a `Finalize` that could not be sent, a Stop can wait for an answer that will not come, at most until 2 s after the last send that worked. No words are lost. Recorded in the Review Checklist in AGENTS.md, not changed.
  - The Dependencies line above names `mlx` 0.31.2, the version when the plan was written. The lock now holds 0.32.5.

## Promoted Decisions

Links to the `docs/decisions/` records `/update-docs` promoted from this plan, one line per approved record. This section sits below the marker, so adding a link does not invalidate the review.

- `docs/decisions/20261223-one-diarizer-for-every-stt-service.md`: One diarizer labels every STT service, matched by segment order
- `docs/decisions/20261223-lock-only-the-whisper-decode.md`: Only the MLX Whisper decode is locked, not all MLX work

## Issues & Solutions

### Issue 1: (none yet)

## Final Results

With diarization on, `them` lines carry speaker labels for `websocket`, MLX Whisper and Deepgram. The live gates with the real recorder and synthetic voices labelled every line right: 394 of 394 with Whisper, and 116 of 116 with Deepgram after the connection fix. They cover one Mac, one model per service and clean voices that take turns. Real calls and slower Macs are not tested.
