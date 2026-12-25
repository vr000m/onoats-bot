"""Phase 2 — `onoats.stt.diarization_timeline`: the leaf module owning the
correlation clock, the worker-written / loop-read `DiarizationTimeline`, the
label policy and its named constants.

Interface assumptions (from plan Req 1; the plan does not pin these, so a
mismatch here is an interface finding, not necessarily an impl bug):
  * `record(start_sample, probs)` takes a 2-D numpy array shaped
    `(frames, slots)`, one row per 10 ms (160-sample) frame.
  * `label_for(start, end)` returns `Label(speakers: list[str], overlap: bool)`
    or `None`.
  * the shared counter helper is `SampleCounter` with `.advance(n) -> start`
    (returns the position of the first sample of the chunk) and `.samples`.
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import importlib.util
import inspect
import pkgutil
import sys
import textwrap
import types
import threading
from pathlib import Path

import numpy as np
import pytest
from loguru import logger

from pipecat.services.stt_service import SegmentedSTTService

import onoats
from onoats.stt import diarization_timeline as dt
from onoats.stt import segment_spans
from onoats.stt.segment_spans import SegmentSpanMixin
from onoats.stt.diarization_timeline import DiarizationTimeline

SR = 16000
HOP = 160
FPS = SR // HOP  # frames per second


def probs(n_frames, **slots):
    """(n_frames, SLOTS) array; `s0=0.95` sets slot 0 to that probability."""
    n_slots = 8
    arr = np.zeros((n_frames, n_slots), dtype=np.float32)
    for name, val in slots.items():
        arr[:, int(name[1:])] = val
    return arr


ON = 0.99  # comfortably above any sane ACTIVITY_THRESHOLD


def seconds(s):
    return int(s * SR)


def frames(s):
    return int(s * FPS)


@pytest.fixture
def tl():
    t = DiarizationTimeline()
    t.set_slot_count(8)
    return t


@pytest.fixture
def warnings_log():
    msgs = []
    sink_id = logger.add(lambda m: msgs.append(m), level="WARNING", format="{message}")
    yield msgs
    logger.remove(sink_id)


# ---------------------------------------------------------------------------
# Leaf-module boundary
# ---------------------------------------------------------------------------


def test_module_imports_no_onoats_or_mlx():
    src = Path(dt.__file__).read_text()
    tree = ast.parse(src)
    # ``segment_spans`` imports this module, so the class check may only reach
    # back for the mixin from inside a function.
    deferred = {
        node
        for fn in ast.walk(tree)
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
        for node in ast.walk(fn)
        if isinstance(node, ast.ImportFrom)
        and node.module == "onoats.stt.segment_spans"
    }
    for node in ast.walk(tree):
        if node in deferred:
            continue
        names = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                names = ["<relative>"]
            elif node.module:
                names = [node.module]
        for n in names:
            assert not n.startswith("onoats"), n
            assert n != "<relative>"
            assert "mlx" not in n, n


def test_constants_exist_and_sane():
    for name in (
        "ACTIVITY_THRESHOLD",
        "DOMINANT_MARGIN",
        "OVERLAP_MIN_FRACTION",
        "MIN_COVERAGE_FRACTION",
        "HOLD_SEC",
        "MAX_TURN_SEC",
        "DECODE_TIMEOUT_RATIO",
        "RING_HEADROOM_SEC",
    ):
        assert hasattr(dt, name), name
    assert 0 < dt.ACTIVITY_THRESHOLD < ON
    assert 0 < dt.OVERLAP_MIN_FRACTION < 1
    assert 0 < dt.MIN_COVERAGE_FRACTION <= 1
    assert dt.HOLD_SEC > 0 and dt.RING_HEADROOM_SEC > 0


def test_max_turn_sec_parity_with_stt_server_protocol():
    protocol = pytest.importorskip("stt_server.protocol")
    assert dt.MAX_TURN_SEC == protocol.MAX_UNCOMMITTED_SECONDS


# ---------------------------------------------------------------------------
# Correlation clock
# ---------------------------------------------------------------------------


def test_sample_counter_is_contiguous_and_monotonic():
    c = dt.SampleCounter()
    assert c.advance(320) == 0
    assert c.advance(160) == 320
    assert c.advance(1600) == 480
    assert c.samples == 2080


def test_two_counters_over_same_stream_agree():
    a, b = dt.SampleCounter(), dt.SampleCounter()
    for n in (320, 160, 480, 640, 160):
        assert a.advance(n) == b.advance(n)
    assert a.samples == b.samples


# ---------------------------------------------------------------------------
# Label policy
# ---------------------------------------------------------------------------


def test_is_ready_tracks_slot_count():
    t = DiarizationTimeline()
    assert not t.is_ready  # worker still loading the model
    t.set_slot_count(8)
    assert t.is_ready


def test_label_none_until_slot_count_set():
    t = DiarizationTimeline()
    t.record(0, probs(frames(1), s0=ON))
    assert t.label_for(0, seconds(1)) is None
    t.set_slot_count(8)
    label = t.label_for(0, seconds(1))
    assert label is not None and label.speakers == ["S1"]


def test_dominant_speaker(tl):
    tl.record(0, probs(frames(2), s0=ON))
    label = tl.label_for(0, seconds(2))
    assert label.speakers == ["S1"]
    assert label.overlap is False


def test_overlap_above_threshold(tl):
    tl.record(0, probs(frames(2), s0=ON, s1=ON))
    label = tl.label_for(0, seconds(2))
    assert label.overlap is True
    assert sorted(label.speakers) == ["S1", "S2"]


def test_overlap_below_threshold_is_dominant_only(tl):
    n = frames(10)
    arr = probs(n, s0=ON)
    short = max(1, int(n * dt.OVERLAP_MIN_FRACTION / 2))
    arr[:short, 1] = ON
    tl.record(0, arr)
    label = tl.label_for(0, seconds(10))
    assert label.speakers == ["S1"]
    assert label.overlap is False


def _sole_candidate_window(a_on, a_on_b, b_on, b_on_a):
    """150-row window: slot 0 (A) active 40 rows (fraction 0.27 -> the sole
    candidate), then slot 1 (B) active 25 rows (fraction 0.17), then silence.
    ``a_on_b`` is A's probability on B's rows, ``b_on_a`` B's on A's rows."""
    n_a, n_b, n = 40, 25, 150
    arr = probs(n)
    arr[:n_a, 0] = a_on
    arr[:n_a, 1] = b_on_a
    arr[n_a : n_a + n_b, 1] = b_on
    arr[n_a : n_a + n_b, 0] = a_on_b
    assert n_a / n >= dt.OVERLAP_MIN_FRACTION > n_b / n
    return arr, n * HOP


def test_top_not_sole_candidate_requires_margin(tl):
    # A barely active (sole candidate, score ~0.31), B louder but brief
    # (score ~0.38): B tops the ranking but leads by < DOMINANT_MARGIN.
    arr, end = _sole_candidate_window(0.51, 0.0, 1.0, 0.0)
    tl.record(0, arr)
    assert tl.label_for(0, end) is None


def test_top_not_sole_candidate_with_margin_is_labelled(tl):
    # Same shape, but B sits just below threshold under A (score ~0.66 vs
    # ~0.31): B leads by >= DOMINANT_MARGIN, so it is labelled.
    arr, end = _sole_candidate_window(0.51, 0.0, 1.0, 0.45)
    tl.record(0, arr)
    label = tl.label_for(0, end)
    assert label is not None
    assert label.speakers == ["S2"]
    assert label.overlap is False


def test_sole_candidate_on_top_needs_no_margin(tl):
    # A is the sole candidate AND top-scored (~0.48 vs ~0.35, lead below
    # DOMINANT_MARGIN): labelled A with no margin check.
    arr, end = _sole_candidate_window(0.6, 0.3, 0.9, 0.0)
    tl.record(0, arr)
    label = tl.label_for(0, end)
    assert label is not None
    assert label.speakers == ["S1"]
    assert label.overlap is False


def test_label_for_reason_names_the_rule_that_left_a_line_unlabelled(tl):
    # Not ready: slot count never set.
    cold = DiarizationTimeline()
    cold.record(0, probs(frames(1), s0=ON))
    label, why = cold.label_for_reason(0, seconds(1))
    assert label is None and why.startswith("not_ready")
    # Empty window.
    assert tl.label_for_reason(5, 5)[1] == "empty_window: window=0 samples"
    # A reversed window reports its real (negative) length, not 0.
    assert tl.label_for_reason(10, 4)[1] == "empty_window: window=-6 samples"
    # Too little recorded coverage: 1 s recorded, 3 s asked for.
    tl.record(0, probs(frames(1), s0=ON))
    label, why = tl.label_for_reason(0, seconds(3))
    assert label is None and why.startswith("low_coverage")
    assert "window=3000ms" in why and "covered=0.33" in why


def test_label_for_reason_no_active_frames_and_margin(tl):
    tl.record(0, probs(frames(1)))  # recorded, nobody above threshold
    label, why = tl.label_for_reason(0, seconds(1))
    assert label is None and why.startswith("no_active_frames")
    assert "rows=100" in why and "peak=0.00" in why
    arr, end = _sole_candidate_window(0.51, 0.0, 1.0, 0.0)
    t2 = DiarizationTimeline()
    t2.set_slot_count(8)
    t2.record(0, arr)
    label, why = t2.label_for_reason(0, end)
    assert label is None and why.startswith("margin:") and "lead=" in why
    assert "active=" in why


def test_label_for_reason_bad_rows_when_a_slot_is_beyond_the_model(tl):
    small = DiarizationTimeline()
    small.set_slot_count(2)
    small.record(0, probs(frames(1), s0=ON, s3=ON))  # slot 3 cannot be mapped
    label, why = small.label_for_reason(0, seconds(1))
    assert label is None and why == "bad_rows: window=1000ms"


def test_label_for_reason_is_none_for_a_labelled_window_and_matches_label_for(tl):
    tl.record(0, probs(frames(2), s0=ON))
    label, why = tl.label_for_reason(0, seconds(2))
    assert why is None
    assert label == tl.label_for(0, seconds(2))


_BEFORE = {
    "nobody": {},
    "same": {0},
    "other": {2},
    "both": {0, 2},
    "two others": {2, 3},
    "unmapped": {6},
    "gap": None,
    "not recorded": None,
}
_WINDOWS = {"single": {0}, "overlap": {0, 1}, "none": set()}


@pytest.mark.parametrize("span_ms", [0, 50, 300, 1000])
@pytest.mark.parametrize("active_ms", [10, 90, 100, 110, 400, 1500])
@pytest.mark.parametrize("window", list(_WINDOWS))
@pytest.mark.parametrize("before", list(_BEFORE))
def test_a_label_needs_the_audio_before_it_to_be_its_speakers(
    before, window, active_ms, span_ms
):
    """``active_ms`` of activity up to the window; the transcribed audio begins
    ``span_ms`` before the window, so activity ahead of that is another line's."""
    t = DiarizationTimeline()
    t.set_slot_count(5)
    for slot in range(4):  # S1..S4 have spoken
        t.record(seconds(slot), probs(FPS, **{f"s{slot}": ON}))
    start = seconds(8)
    lead = active_ms // 10
    rows = probs(2 * FPS)
    if _BEFORE[before] is not None:
        rows[2 * FPS - lead :, list(_BEFORE[before])] = ON
        t.record(start - seconds(2), rows)
    elif before == "gap":
        t.record_gap(start - seconds(2), start)
    speakers = probs(2 * FPS)
    speakers[:, list(_WINDOWS[window])] = ON
    t.record(start, speakers)
    end = start + seconds(2)

    plain = t.label_for_reason(start, end)
    label, why = t.label_for_reason(start, end, start - seconds(span_ms / 1000))
    someone_else = before in ("other", "both", "two others", "unmapped")
    if window != "none" and someone_else and min(active_ms, span_ms) >= 100:
        heard = min(active_ms, span_ms)
        assert plain[0] is not None
        assert (label, why) == (
            None,
            f"other_speaker_before: window=2000ms other={heard}ms",
        )
    else:
        assert (label, why) == plain
        assert (label is None) == (window == "none")
    assert t.label_for(start, end, start - seconds(span_ms / 1000)) == label


@pytest.mark.parametrize(
    ("setting", "limit_ms"),
    [(None, 100), (0.07, 70), (0.3, 300), (1.0, 1000), (1.01, None), (1e300, None)],
)
@pytest.mark.parametrize("off_by_ms", [-10, 0, 10])
def test_the_other_speaker_limit_is_per_timeline(setting, limit_ms, off_by_ms):
    """Just under the limit keeps the label, at the limit loses it. Above 1 s, all
    there is before a line, nothing does."""
    t = DiarizationTimeline(other_speaker_sec=setting)
    t.set_slot_count(5)
    t.record(0, probs(FPS, s0=ON))
    heard_ms = min(1000, (limit_ms or 1000) + off_by_ms)
    before = probs(FPS)
    before[FPS - heard_ms // 10 :, 1] = ON
    t.record(seconds(1), before)
    t.record(seconds(2), probs(2 * FPS, s0=ON))

    label, why = t.label_for_reason(seconds(2), seconds(4), seconds(1))

    if limit_ms is not None and heard_ms >= limit_ms:
        assert label is None
        assert why == f"other_speaker_before: window=2000ms other={heard_ms}ms"
    else:
        assert (label.speakers, why) == (["S1"], None)


@pytest.mark.parametrize("off_grid", [0, 1, 80, dt.FRAME_SAMPLES - 1])
@pytest.mark.parametrize("audio_ms", [50, 95, 100, 995, 1000])
@pytest.mark.parametrize("setting", [0.05, 0.1, 0.99, 1.0, 1.005, 1.01])
def test_no_more_is_counted_before_a_line_than_there_is(setting, audio_ms, off_grid):
    """Somebody else speaks through all of it. Off the row grid, the rows it touches
    are longer than it is."""
    t = DiarizationTimeline(other_speaker_sec=setting)
    t.set_slot_count(5)
    t.record(0, probs(FPS, s0=ON))
    t.record(seconds(1), probs(2 * FPS, s1=ON))
    t.record(seconds(3), probs(2 * FPS, s0=ON))
    start = seconds(3) - off_grid
    audio_start = start - seconds(audio_ms / 1000)

    label, why = t.label_for_reason(start, start + seconds(2), audio_start)

    if audio_ms / 1000 >= setting:
        assert label is None
        assert why == f"other_speaker_before: window=2000ms other={audio_ms}ms"
    else:
        assert (label.speakers, why) == (["S1"], None)


def _other_before(setting, samples, rows):
    """Somebody else speaks in the last ``rows`` rows before a line, whose audio
    begins ``samples`` before it."""
    t = DiarizationTimeline(other_speaker_sec=setting)
    t.set_slot_count(5)
    t.record(0, probs(FPS, s0=ON))
    before = probs(2 * FPS)
    before[2 * FPS - rows :, 1] = ON
    t.record(seconds(1), before)
    t.record(seconds(3), probs(FPS, s0=ON))
    return t.label_for_reason(seconds(3), seconds(4), seconds(3) - samples)


@pytest.mark.parametrize("off_by", [-1, 0, 1])
@pytest.mark.parametrize(
    ("setting", "limit"),
    [(0.05, 800), (0.1, 1600), (0.1005, 1608), (0.10075, 1612), (0.9999375, 15999)],
)
def test_the_other_speaker_limit_is_exact_to_the_sample(setting, limit, off_by):
    """Only the reason rounds the time to whole milliseconds."""
    samples = limit + off_by
    label, why = _other_before(setting, samples, 2 * FPS)
    if off_by >= 0:
        assert label is None
        assert why.endswith(f" other={samples * 1000 // SR}ms")
    else:
        assert (label.speakers, why) == (["S1"], None)


@pytest.mark.parametrize("rows", range(1, FPS + 1))
def test_whole_rows_meet_a_limit_given_in_whole_rows(rows):
    """Division by the sample rate gives the same number as the setting's own text."""
    limit = float(f"{rows / FPS:.2f}")
    for setting, kept in [
        (np.nextafter(limit, 0), False),
        (limit, False),
        (np.nextafter(limit, 2), True),
    ]:
        label, why = _other_before(setting, SR, rows)
        assert (label is not None) == kept
        assert why == (
            None if kept else f"other_speaker_before: window=1000ms other={rows * 10}ms"
        )


def test_one_of_two_overlapping_speakers_before_the_window_keeps_the_label(tl):
    tl.record(0, probs(FPS, s0=ON))
    tl.record(seconds(1), probs(FPS, s0=ON, s1=ON))
    label, _why = tl.label_for_reason(seconds(1), seconds(2), 0)
    assert label.overlap and sorted(label.speakers) == ["S1", "S2"]


def test_a_slot_that_got_a_new_number_before_the_window_is_another_speaker():
    t = DiarizationTimeline(idle_remint_sec=0.3)
    t.set_slot_count(8)
    t.record(0, probs(20, s0=ON))  # S1, then 0.4 s of nothing
    t.record(seconds(0.2), probs(40))
    t.record(seconds(0.6), probs(FPS, s0=ON))  # S2
    start = seconds(0.6)
    assert t.label_for(start, start + seconds(1)).speakers == ["S2"]
    label, why = t.label_for_reason(start, start + seconds(1), 0)
    assert label is None and why.endswith("other=200ms")


def test_slot_mapping_by_first_activity(tl):
    # Slot 3 speaks first -> S1; slot 0 later -> S2.
    tl.record(0, probs(frames(2), s3=ON))
    tl.record(seconds(2), probs(frames(2), s0=ON))
    assert tl.label_for(0, seconds(2)).speakers == ["S1"]
    assert tl.label_for(seconds(2), seconds(4)).speakers == ["S2"]


def _long_tl():
    t = DiarizationTimeline(capacity_sec=100_000)
    t.set_slot_count(8)
    return t


def test_idle_slot_gets_a_fresh_label_never_a_reused_one():
    t = _long_tl()
    idle = dt.SLOT_IDLE_REMINT_SEC
    t.record(0, probs(frames(2), s3=ON))
    t.record(seconds(10), probs(frames(2), s0=ON))
    t.record(seconds(idle + 100), probs(frames(2), s3=ON))  # slot 3 again, much later
    assert t.label_for(0, seconds(2)).speakers == ["S1"]
    assert t.label_for(seconds(10), seconds(12)).speakers == ["S2"]
    # S3 - not S1: slot 3 may have been recycled for a different person.
    again = t.label_for(seconds(idle + 100), seconds(idle + 102))
    assert again.speakers == ["S3"]


def test_slot_active_again_within_the_idle_threshold_keeps_its_label():
    t = _long_tl()
    t.record(0, probs(frames(2), s3=ON))
    t.record(seconds(dt.SLOT_IDLE_REMINT_SEC - 10), probs(frames(2), s3=ON))
    assert t.label_for(0, seconds(2)).speakers == ["S1"]
    later = seconds(dt.SLOT_IDLE_REMINT_SEC - 10)
    assert t.label_for(later, later + seconds(2)).speakers == ["S1"]


def test_idle_is_measured_from_the_slots_last_active_frame_not_the_gap_start():
    t = _long_tl()
    step = dt.SLOT_IDLE_REMINT_SEC * 0.6  # each gap alone is under the threshold
    for i in range(4):
        t.record(seconds(i * step), probs(frames(2), s3=ON))
    last = seconds(3 * step)
    assert t.label_for(last, last + seconds(2)).speakers == ["S1"]


def test_remint_numbers_are_unbounded_past_the_slot_count():
    t = _long_tl()
    gap = dt.SLOT_IDLE_REMINT_SEC + 60
    for i in range(10):  # one slot, ten incarnations: S1..S10 with only 8 slots
        t.record(seconds(i * gap), probs(frames(2), s0=ON))
    last = seconds(9 * gap)
    assert t.label_for(last, last + seconds(2)).speakers == ["S10"]


def test_remint_applies_per_slot_and_overlap_uses_each_slots_generation():
    t = _long_tl()
    gap = dt.SLOT_IDLE_REMINT_SEC + 60
    t.record(0, probs(frames(2), s0=ON, s1=ON))  # S1 and S2
    start = seconds(gap)
    t.record(start, probs(frames(2), s0=ON, s1=ON))  # both idle too long: S3, S4
    label = t.label_for(start, start + seconds(2))
    assert label.overlap is True
    assert sorted(label.speakers) == ["S3", "S4"]


def test_out_of_order_recording_does_not_remint():
    t = _long_tl()
    t.record(seconds(500), probs(frames(2), s0=ON))
    t.record(0, probs(frames(2), s0=ON))  # earlier audio recorded later
    assert t.label_for(seconds(500), seconds(502)).speakers == ["S1"]
    assert t.label_for(0, seconds(2)).speakers == ["S1"]


def test_idle_remint_threshold_is_per_timeline_and_defaults_to_the_constant():
    assert dt.SLOT_IDLE_REMINT_SEC == 1200.0
    gap = 600  # between a 300 s and a 1200 s threshold
    for idle_remint_sec, expected in ((None, "S1"), (300, "S2")):
        t = DiarizationTimeline(capacity_sec=3600, idle_remint_sec=idle_remint_sec)
        t.set_slot_count(8)
        t.record(0, probs(frames(2), s0=ON))
        t.record(seconds(gap), probs(frames(2), s0=ON))
        assert t.label_for(seconds(gap), seconds(gap + 2)).speakers == [expected]


def test_effective_idle_remint_sec_is_the_one_default_rule():
    # ``dual`` writes this into the header; the timeline builds from it.
    assert dt.effective_idle_remint_sec(None) == dt.SLOT_IDLE_REMINT_SEC
    assert dt.effective_idle_remint_sec(300) == 300.0
    assert dt.effective_idle_remint_sec(0.5) == 0.5


def test_first_activity_and_remint_are_logged_with_the_slot_and_label():
    from loguru import logger

    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="INFO")
    try:
        t = DiarizationTimeline(capacity_sec=3600, idle_remint_sec=60)
        t.set_slot_count(8)
        t.record(0, probs(frames(2), s3=ON))
        t.record(seconds(120), probs(frames(2), s3=ON))
    finally:
        logger.remove(sink)
    text = "".join(lines)
    assert "model slot 3 first active -> S1" in text
    assert "model slot 3 re-minted S1 -> S2 after 118s idle" in text


def test_generations_are_pruned_with_ring_eviction():
    t = DiarizationTimeline(capacity_sec=20, idle_remint_sec=5)
    t.set_slot_count(8)
    for i in range(60):  # a new generation every 10 s, far beyond the ring
        t.record(seconds(i * 10), probs(frames(1), s0=ON))
    assert len(t._gens[0]) < 10
    last = seconds(59 * 10)
    assert t.label_for(last, last + seconds(1)).speakers == ["S60"]


def test_activity_weighted_average_ignores_silent_frames(tl):
    arr = np.concatenate([probs(frames(3)), probs(frames(1), s2=ON)])
    tl.record(0, arr)
    label = tl.label_for(0, seconds(4))
    assert label is not None and label.speakers == ["S1"]


def test_slot_overflow_returns_none_with_single_warning(warnings_log):
    t = DiarizationTimeline()
    t.set_slot_count(2)
    t.record(0, probs(frames(1), s0=ON))
    t.record(seconds(1), probs(frames(1), s5=ON))  # beyond num_speakers
    assert t.label_for(seconds(1), seconds(2)) is None
    assert t.label_for(seconds(1), seconds(2)) is None
    t.record(seconds(2), probs(frames(1), s6=ON))
    assert t.label_for(seconds(2), seconds(3)) is None
    assert len(warnings_log) == 1


def test_overflow_once_flag_is_per_instance(warnings_log):
    for _ in range(2):
        t = DiarizationTimeline()
        t.set_slot_count(2)
        t.record(0, probs(frames(1), s5=ON))
        assert t.label_for(0, seconds(1)) is None
    assert len(warnings_log) == 2


# ---------------------------------------------------------------------------
# Coverage: zero / partial / GAP
# ---------------------------------------------------------------------------


def test_zero_coverage_outside_history(tl):
    tl.record(0, probs(frames(1), s0=ON))
    assert tl.label_for(seconds(5), seconds(6)) is None


def test_gap_only_window_is_none(tl):
    tl.record(0, probs(frames(1), s0=ON))
    tl.record_gap(seconds(1), seconds(3))
    assert tl.label_for(seconds(1), seconds(3)) is None


def test_partial_coverage_threshold(tl):
    window = 10
    good = min(1.0, dt.MIN_COVERAGE_FRACTION + 0.05)
    tl.record(0, probs(frames(window * good), s0=ON))
    assert tl.label_for(0, seconds(window)) is not None

    t2 = DiarizationTimeline()
    t2.set_slot_count(8)
    bad = dt.MIN_COVERAGE_FRACTION / 2
    t2.record(0, probs(frames(window * bad), s0=ON))
    assert t2.label_for(0, seconds(window)) is None


def test_partial_coverage_with_gap_part(tl):
    window = 10
    bad = dt.MIN_COVERAGE_FRACTION / 2
    rec_frames = frames(window * bad)
    tl.record(0, probs(rec_frames, s0=ON))
    tl.record_gap(rec_frames * HOP, seconds(window))
    assert tl.label_for(0, seconds(window)) is None


# ---------------------------------------------------------------------------
# coverage_high_water
# ---------------------------------------------------------------------------


def test_high_water_advances_on_record_and_gap(tl):
    assert tl.coverage_high_water() == 0
    tl.record(0, probs(frames(1), s0=ON))
    assert tl.coverage_high_water() == seconds(1)
    tl.record(seconds(2), probs(frames(1), s0=ON))  # hole at [1s, 2s)
    assert tl.coverage_high_water() == seconds(1)
    tl.record_gap(seconds(1), seconds(2))  # GAP resolves the hole
    assert tl.coverage_high_water() == seconds(3)


def test_high_water_never_regresses_on_eviction(tl):
    cap = int(dt.MAX_TURN_SEC * (1 + dt.DECODE_TIMEOUT_RATIO) + dt.HOLD_SEC)
    last = 0
    pos = 0
    chunk = 100
    while pos < seconds(cap + dt.RING_HEADROOM_SEC + 3 * chunk):
        tl.record(pos, probs(frames(chunk), s0=ON))
        pos += seconds(chunk)
        hw = tl.coverage_high_water()
        assert hw >= last
        last = hw
    assert last == pos


# ---------------------------------------------------------------------------
# Ring capacity
# ---------------------------------------------------------------------------


def _fill(tl, total_sec, chunk=100):
    pos = 0
    remaining = total_sec
    while remaining > 0:
        c = min(chunk, remaining)
        tl.record(pos, probs(frames(c), s0=ON))
        pos += seconds(c)
        remaining -= c
    return pos


def test_ring_capacity_invariant(tl):
    cap = dt.MAX_TURN_SEC * (1 + dt.DECODE_TIMEOUT_RATIO) + dt.HOLD_SEC
    cap = int(np.ceil(cap + dt.RING_HEADROOM_SEC))
    _fill(tl, cap)
    label = tl.label_for(0, dt.MAX_TURN_SEC * SR)
    assert label is not None and label.speakers == ["S1"]


def test_ring_evicts_past_capacity(tl):
    cap = dt.MAX_TURN_SEC * (1 + dt.DECODE_TIMEOUT_RATIO) + dt.HOLD_SEC
    cap = int(np.ceil(cap + dt.RING_HEADROOM_SEC))
    _fill(tl, cap + int(dt.RING_HEADROOM_SEC) + 1)
    # The oldest second is gone: zero coverage there.
    assert tl.label_for(0, seconds(1)) is None
    # Recent history is intact.
    recent_end = seconds(cap)
    assert tl.label_for(recent_end - seconds(5), recent_end) is not None


# ---------------------------------------------------------------------------
# Listener / degraded / flushed
# ---------------------------------------------------------------------------


def test_progress_listener_fires_on_coverage_advance(tl):
    calls = []
    tl.add_progress_listener(lambda *a: calls.append(a))
    tl.record(0, probs(frames(1), s0=ON))
    n = len(calls)
    assert n >= 1
    tl.record_gap(seconds(1), seconds(2))
    assert len(calls) > n


def test_mark_degraded_idempotent_single_warning(tl, warnings_log):
    assert tl.is_degraded is False
    tl.mark_degraded()
    tl.mark_degraded(reason="stalled")
    tl.mark_degraded()
    assert tl.is_degraded is True
    assert len(warnings_log) == 1


def test_mark_flushed(tl):
    assert tl.is_flushed is False
    tl.mark_flushed()
    assert tl.is_flushed is True


# ---------------------------------------------------------------------------
# Thread safety
# ---------------------------------------------------------------------------


def test_concurrent_writer_and_readers(tl):
    n_chunks, chunk_sec = 200, 1
    barrier = threading.Barrier(3)
    errors = []
    done = threading.Event()

    def writer():
        try:
            barrier.wait(5)
            for i in range(n_chunks):
                tl.record(seconds(i * chunk_sec), probs(frames(chunk_sec), s0=ON))
        except Exception as e:  # pragma: no cover
            errors.append(e)
        finally:
            done.set()

    def reader():
        try:
            barrier.wait(5)
            while not done.is_set():
                hw = tl.coverage_high_water()
                if hw >= seconds(1):
                    # Fully recorded window must always label.
                    assert tl.label_for(0, seconds(1)) is not None
        except Exception as e:
            errors.append(e)

    threads = [
        threading.Thread(target=f, daemon=True) for f in (writer, reader, reader)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert not any(t.is_alive() for t in threads)
    assert errors == []
    assert tl.label_for(0, seconds(n_chunks)) is not None


def test_record_interleaved_into_in_progress_label_for(tl):
    """Deterministic: a `record` from another thread, issued while `label_for`
    is mid-iteration over the segment list, must not leak into that snapshot.

    The late write targets the queried window and would turn its label from
    S1 into an S1+S2 overlap; with the lock held across the snapshot the
    writer blocks until `label_for` has finished iterating. Impl-internal hook
    (`_segments`), so skipped if the timeline's storage changes shape."""
    if not isinstance(getattr(tl, "_segments", None), list):
        pytest.skip("timeline has no `_segments` list to interpose on")
    tl.record(0, probs(frames(2), s0=ON))  # [0, 2s): S1
    tl.record(seconds(4), probs(frames(1), s1=ON))  # [4s, 5s): maps slot 1 -> S2
    window = (0, seconds(4))
    before = tl.label_for(*window)
    assert before is not None and before.speakers == ["S1"] and not before.overlap

    mid_iter = threading.Event()
    write_done = threading.Event()

    class PausingList(list):
        """Index-based iteration that pauses after the first element so a
        concurrent insert (if the lock let one in) would be observed."""

        def __iter__(self):
            i = 0
            while i < len(self):
                yield self[i]
                if i == 0 and not mid_iter.is_set():
                    mid_iter.set()
                    # Give a write that is NOT blocked by the lock time to land.
                    write_done.wait(0.5)
                i += 1

    tl._segments = PausingList(tl._segments)

    def writer():
        mid_iter.wait(5)
        tl.record(seconds(2), probs(frames(2), s1=ON))  # [2s, 4s): S2
        write_done.set()

    result = {}
    wt = threading.Thread(target=writer, daemon=True)
    rt = threading.Thread(
        target=lambda: result.setdefault("l", tl.label_for(*window)), daemon=True
    )
    wt.start()
    rt.start()
    rt.join(5)
    wt.join(5)
    assert not rt.is_alive() and not wt.is_alive()
    assert mid_iter.is_set() and write_done.is_set()
    # The in-progress read saw the pre-write snapshot only...
    assert result["l"] == before
    # ...and the write really does change this window once it lands.
    after = tl.label_for(*window)
    assert after is not None and after.overlap and after.speakers == ["S1", "S2"]


# --- segmented_stt_orders_spans: the stamping-soundness probe ------------------


def test_segmented_stt_orders_spans_true_for_the_locked_pipecat():
    """The locked pipecat hands segments to ``run_stt`` in VAD-stop order
    (inline up to 1.8, one in-order queue task from 1.9)."""
    assert dt.segmented_stt_orders_spans() is True


# The pipecat 1.9-1.12 shape, verbatim in the parts the probe inspects.
def _init_fifo(self, **kwargs):  # pragma: no cover - never run
    self._segment_queue: asyncio.Queue[bytes | None] = asyncio.Queue()
    self._segment_task: asyncio.Task | None = None


async def _start_one_task(self, frame):  # pragma: no cover - never run
    self._segment_task = self.create_task(self._segment_task_handler())


async def _ordered_task_handler(self):  # pragma: no cover - never run
    running = True
    while running:
        audio = await self._segment_queue.get()
        running = audio is not None
        if audio:
            try:
                await self.process_generator(self.run_stt(audio))
            except Exception as e:
                await self.push_error(f"{self}: transcription failed: {e}", exception=e)


async def _stop_puts_one_segment(self, frame):  # pragma: no cover - never run
    self._user_speaking = False
    if not self.is_usable:
        self._audio_buffer.clear()
        return
    audio = bytes(self._audio_buffer)
    self._audio_buffer.clear()
    await self._segment_queue.put(audio)


def _patch_queued_shape(
    monkeypatch,
    task_handler=_ordered_task_handler,
    *,
    init=_init_fifo,
    start=None,
    stop_handler=_stop_puts_one_segment,
):
    from pipecat.services.stt_service import SegmentedSTTService

    monkeypatch.setattr(
        SegmentedSTTService, "_handle_user_stopped_speaking", stop_handler
    )
    monkeypatch.setattr(
        SegmentedSTTService, "_segment_task_handler", task_handler, raising=False
    )
    monkeypatch.setattr(SegmentedSTTService, "__init__", init)
    monkeypatch.setattr(SegmentedSTTService, "start", start or _start_one_task)
    # A 1.9-1.12 class has no ``_push_segment_frames``; on pipecat 1.17+ the
    # real one would be a second ``run_stt`` site (``_patch_helper_shape``
    # puts its stand-in back).
    monkeypatch.setattr(
        SegmentedSTTService, "_push_segment_frames", None, raising=False
    )


def test_segmented_stt_orders_spans_true_for_pipecat_1_9_queue_shape(monkeypatch):
    """pipecat >= 1.9 enqueues the segment and ONE task takes segments off the
    queue and awaits ``run_stt`` for each in turn: still VAD-stop order."""
    _patch_queued_shape(monkeypatch)
    assert dt.segmented_stt_orders_spans() is True


# The pipecat 1.17 shape: segments are ``(audio, number)`` tuples and the reader
# hands the audio to ``_push_segment_frames``, the one ``run_stt`` site.
async def _reader_via_helper(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:
            audio, self._transcribing_segment = segment
            try:
                await self._push_segment_frames(audio)
            except Exception as e:
                await self.push_error(f"{self}: transcription failed: {e}", exception=e)


async def _helper_sound(self, audio):  # pragma: no cover - never run
    """Transcribe one segment."""
    held = None
    async for frame in self.run_stt(audio):
        if not frame:
            continue
        held = frame
    if held is not None:
        await self.push_frame(held)


async def _stop_puts_numbered_segment(self, frame):  # pragma: no cover - never run
    segment = self._speech_buffer.stop()
    if not self.is_usable:
        return
    audio = bytes(segment)
    await self._segment_queue.put((audio, self._segment_count))


def _patch_helper_shape(
    monkeypatch, reader=_reader_via_helper, helper=_helper_sound, **kwargs
):
    from pipecat.services.stt_service import SegmentedSTTService

    kwargs.setdefault("stop_handler", _stop_puts_numbered_segment)
    _patch_queued_shape(monkeypatch, reader, **kwargs)
    monkeypatch.setattr(
        SegmentedSTTService, "_push_segment_frames", helper, raising=False
    )


def test_segmented_stt_orders_spans_true_for_pipecat_1_17_helper_shape(monkeypatch):
    """Regression: pipecat 1.17 moved ``run_stt`` out of the reader loop into
    ``_push_segment_frames`` and queues ``(audio, number)`` tuples, and the probe
    (which wanted ``run_stt`` inside the reader) refused it, so diarization
    would not start. The order guarantee is unchanged: one task, one FIFO."""
    _patch_helper_shape(monkeypatch)
    assert dt.segmented_stt_orders_spans() is True


async def _helper_conditional(self, audio):  # pragma: no cover - never run
    if self._muted:
        return
    async for frame in self.run_stt(audio):
        await self.push_frame(frame)


async def _helper_returns_before_run_stt(self, audio):  # pragma: no cover - never run
    if not audio:
        return
    async for frame in self.run_stt(audio):
        await self.push_frame(frame)


async def _helper_run_stt_under_if(self, audio):  # pragma: no cover - never run
    if audio:
        async for frame in self.run_stt(audio):
            await self.push_frame(frame)


async def _helper_two_run_stt_sites(self, audio):  # pragma: no cover - never run
    async for frame in self.run_stt(audio):
        await self.push_frame(frame)
    async for frame in self.run_stt(audio):
        await self.push_frame(frame)


async def _helper_other_audio(self, audio):  # pragma: no cover - never run
    async for frame in self.run_stt(b"x"):
        await self.push_frame(frame)


async def _helper_run_stt_not_iterated(self, audio):  # pragma: no cover - never run
    self.run_stt(audio)


@pytest.mark.parametrize(
    "helper",
    [
        _helper_conditional,
        _helper_returns_before_run_stt,
        _helper_run_stt_under_if,
        _helper_two_run_stt_sites,
        _helper_other_audio,
        _helper_run_stt_not_iterated,
    ],
    ids=[
        "guarded-by-early-return",
        "return-before-run_stt",
        "run_stt-under-if",
        "two-run_stt-sites",
        "not-the-segment",
        "run_stt-not-iterated",
    ],
)
def test_segmented_stt_orders_spans_false_unless_the_helper_runs_stt_once(
    monkeypatch, helper
):
    """The helper must iterate ``run_stt(<its segment>)`` once, unconditionally:
    a helper that can skip or repeat it strands or mis-pairs the STT's span."""
    _patch_helper_shape(monkeypatch, helper=helper)
    assert dt.segmented_stt_orders_spans() is False


# Each defective reader below is the sound one (``_reader_via_helper``: unpack,
# then ``try`` with the hand-off first and an inert handler) changed in ONE
# place, so it is refused for the defect it is named for and not because it
# lacks the sound ``try`` shape.
async def _reader_skips_helper(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment and self._muted is False:
            audio, self._transcribing_segment = segment
            try:
                await self._push_segment_frames(audio)
            except Exception as e:
                await self.push_error(f"{self}: transcription failed: {e}", exception=e)


async def _reader_unpacks_twice(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:
            audio, self._transcribing_segment = segment
            audio, self._other = (b"x", 0)
            try:
                await self._push_segment_frames(audio)
            except Exception as e:
                await self.push_error(f"{self}: transcription failed: {e}", exception=e)


async def _reader_hands_over_other_audio(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:
            audio, self._transcribing_segment = segment
            try:
                await self._push_segment_frames(b"x")
            except Exception as e:
                await self.push_error(f"{self}: transcription failed: {e}", exception=e)


async def _reader_calls_helper_and_run_stt(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:
            audio, self._transcribing_segment = segment
            try:
                await self._push_segment_frames(audio)
            except Exception as e:
                await self.push_error(f"{self}: transcription failed: {e}", exception=e)
            await self.process_generator(self.run_stt(audio))


async def _reader_returns_inside_loop(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:
            audio, self._transcribing_segment = segment
            try:
                await self._push_segment_frames(audio)
            except Exception as e:
                await self.push_error(f"{self}: transcription failed: {e}", exception=e)
            return


async def _reader_continues_before_helper(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:
            audio, self._transcribing_segment = segment
            try:
                if self._muted:
                    continue
                await self._push_segment_frames(audio)
            except Exception as e:
                await self.push_error(f"{self}: transcription failed: {e}", exception=e)


async def _reader_references_helper_twice(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:
            audio, self._transcribing_segment = segment
            try:
                await self._push_segment_frames(audio)
            except Exception as e:
                await self.push_error(f"{self}: transcription failed: {e}", exception=e)
            self._loop.call_soon(self._push_segment_frames, b"x")


@pytest.mark.parametrize(
    "reader",
    [
        _reader_skips_helper,
        _reader_unpacks_twice,
        _reader_hands_over_other_audio,
        _reader_calls_helper_and_run_stt,
        _reader_returns_inside_loop,
        _reader_continues_before_helper,
        _reader_references_helper_twice,
    ],
    ids=[
        "extra-condition",
        "unpacked-twice",
        "not-the-segment",
        "helper-and-run_stt",
        "return-in-loop",
        "continue-before-hand-off",
        "helper-referenced-twice",
    ],
)
def test_segmented_stt_orders_spans_false_unless_the_reader_hands_each_segment_on(
    monkeypatch, reader
):
    _patch_helper_shape(monkeypatch, reader=reader)
    assert dt.segmented_stt_orders_spans() is False


async def _stop_calls_helper(self, frame):  # pragma: no cover - never run
    await self._segment_queue.put((b"a", 1))
    await self._push_segment_frames(b"a")


def test_segmented_stt_orders_spans_false_when_another_method_calls_the_helper(
    monkeypatch,
):
    """A second caller of ``_push_segment_frames`` (here the VAD-stop handler)
    would transcribe a segment outside the one in-order task."""
    _patch_helper_shape(monkeypatch, stop_handler=_stop_calls_helper)
    assert dt.segmented_stt_orders_spans() is False


async def _stop_also_calls_run_stt(self, frame):  # pragma: no cover - never run
    await self._segment_queue.put((b"a", 1))
    await self.process_generator(self.run_stt(b"a"))


def test_segmented_stt_orders_spans_false_when_another_method_calls_run_stt(
    monkeypatch,
):
    """The helper must be the class's ONLY ``run_stt`` site: a second one (here
    the VAD-stop handler) transcribes a segment outside the one in-order task."""
    _patch_helper_shape(monkeypatch, stop_handler=_stop_also_calls_run_stt)
    assert dt.segmented_stt_orders_spans() is False


def test_segmented_stt_orders_spans_false_when_the_helper_is_missing(monkeypatch):
    """A reader that names a helper the class does not define is not provable."""
    _patch_helper_shape(monkeypatch)
    from pipecat.services.stt_service import SegmentedSTTService

    monkeypatch.setattr(
        SegmentedSTTService, "_push_segment_frames", None, raising=False
    )
    assert dt.segmented_stt_orders_spans() is False


def _init_lifo(self, **kwargs):  # pragma: no cover - never run
    self._segment_queue = asyncio.LifoQueue()


def _init_priority(self, **kwargs):  # pragma: no cover - never run
    self._segment_queue = asyncio.PriorityQueue()


def _init_unrecognised(self, **kwargs):  # pragma: no cover - never run
    self._segment_queue = self._make_segment_queue()


def _init_bounded(self, **kwargs):  # pragma: no cover - never run
    self._segment_queue = asyncio.Queue(maxsize=4)


def _init_twice(self, **kwargs):  # pragma: no cover - never run
    self._segment_queue = asyncio.Queue()
    self._segment_queue = asyncio.LifoQueue()


@pytest.mark.parametrize(
    "init",
    [_init_lifo, _init_priority, _init_unrecognised, _init_bounded, _init_twice],
    ids=["lifo", "priority", "unrecognised", "bounded-kwargs", "reassigned"],
)
def test_segmented_stt_orders_spans_false_unless_the_queue_is_a_plain_fifo(
    monkeypatch, init
):
    """Regression: the probe read only the put/get/run_stt method bodies, so a
    LIFO / priority queue behind the same ``put``/``get`` calls passed and a
    span could be popped by another segment's ``run_stt``. Anything but one
    plain ``asyncio.Queue()`` construction is unrecognised and fails closed."""
    _patch_queued_shape(monkeypatch, init=init)
    assert dt.segmented_stt_orders_spans() is False


async def _start_two_tasks(self, frame):  # pragma: no cover - never run
    self._segment_task = self.create_task(self._segment_task_handler())
    self._extra_task = self.create_task(self._segment_task_handler())


async def _start_in_a_loop(self, frame):  # pragma: no cover - never run
    for _ in range(2):
        self._segment_task = self.create_task(self._segment_task_handler())


async def _start_without_the_task(self, frame):  # pragma: no cover - never run
    pass


@pytest.mark.parametrize(
    "start",
    [_start_two_tasks, _start_in_a_loop, _start_without_the_task],
    ids=["two-tasks", "loop", "no-task"],
)
def test_segmented_stt_orders_spans_false_unless_start_creates_one_consumer(
    monkeypatch, start
):
    """Regression: two consumers draining one FIFO can still finish out of
    order; the probe never looked at how many handler tasks ``start`` makes."""
    _patch_queued_shape(monkeypatch, start=start)
    assert dt.segmented_stt_orders_spans() is False


def test_segmented_stt_orders_spans_false_with_a_second_queue_consumer(monkeypatch):
    """Another method also taking segments off the queue is a second consumer."""
    from pipecat.services.stt_service import SegmentedSTTService

    _patch_queued_shape(monkeypatch)

    async def _steal(self):  # pragma: no cover - never run
        await self._segment_queue.get()

    monkeypatch.setattr(SegmentedSTTService, "_steal", _steal, raising=False)
    assert dt.segmented_stt_orders_spans() is False


def test_segmented_stt_orders_spans_false_when_segments_run_concurrently(monkeypatch):
    """A queue drained by tasks spawned per segment can finish out of order, so
    a span could be popped by another segment's ``run_stt``."""

    async def _segment_task_handler(self):  # pragma: no cover - never run
        audio = await self._segment_queue.get()
        self.create_task(self.run_stt(audio))

    _patch_queued_shape(monkeypatch, _segment_task_handler)
    assert dt.segmented_stt_orders_spans() is False


async def _handler_one_shot(self):  # pragma: no cover - never run
    audio = await self._segment_queue.get()
    await self.process_generator(self.run_stt(audio))


async def _handler_run_stt_outside_loop(self):  # pragma: no cover - never run
    running = True
    audio = None
    while running:
        audio = await self._segment_queue.get()
        running = audio is not None
    await self.process_generator(self.run_stt(audio))


async def _handler_two_run_stt_sites(self):  # pragma: no cover - never run
    running = True
    while running:
        audio = await self._segment_queue.get()
        running = audio is not None
        if audio:
            await self.process_generator(self.run_stt(audio))
            await self.process_generator(self.run_stt(audio))


async def _handler_returns_inside_loop(self):  # pragma: no cover - never run
    while True:
        audio = await self._segment_queue.get()
        await self.process_generator(self.run_stt(audio))
        return


async def _handler_breaks_inside_loop(self):  # pragma: no cover - never run
    running = True
    while running:
        audio = await self._segment_queue.get()
        running = audio is not None
        if audio:
            await self.process_generator(self.run_stt(audio))
        break


async def _handler_stops_on_a_non_sentinel(self):  # pragma: no cover - never run
    running = True
    while running:
        audio = await self._segment_queue.get()
        running = len(self._segment_queue._queue) > 0
        if audio:
            await self.process_generator(self.run_stt(audio))


async def _handler_other_condition(self):  # pragma: no cover - never run
    running = True
    while running:
        audio = await self._segment_queue.get()
        running = audio is not None
        if audio and self._muted is False:
            await self.process_generator(self.run_stt(audio))


async def _handler_continues_before_run_stt(self):  # pragma: no cover - never run
    running = True
    while running:
        audio = await self._segment_queue.get()
        running = audio is not None
        if self._muted:
            continue
        if audio:
            await self.process_generator(self.run_stt(audio))


async def _handler_continues_inside_if(self):  # pragma: no cover - never run
    running = True
    while running:
        audio = await self._segment_queue.get()
        running = audio is not None
        if audio:
            if self._muted:
                continue
            await self.process_generator(self.run_stt(audio))


async def _handler_run_stt_not_awaited(self):  # pragma: no cover - never run
    running = True
    while running:
        audio = await self._segment_queue.get()
        running = audio is not None
        if audio:
            self.process_generator(self.run_stt(audio))


@pytest.mark.parametrize(
    "task_handler",
    [
        _handler_one_shot,
        _handler_run_stt_outside_loop,
        _handler_two_run_stt_sites,
        _handler_returns_inside_loop,
        _handler_breaks_inside_loop,
        _handler_stops_on_a_non_sentinel,
        _handler_other_condition,
        _handler_run_stt_not_awaited,
        _handler_continues_before_run_stt,
        _handler_continues_inside_if,
    ],
    ids=[
        "one-shot",
        "run_stt-outside-loop",
        "two-run_stt-sites",
        "return-in-loop",
        "break-in-loop",
        "loop-ends-without-sentinel",
        "extra-run_stt-condition",
        "run_stt-not-awaited",
        "continue-before-run_stt",
        "continue-inside-if",
    ],
)
def test_segmented_stt_orders_spans_false_unless_the_reader_drains_one_for_one(
    monkeypatch, task_handler
):
    """Regression: the probe checked for one ``get`` and one awaited
    ``run_stt`` but never for a loop, so a handler that transcribes ONE segment
    and returns (or skips/duplicates ``run_stt``) passed - later segments and
    their spans then stay queued or pop the wrong span. The reader must be one
    loop, ended only by the ``None`` sentinel, awaiting exactly one ``run_stt``
    per real segment."""
    _patch_queued_shape(monkeypatch, task_handler)
    assert dt.segmented_stt_orders_spans() is False


async def _stop_puts_twice(self, frame):  # pragma: no cover - never run
    await self._segment_queue.put(b"a")
    await self._segment_queue.put(b"b")


async def _stop_puts_conditionally(self, frame):  # pragma: no cover - never run
    if self._audio_buffer:
        await self._segment_queue.put(bytes(self._audio_buffer))


async def _stop_drops_on_another_condition(self, frame):  # pragma: no cover
    if len(self._audio_buffer) < 320:
        return
    await self._segment_queue.put(bytes(self._audio_buffer))


async def _stop_puts_none(self, frame):  # pragma: no cover - never run
    await self._segment_queue.put(None)


@pytest.mark.parametrize(
    "stop_handler",
    [
        _stop_puts_twice,
        _stop_puts_conditionally,
        _stop_drops_on_another_condition,
        _stop_puts_none,
    ],
    ids=["two-puts", "conditional-put", "unmirrored-drop", "puts-sentinel"],
)
def test_segmented_stt_orders_spans_false_unless_each_stop_puts_one_segment(
    monkeypatch, stop_handler
):
    """Regression: the STT appends one span per VAD-stop (skipping only when
    ``is_usable`` is false, mirroring pipecat), so the stop handler must put
    exactly one segment, unconditionally once past that guard; anything else
    strands a span or pairs it with another segment."""
    _patch_queued_shape(monkeypatch, stop_handler=stop_handler)
    assert dt.segmented_stt_orders_spans() is False


async def _stop_with_empty_guard(self, frame):  # pragma: no cover - never run
    segment = self._speech_buffer.stop()
    if not segment:
        self._segment_count -= 1
        return
    if not self.is_usable:
        return
    await self._segment_queue.put((segment, self._segment_count))


async def _stop_empty_guard_after_put(self, frame):  # pragma: no cover
    segment = self._speech_buffer.stop()
    await self._segment_queue.put((segment, self._segment_count))
    if not segment:
        self._segment_count -= 1
        return


async def _stop_empty_guard_without_decrement(self, frame):  # pragma: no cover
    segment = self._speech_buffer.stop()
    if not segment:
        return
    await self._segment_queue.put((segment, self._segment_count))


async def _stop_empty_guard_extra_work(self, frame):  # pragma: no cover
    segment = self._speech_buffer.stop()
    if not segment:
        self._segment_count -= 1
        await self.something_else()
        return
    await self._segment_queue.put((segment, self._segment_count))


async def _stop_guard_tests_unrelated_name(self, frame):  # pragma: no cover
    segment = self._speech_buffer.stop()
    if not self.flag:
        self._segment_count -= 1
        return
    await self._segment_queue.put((segment, self._segment_count))


def test_segmented_stt_orders_spans_true_for_pipecat_1_18_empty_segment_guard(
    monkeypatch,
):
    """pipecat 1.18 returns early, after decrementing the count, when a stop
    kept no audio. The STT undoes that stop's span itself, so the guard in
    exactly that shape is sound."""
    _patch_queued_shape(monkeypatch, stop_handler=_stop_with_empty_guard)
    assert dt.segmented_stt_orders_spans() is True


@pytest.mark.parametrize(
    "stop_handler",
    [
        _stop_empty_guard_after_put,
        _stop_empty_guard_without_decrement,
        _stop_empty_guard_extra_work,
        _stop_guard_tests_unrelated_name,
    ],
    ids=["after-put", "no-decrement", "extra-work", "unrelated-test"],
)
def test_segmented_stt_orders_spans_false_for_a_looser_empty_segment_guard(
    monkeypatch, stop_handler
):
    """The STT recognises the drop by the count decrement, so only the exact
    ``if not segment: self._segment_count -= 1; return`` before the put counts."""
    _patch_queued_shape(monkeypatch, stop_handler=stop_handler)
    assert dt.segmented_stt_orders_spans() is False


def test_segmented_stt_orders_spans_false_with_a_second_segment_producer(
    monkeypatch,
):
    """Only the VAD-stop handler may put a segment; any other put must be the
    ``None`` finish sentinel (pipecat's ``stop``)."""
    from pipecat.services.stt_service import SegmentedSTTService

    _patch_queued_shape(monkeypatch)

    async def _finish(self):  # pragma: no cover - never run
        await self._segment_queue.put(None)

    async def _flush_early(self):  # pragma: no cover - never run
        await self._segment_queue.put(bytes(self._audio_buffer))

    monkeypatch.setattr(SegmentedSTTService, "_finish", _finish, raising=False)
    assert dt.segmented_stt_orders_spans() is True
    monkeypatch.setattr(
        SegmentedSTTService, "_flush_early", _flush_early, raising=False
    )
    assert dt.segmented_stt_orders_spans() is False


def test_segmented_stt_orders_spans_false_with_two_inline_run_stt_sites(monkeypatch):
    """The inline (<= 1.8) shape must also await ``run_stt`` once per stop."""
    from pipecat.services.stt_service import SegmentedSTTService

    if "_segment_task_handler" in vars(SegmentedSTTService):
        pytest.skip("locked pipecat is not the inline shape")

    async def _handle_user_stopped_speaking(self, frame):  # pragma: no cover
        await self.process_generator(self.run_stt(b"a"))
        await self.process_generator(self.run_stt(b"b"))

    monkeypatch.setattr(
        SegmentedSTTService,
        "_handle_user_stopped_speaking",
        _handle_user_stopped_speaking,
    )
    assert dt.segmented_stt_orders_spans() is False


def test_segmented_stt_orders_spans_false_for_an_unrecognised_shape(monkeypatch):
    """Neither inline nor the queue-and-one-task shape (e.g. a handler that
    hands the segment to some other mechanism)."""
    from pipecat.services.stt_service import SegmentedSTTService

    async def _handle_user_stopped_speaking(self, frame):
        self.schedule_somewhere_else(frame)

    monkeypatch.setattr(
        SegmentedSTTService,
        "_handle_user_stopped_speaking",
        _handle_user_stopped_speaking,
    )
    assert dt.segmented_stt_orders_spans() is False


def test_segmented_stt_orders_spans_fails_closed_without_source(monkeypatch):
    import inspect

    def _no_source(obj):
        raise OSError("source not available")

    monkeypatch.setattr(inspect, "getsource", _no_source)
    assert dt.segmented_stt_orders_spans() is False


# --- the inline (pipecat <= 1.8) shape must run run_stt on EVERY stop ---------
#
# These force the inline branch (no ``_segment_task_handler``) so they hold
# whichever pipecat the checkout locks; the real 1.3.0 handler is mirrored by
# ``_inline_sound``.


async def _inline_sound(self, frame):  # pragma: no cover - source is parsed
    self._user_speaking = False
    content = bytes(self._audio_buffer)
    self._audio_buffer.clear()
    await self.process_generator(self.run_stt(content))


async def _inline_with_usable_guard(self, frame):  # pragma: no cover
    if not self.is_usable:
        return
    await self.process_generator(self.run_stt(b"x"))


async def _inline_early_return(self, frame):  # pragma: no cover
    if not self._audio_buffer:
        return
    await self.process_generator(self.run_stt(bytes(self._audio_buffer)))


async def _inline_conditional(self, frame):  # pragma: no cover
    if self._user_speaking:
        await self.process_generator(self.run_stt(b"x"))


async def _inline_swallowing_try(self, frame):  # pragma: no cover
    try:
        await self.process_generator(self.run_stt(b"x"))
    except Exception:
        return


async def _inline_in_loop(self, frame):  # pragma: no cover
    for chunk in (b"a",):
        await self.process_generator(self.run_stt(chunk))


async def _inline_raising(self, frame):  # pragma: no cover
    if not self._audio_buffer:
        raise RuntimeError("no audio")
    await self.process_generator(self.run_stt(b"x"))


def _force_inline_shape(monkeypatch, handler):
    from pipecat.services.stt_service import SegmentedSTTService

    monkeypatch.setattr(
        SegmentedSTTService, "_segment_task_handler", None, raising=False
    )
    monkeypatch.setattr(SegmentedSTTService, "_handle_user_stopped_speaking", handler)


@pytest.mark.parametrize("handler", [_inline_sound, _inline_with_usable_guard])
def test_inline_shape_accepted_when_run_stt_is_unconditional(monkeypatch, handler):
    _force_inline_shape(monkeypatch, handler)
    assert dt.segmented_stt_orders_spans() is True


@pytest.mark.parametrize(
    "handler",
    [
        _inline_early_return,
        _inline_conditional,
        _inline_swallowing_try,
        _inline_in_loop,
        _inline_raising,
    ],
)
def test_inline_shape_refused_when_run_stt_can_be_skipped(monkeypatch, handler):
    """A handler that may skip ``run_stt`` strands the STT's span for that stop and
    shifts every later segment onto the wrong span - the exact failure the
    probe exists to refuse (the queue shape already enforces this)."""
    _force_inline_shape(monkeypatch, handler)
    assert dt.segmented_stt_orders_spans() is False


# --- the whole reader x helper x class-site state space ------------------------
#
# Each cell is one pipecat-1.17-shaped (or 1.9-1.12-shaped) class differing from
# the sound shape in ONE place. True cells are sound readers/helpers the probe
# must not refuse because of a nested function or loop; False cells can skip,
# repeat or swap a segment on its way to ``run_stt``, which pairs a later
# transcript with another segment's span.


async def _r_inner_loop_continue(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:
            audio, self._transcribing_segment = segment
            try:
                await self._push_segment_frames(audio)
                for observer in self._observers:
                    if observer is None:
                        continue
                    observer()
            except Exception as e:
                await self.push_error(f"{self}: transcription failed: {e}", exception=e)


async def _r_local_def_after_hand_off(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:
            audio, self._transcribing_segment = segment
            try:
                await self._push_segment_frames(audio)
            except Exception as e:
                await self.push_error(f"{self}: transcription failed: {e}", exception=e)

            def _done(result):
                return result

            self._on_done = _done


async def _r_unpack_after_hand_off(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:
            try:
                await self._push_segment_frames(audio)  # noqa: F821
            except Exception as e:
                await self.push_error(f"{self}: transcription failed: {e}", exception=e)
            audio, self._transcribing_segment = segment


async def _r_unpack_guarded_hand_off_unguarded(self):  # pragma: no cover
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:
            audio, self._transcribing_segment = segment
        try:
            await self._push_segment_frames(audio)
        except Exception as e:
            await self.push_error(f"{self}: transcription failed: {e}", exception=e)


async def _r_unpack_in_nested_def(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:

            def _unpack():
                audio, self._transcribing_segment = segment

            try:
                await self._push_segment_frames(audio)  # noqa: F821
            except Exception as e:
                await self.push_error(f"{self}: transcription failed: {e}", exception=e)


async def _r_check_before_hand_off(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:
            audio, self._transcribing_segment = segment
            try:
                await self._wait_ready()
                await self._push_segment_frames(audio)
            except Exception as e:
                await self.push_error(f"{self}: transcription failed: {e}", exception=e)


async def _r_tail_runs_helper_again(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:
            audio, self._transcribing_segment = segment
            try:
                await self._push_segment_frames(audio)
            except Exception:
                await self._push_segment_frames(audio)


async def _r_continue_in_inner_loop_else(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:
            audio, self._transcribing_segment = segment
            try:
                await self._push_segment_frames(audio)
            except Exception as e:
                for _ in (e,):
                    pass
                else:
                    continue


async def _r_tail_rebinds_flag(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:
            audio, self._transcribing_segment = segment
            try:
                await self._push_segment_frames(audio)
            except Exception:
                running = False


async def _r_nested_def_rebinds_flag(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:
            audio, self._transcribing_segment = segment
            try:
                await self._push_segment_frames(audio)
            except Exception:

                def _stop():
                    nonlocal running
                    running = False

                self._stop = _stop


async def _r_handler_raises(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:
            audio, self._transcribing_segment = segment
            try:
                await self._push_segment_frames(audio)
            except Exception:
                raise


async def _r_try_finally(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:
            audio, self._transcribing_segment = segment
            try:
                await self._push_segment_frames(audio)
            except Exception:
                pass
            finally:
                self._done()


async def _r_hands_on_the_tuple(self):  # pragma: no cover - never run
    running = True
    while running:
        segment = await self._segment_queue.get()
        running = segment is not None
        if segment:
            audio, self._transcribing_segment = segment
            try:
                await self._push_segment_frames(segment)
            except Exception:
                pass


@pytest.mark.parametrize(
    ("reader", "expected"),
    [
        (_reader_via_helper, True),
        (_r_inner_loop_continue, True),
        (_r_local_def_after_hand_off, True),
        (_r_unpack_after_hand_off, False),
        (_r_unpack_guarded_hand_off_unguarded, False),
        (_r_unpack_in_nested_def, False),
        (_r_check_before_hand_off, False),
        (_r_tail_runs_helper_again, False),
        (_r_continue_in_inner_loop_else, False),
        (_r_tail_rebinds_flag, False),
        (_r_nested_def_rebinds_flag, False),
        (_r_handler_raises, False),
        (_r_try_finally, False),
        (_r_hands_on_the_tuple, False),
    ],
    ids=[
        "sound",
        "inner-loop-continue",
        "local-def-after-hand-off",
        "unpack-after-hand-off",
        "unpack-guarded-hand-off-not",
        "unpack-in-nested-def",
        "await-before-hand-off-in-try",
        "handler-runs-helper-again",
        "continue-in-inner-loop-else",
        "handler-rebinds-flag",
        "nested-def-nonlocal-flag",
        "handler-raises",
        "try-finally",
        "hands-on-the-tuple",
    ],
)
def test_reader_state_space(monkeypatch, reader, expected):
    """Regression: the reader check matched statements found anywhere in a
    walk, so an unpack after the hand-off, a caught check before it, or a
    nested function's ``return`` / an inner loop's ``continue`` swung the
    verdict. Now the loop body has one exact shape and everything else in it
    must be inert in the reader's own frame."""
    _patch_helper_shape(monkeypatch, reader=reader)
    assert dt.segmented_stt_orders_spans() is expected


async def _h_local_predicate(self, audio):  # pragma: no cover - never run
    """Transcribe one segment."""

    def _keep(frame):
        return frame is not None

    held: object | None = None
    async for frame in self.run_stt(audio):
        if _keep(frame):
            held = frame
    if held is not None:
        await self.push_frame(held)


async def _h_retries_itself(self, audio):  # pragma: no cover - never run
    async for frame in self.run_stt(audio):
        await self.push_frame(frame)
    if self._retry:
        await self._push_segment_frames(audio)


async def _h_swaps_audio(self, audio):  # pragma: no cover - never run
    previous = self._previous
    self._previous = audio
    audio = previous
    async for frame in self.run_stt(audio):
        await self.push_frame(frame)


async def _h_rebinds_audio_in_loop(self, audio):  # pragma: no cover - never run
    async for frame in self.run_stt(audio):
        for audio in (frame,):  # noqa: B020
            await self.push_frame(audio)


async def _h_awaits_before_run_stt(self, audio):  # pragma: no cover - never run
    await self._wait_ready()
    async for frame in self.run_stt(audio):
        await self.push_frame(frame)


async def _h_call_before_run_stt(self, audio):  # pragma: no cover - never run
    held = self._initial()
    async for frame in self.run_stt(audio):
        held = frame
    await self.push_frame(held)


async def _h_decorated_local_def(self, audio):  # pragma: no cover - never run
    @self._register
    def _keep(frame):
        return frame

    async for frame in self.run_stt(audio):
        await self.push_frame(_keep(frame))


async def _h_run_stt_handed_out(self, audio):  # pragma: no cover - never run
    self._later = self.run_stt
    async for frame in self.run_stt(audio):
        await self.push_frame(frame)


@pytest.mark.parametrize(
    ("helper", "expected"),
    [
        (_helper_sound, True),
        (_h_local_predicate, True),
        (_h_retries_itself, False),
        (_h_swaps_audio, False),
        (_h_rebinds_audio_in_loop, False),
        (_h_awaits_before_run_stt, False),
        (_h_call_before_run_stt, False),
        (_h_decorated_local_def, False),
        (_h_run_stt_handed_out, False),
    ],
    ids=[
        "sound",
        "local-predicate-return",
        "calls-itself",
        "swaps-audio",
        "rebinds-audio-in-loop",
        "await-before-run_stt",
        "call-before-run_stt",
        "decorated-local-def",
        "run_stt-handed-out",
    ],
)
def test_helper_state_space(monkeypatch, helper, expected):
    """Regression: the helper check excluded the helper from its own caller
    scan, ignored writes to its audio parameter and counted a local
    predicate's ``return`` as its own, so a retry or a swapped segment passed
    and a sound helper was refused."""
    _patch_helper_shape(monkeypatch, helper=helper)
    assert dt.segmented_stt_orders_spans() is expected


async def _stop_refers_to_run_stt(self, frame):  # pragma: no cover - never run
    self._later = self.run_stt
    await self._segment_queue.put(b"a")


async def _stop_refers_to_the_helper(self, frame):  # pragma: no cover - never run
    self._later = self._push_segment_frames
    await self._segment_queue.put(b"a")


async def _stop_getattr_run_stt(self, frame):  # pragma: no cover - never run
    self._later = getattr(self, "run_stt")  # noqa: B009
    await self._segment_queue.put(b"a")


@pytest.mark.parametrize(
    ("shape", "stop_handler", "expected"),
    [
        ("1.9", _stop_puts_one_segment, True),
        ("1.9", _stop_also_calls_run_stt, False),
        ("1.9", _stop_refers_to_run_stt, False),
        ("1.9", _stop_refers_to_the_helper, False),
        ("1.9", _stop_getattr_run_stt, False),
        ("1.17", _stop_puts_numbered_segment, True),
        ("1.17", _stop_also_calls_run_stt, False),
        ("1.17", _stop_refers_to_run_stt, False),
        ("1.17", _stop_calls_helper, False),
        ("1.17", _stop_getattr_run_stt, False),
    ],
    ids=[
        "1.9-sound",
        "1.9-second-run_stt-call",
        "1.9-run_stt-handed-out",
        "1.9-helper-referenced",
        "1.9-run_stt-by-name",
        "1.17-sound",
        "1.17-second-run_stt-call",
        "1.17-run_stt-handed-out",
        "1.17-second-helper-caller",
        "1.17-run_stt-by-name",
    ],
)
def test_one_run_stt_site_for_both_reader_shapes(
    monkeypatch, shape, stop_handler, expected
):
    """Regression: only the 1.17 helper branch required the class's one
    ``run_stt`` site, so a 1.9-1.12 class whose stop handler also ran
    ``run_stt`` passed. The class-wide site scan now covers both shapes."""
    if shape == "1.9":
        _patch_queued_shape(monkeypatch, stop_handler=stop_handler)
    else:
        _patch_helper_shape(monkeypatch, stop_handler=stop_handler)
    assert dt.segmented_stt_orders_spans() is expected


def test_label_for_reason_survives_a_recording_with_no_slot_columns():
    # ``record`` accepts any 2-D array; a reason must not raise where
    # ``label_for`` used to return ``None``.
    t = DiarizationTimeline()
    t.set_slot_count(2)
    t.record(0, np.zeros((100, 0), dtype=np.float32))
    label, why = t.label_for_reason(0, seconds(1))
    assert label is None and why.startswith("no_active_frames")
    assert "peak=0.00" in why


# --- segmented_stt_orders_spans(cls): the per-class rule -----------------------


class _Ordered(SegmentSpanMixin, SegmentedSTTService):
    pass


class _AllowedRunStt(_Ordered):
    async def run_stt(self, audio):  # pragma: no cover - never run
        async for frame in super().run_stt(audio):
            yield frame


class _AllowedProcessFrame(_Ordered):
    async def process_frame(self, frame, direction):  # pragma: no cover
        await super().process_frame(frame, direction)


class _AllowedStart(_Ordered):
    async def start(self, frame):  # pragma: no cover - never run
        await super().start(frame)


class _AllowedStop(_Ordered):
    async def stop(self, frame):  # pragma: no cover - never run
        await super().stop(frame)


class _AllowedCancel(_Ordered):
    async def cancel(self, frame):  # pragma: no cover - never run
        await super().cancel(frame)


class _AllowedCleanup(_Ordered):
    async def cleanup(self):  # pragma: no cover - never run
        await super().cleanup()


class _RedefinesStopHandler(_Ordered):
    async def _handle_user_stopped_speaking(self, frame):  # pragma: no cover
        await super()._handle_user_stopped_speaking(frame)


class _RedefinesReader(_Ordered):
    async def _segment_task_handler(self):  # pragma: no cover - never run
        pass


class _RedefinesHelper(_Ordered):
    async def _push_segment_frames(self, audio):  # pragma: no cover - never run
        pass


class _RedefinesTask(_Ordered):
    _segment_task = None


class _RedefinesQueue(_Ordered):
    _segment_queue = None


class _NamesStopHandler(_Ordered):
    def poke(self):  # pragma: no cover - never run
        return self._handle_user_stopped_speaking


class _NamesReader(_Ordered):
    def poke(self):  # pragma: no cover - never run
        return self._segment_task_handler


class _NamesHelper(_Ordered):
    async def poke(self):  # pragma: no cover - never run
        await self._push_segment_frames(b"")


class _NamesTask(_Ordered):
    def poke(self):  # pragma: no cover - never run
        self._segment_task = None


class _NamesQueue(_Ordered):
    async def poke(self):  # pragma: no cover - never run
        await self._segment_queue.put(b"")


class _CallsRunStt(_Ordered):
    async def poke(self):  # pragma: no cover - never run
        async for _ in self.run_stt(b""):
            pass


class _DelegatesPastTheMixin(_Ordered):
    async def run_stt(self, audio):  # pragma: no cover - never run
        self._take_segment_span()
        async for frame in SegmentSpanMixin.run_stt(self, audio):
            yield frame


class _InheritsAnOffence(_NamesQueue):
    pass


class _OffendingMixin:
    async def poke(self):  # pragma: no cover - never run
        await self._segment_queue.put(b"")


class _OffenceFromAMixin(_OffendingMixin, _Ordered):
    pass


class _RunSttOutsideTheMixin(_Ordered):
    async def run_stt(self, audio):  # pragma: no cover - never run
        yield None


class _NoMixin(SegmentedSTTService):
    async def run_stt(self, audio):  # pragma: no cover - never run
        yield None


class _MixinTooLate(SegmentedSTTService, SegmentSpanMixin):
    async def run_stt(self, audio):  # pragma: no cover - never run
        yield None


class _NotSegmented(SegmentSpanMixin):
    async def run_stt(self, audio):  # pragma: no cover - never run
        yield None


@pytest.mark.parametrize(
    "cls",
    [
        _Ordered,
        _AllowedRunStt,
        _AllowedProcessFrame,
        _AllowedStart,
        _AllowedStop,
        _AllowedCancel,
        _AllowedCleanup,
    ],
)
def test_class_order_check_accepts_the_allowed_overrides(cls):
    assert dt.segmented_stt_orders_spans(cls) is True


@pytest.mark.parametrize(
    "cls",
    [
        _RedefinesStopHandler,
        _RedefinesReader,
        _RedefinesHelper,
        _RedefinesTask,
        _RedefinesQueue,
        _NamesStopHandler,
        _NamesReader,
        _NamesHelper,
        _NamesTask,
        _NamesQueue,
        _CallsRunStt,
        _DelegatesPastTheMixin,
        _InheritsAnOffence,
        _OffenceFromAMixin,
        _RunSttOutsideTheMixin,
        _NoMixin,
        _MixinTooLate,
        _NotSegmented,
        SegmentedSTTService,
        object,
    ],
)
def test_class_order_check_refuses_everything_else(cls):
    assert dt.segmented_stt_orders_spans(cls) is False


_SPAN_CLASS = """
from pipecat.services.stt_service import SegmentedSTTService

from onoats.stt.segment_spans import SegmentSpanMixin


class Subject({base}):
{body}

{after}
"""


def _load(tmp_path, monkeypatch, name, source):
    path = tmp_path / f"{name}.py"
    path.write_text(source)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def _span_class(tmp_path, monkeypatch, *, ahead, body):
    """A real file's class with ``body``, ahead of the mixin or behind it."""
    source = _SPAN_CLASS.format(
        base="SegmentSpanMixin, SegmentedSTTService"
        if ahead
        else "SegmentedSTTService",
        body=textwrap.indent(textwrap.dedent(body), "    "),
        after="" if ahead else "class Outer(SegmentSpanMixin, Subject):\n    pass\n",
    )
    module = _load(tmp_path, monkeypatch, "span_class_under_test", source)
    return module.Subject if ahead else module.Outer


#: Found by running the mixin, not by reading it as the check does.
_SPAN_STATE = sorted(vars(SegmentSpanMixin()))
_SPAN_METHODS = sorted(
    name
    for name, value in vars(SegmentSpanMixin).items()
    if inspect.isfunction(value)
    and name not in ("__init__", "process_frame", "run_stt")
)
#: Every way for another class to touch one of the mixin's names.
_SPAN_USES = {
    "reads": "def poke(self):\n    return self.{name}",
    "writes": "def poke(self):\n    self.{name} = None",
    "deletes": "def poke(self):\n    del self.{name}",
    "getattr": "def poke(self):\n    return getattr(self, '{name}')",
    "setattr": "def poke(self):\n    setattr(self, '{name}', None)",
    "class-attribute": "{name} = None",
    "defines": "def {name}(self, *args):\n    return None",
}
_SPAN_CALLABLE = {"_take_segment_span", "_stamp_segment_span", "_drop_pending_spans"}


@pytest.mark.parametrize("ahead", [True, False], ids=["ahead", "behind"])
@pytest.mark.parametrize("use", _SPAN_USES)
@pytest.mark.parametrize("name", _SPAN_STATE + _SPAN_METHODS)
def test_class_order_check_keeps_the_mixins_names_to_the_mixin(
    tmp_path, monkeypatch, name, use, ahead
):
    body = _SPAN_USES[use].format(name=name)
    cls = _span_class(tmp_path, monkeypatch, ahead=ahead, body=body)
    # A take is a call too, but only a ``run_stt`` override may make it.
    allowed = use == "reads" and name in _SPAN_CALLABLE - {"_take_segment_span"}
    assert dt.segmented_stt_orders_spans(cls) is allowed


@pytest.mark.parametrize("ahead", [True, False], ids=["ahead", "behind"])
@pytest.mark.parametrize("overrides", [True, False], ids=["run_stt", "other"])
@pytest.mark.parametrize("takes", [0, 1, 2])
@pytest.mark.parametrize("delegates", [0, 1, 2])
def test_class_order_check_wants_each_span_taken_once(
    tmp_path, monkeypatch, ahead, overrides, takes, delegates
):
    """The mixin's ``run_stt`` takes one span, so reaching it and taking is two."""
    lines = [f"async def {'run_stt' if overrides else 'poke'}(self, audio):"]
    lines += ["    span = self._take_segment_span()"] * takes
    lines += [
        "    async for frame in super().run_stt(audio):",
        "        yield frame",
    ] * delegates
    lines.append("    yield None")
    cls = _span_class(tmp_path, monkeypatch, ahead=ahead, body="\n".join(lines))

    if ahead and overrides:
        expected = takes + delegates == 1
    elif overrides:
        # Behind it, the mixin has already taken the span.
        expected = takes == 0
    else:
        expected = takes == delegates == 0
    assert dt.segmented_stt_orders_spans(cls) is expected


_INIT_END = "self._span_queue: deque[SegmentSpan | None] = deque()\n"
_LAST_METHOD = "    async def run_stt("


def _stand_in(tmp_path, monkeypatch, old, new):
    """Put a copy of the mixin with one edit in its place."""
    source = inspect.getsource(segment_spans)
    assert source.count(old) == 1
    module = _load(
        tmp_path, monkeypatch, "span_mixin_stand_in", source.replace(old, new)
    )
    monkeypatch.setattr(segment_spans, "SegmentSpanMixin", module.SegmentSpanMixin)


@pytest.mark.parametrize("use", _SPAN_USES)
@pytest.mark.parametrize(
    ("old", "new"),
    [
        (_INIT_END, _INIT_END + "        self._added = 0\n"),
        ("counter.reset()\n", "counter.reset()\n            self._added = 0\n"),
        (_LAST_METHOD, "    def _added(self):\n        pass\n\n" + _LAST_METHOD),
        (_LAST_METHOD, "    _added = 0\n\n" + _LAST_METHOD),
    ],
    ids=["init", "other-method", "method", "class-attribute"],
)
def test_class_order_check_reserves_a_name_added_to_the_mixin(
    tmp_path, monkeypatch, old, new, use
):
    body = _SPAN_USES[use].format(name="_added")
    cls = _span_class(tmp_path, monkeypatch, ahead=True, body=body)
    assert dt.segmented_stt_orders_spans(cls) is True

    _stand_in(tmp_path, monkeypatch, old, new)
    cls = _span_class(tmp_path, monkeypatch, ahead=True, body=body)
    assert dt.segmented_stt_orders_spans(cls) is False


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (_INIT_END, _INIT_END + "        # no change\n", True),
        (_INIT_END, _INIT_END + "        setattr(self, '_a' + 'b', 0)\n", False),
        (_INIT_END, _INIT_END + "        self.__dict__['_a' + 'b'] = 0\n", False),
        (_INIT_END, _INIT_END + "        me = self\n        me._ab = 0\n", False),
        (
            "class SegmentSpanMixin:",
            "class Base:\n    _ab = 0\n\n\nclass SegmentSpanMixin(Base):",
            False,
        ),
    ],
    ids=["control", "setattr", "dict", "alias", "base-class"],
)
def test_class_order_check_refuses_a_mixin_whose_names_it_cannot_tell(
    tmp_path, monkeypatch, old, new, expected
):
    _stand_in(tmp_path, monkeypatch, old, new)
    cls = _span_class(tmp_path, monkeypatch, ahead=True, body="pass")
    assert dt.segmented_stt_orders_spans(cls) is expected


def test_class_order_check_refuses_a_second_take_ahead_of_a_real_service():
    """``WebSocketSTTService.run_stt`` takes the span itself, so this is two."""
    from onoats.stt.websocket_stt_service import WebSocketSTTService

    class _TakesTwice(WebSocketSTTService):
        async def run_stt(self, audio):  # pragma: no cover - never run
            self._take_segment_span()
            async for frame in super().run_stt(audio):
                yield frame

    assert dt.segmented_stt_orders_spans(WebSocketSTTService) is True
    assert dt.segmented_stt_orders_spans(_TakesTwice) is False


def test_class_order_check_refuses_unreadable_source():
    namespace = {"base": _Ordered, "__name__": "_no_such_module"}
    exec(  # noqa: S102 - a class whose source cannot be read
        "class _Sourceless(base):\n    def helper(self):\n        pass\n", namespace
    )
    assert dt.segmented_stt_orders_spans() is True
    assert dt.segmented_stt_orders_spans(namespace["_Sourceless"]) is False


def test_class_order_check_needs_the_base_shape_too(monkeypatch):
    _force_inline_shape(monkeypatch, _inline_early_return)
    assert dt.segmented_stt_orders_spans(_Ordered) is False


def test_class_order_check_on_the_recorders_services(monkeypatch):
    # Not skipped without MLX: CI and the drift job run this on Linux, where
    # pipecat never imports mlx_whisper; the fake covers a Mac without the extra.
    monkeypatch.setitem(sys.modules, "mlx_whisper", types.ModuleType("mlx_whisper"))
    from onoats.stt.deepgram_service import RecorderDeepgramSTTService
    from onoats.stt.deepgram_stamped import RecorderDeepgramSegmentedSTTService
    from onoats.stt.websocket_stt_service import WebSocketSTTService
    from onoats.stt.whisper_service import (
        RecorderWhisperSTTService,
        RecorderWhisperSTTServiceMLX,
    )

    stamped = {
        WebSocketSTTService,
        RecorderWhisperSTTServiceMLX,
        RecorderDeepgramSegmentedSTTService,
    }
    # A new stamped class must join this set, and the drift job's probe step.
    for module in pkgutil.walk_packages(onoats.__path__, "onoats."):
        if module.name.startswith("onoats.stt."):
            importlib.import_module(module.name)
    assert {
        cls
        for cls in SegmentSpanMixin.__subclasses__()
        if cls.__module__.startswith("onoats.")
    } == stamped
    for cls in stamped:
        assert dt.segmented_stt_orders_spans(cls) is True, cls.__name__
    assert dt.segmented_stt_orders_spans(RecorderWhisperSTTService) is False
    assert dt.segmented_stt_orders_spans(RecorderDeepgramSTTService) is False
