"""The audio-heartbeat threshold: one resolver, captured once per Start."""

from __future__ import annotations

import asyncio
import tomllib

import pytest
from loguru import logger

from onoats import runtime
from onoats.config import OnoatsConfig
from onoats.processors import dual_silence_detector as detector_mod
from onoats.processors.dual_silence_detector import DualSilenceDetector

_ENV = ("ONOATS_AUDIO_HEARTBEAT_SEC", "AUDIO_HEARTBEAT_SEC")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def warnings_seen():
    seen: list[str] = []
    handler = logger.add(lambda m: seen.append(str(m)), level="WARNING")
    yield seen
    logger.remove(handler)


def _cfg(value=None) -> OnoatsConfig:
    tuning = {} if value is None else {"audio_heartbeat_sec": value}
    return OnoatsConfig(raw={"tuning": tuning})


def test_default_matches_the_detector_default():
    assert runtime.HEARTBEAT_DEFAULT_SEC == detector_mod._HEARTBEAT_THRESHOLD_DEFAULT


@pytest.mark.parametrize("value", [None, 0.0, 0, -5, "0"])
def test_unset_or_zero_config_yields_the_default(value):
    # onoats init writes 0.0 into every config; it must keep meaning "default".
    assert runtime.resolve_heartbeat_sec(_cfg(value)) == 120.0


def test_positive_config_takes_effect():
    assert runtime.resolve_heartbeat_sec(_cfg(45)) == 45.0
    assert runtime.resolve_heartbeat_sec(_cfg("30.5")) == 30.5


def test_env_precedence(monkeypatch):
    monkeypatch.setenv("AUDIO_HEARTBEAT_SEC", "50")
    assert runtime.resolve_heartbeat_sec(_cfg(45)) == 50.0
    monkeypatch.setenv("ONOATS_AUDIO_HEARTBEAT_SEC", "20")
    assert runtime.resolve_heartbeat_sec(_cfg(45)) == 20.0


@pytest.mark.parametrize("bad", ["0", "-3", "", "  "])
def test_unusable_env_value_falls_through_to_a_valid_lower_layer(monkeypatch, bad):
    monkeypatch.setenv("ONOATS_AUDIO_HEARTBEAT_SEC", bad)
    monkeypatch.setenv("AUDIO_HEARTBEAT_SEC", "50")
    assert runtime.resolve_heartbeat_sec(_cfg(45)) == 50.0
    monkeypatch.delenv("AUDIO_HEARTBEAT_SEC")
    assert runtime.resolve_heartbeat_sec(_cfg(45)) == 45.0
    assert runtime.resolve_heartbeat_sec(_cfg(0.0)) == 120.0


@pytest.mark.parametrize("bad", ["abc", "nan", "inf", "-inf", "1e999"])
def test_non_numeric_env_warns_once_and_falls_through(monkeypatch, warnings_seen, bad):
    monkeypatch.setenv("ONOATS_AUDIO_HEARTBEAT_SEC", bad)
    assert runtime.resolve_heartbeat_sec(_cfg(45)) == 45.0
    assert len(warnings_seen) == 1
    assert "ONOATS_AUDIO_HEARTBEAT_SEC" in warnings_seen[0]


def test_non_positive_values_do_not_warn(monkeypatch, warnings_seen):
    monkeypatch.setenv("AUDIO_HEARTBEAT_SEC", "0")
    assert runtime.resolve_heartbeat_sec(_cfg(0.0)) == 120.0
    assert warnings_seen == []


def test_non_numeric_config_values_warn_and_use_the_default(warnings_seen):
    assert runtime.resolve_heartbeat_sec(_cfg(True)) == 120.0
    assert runtime.resolve_heartbeat_sec(_cfg("soon")) == 120.0
    assert len(warnings_seen) == 2


_HUGE_INT = 10**400  # a valid TOML integer that float() cannot represent
_QUIET = ("", "  ", "0", "-3")  # unusable but not a warning
_NOT_FINITE = ("abc", "nan", "inf", "-inf", "1e999", str(_HUGE_INT))
_CONFIG_ONLY = (_HUGE_INT, -_HUGE_INT, True, [1])  # TOML types env cannot carry
_CASES = [(v, False) for v in _QUIET] + [(v, True) for v in _NOT_FINITE]


def _resolve_with_bad_layer(monkeypatch, layer: str, raw: object) -> float:
    """Put ``raw`` on ``layer`` and a valid 45 s on the layer below it."""
    if layer == "ONOATS_AUDIO_HEARTBEAT_SEC":
        monkeypatch.setenv(layer, raw)
        monkeypatch.setenv("AUDIO_HEARTBEAT_SEC", "45")
        return runtime.resolve_heartbeat_sec(_cfg())
    if layer == "AUDIO_HEARTBEAT_SEC":
        monkeypatch.setenv(layer, raw)
        return runtime.resolve_heartbeat_sec(_cfg(45))
    return runtime.resolve_heartbeat_sec(_cfg(raw))


@pytest.mark.parametrize(
    ("layer", "raw", "warns"),
    [(env, raw, warns) for env in _ENV for raw, warns in _CASES]
    + [("[tuning]", raw, warns) for raw, warns in _CASES]
    + [("[tuning]", raw, True) for raw in _CONFIG_ONLY],
    ids=lambda v: repr(v)[:12],
)
def test_every_layer_skips_an_unusable_value(
    monkeypatch, warnings_seen, layer, raw, warns
):
    # Whole space: each layer x each unusable kind falls through to the layer
    # below (the 120 s default below [tuning]); only a non-finite value warns.
    expected = 120.0 if layer == "[tuning]" else 45.0
    assert _resolve_with_bad_layer(monkeypatch, layer, raw) == expected
    assert len(warnings_seen) == (1 if warns else 0)
    if warns:
        assert layer in warnings_seen[0]


def test_a_huge_toml_integer_in_the_config_file_warns_instead_of_raising(
    warnings_seen,
):
    raw = tomllib.loads(f"[tuning]\naudio_heartbeat_sec = {_HUGE_INT}\n")
    assert runtime.resolve_heartbeat_sec(OnoatsConfig(raw=raw)) == 120.0
    assert len(warnings_seen) == 1


def test_a_malformed_tuning_table_uses_the_default():
    assert runtime.resolve_heartbeat_sec(OnoatsConfig(raw={"tuning": "x"})) == 120.0


def test_session_config_carries_the_resolved_value(monkeypatch):
    monkeypatch.setenv("ONOATS_AUDIO_HEARTBEAT_SEC", "33")
    snap = runtime.RecorderSessionConfig.capture(_cfg(45))
    assert snap.heartbeat_sec == 33.0
    monkeypatch.setenv("ONOATS_AUDIO_HEARTBEAT_SEC", "99")
    assert snap.heartbeat_sec == 33.0  # captured once per Start


def _detector(**kwargs):
    async def _noop():
        return None

    async def _build():
        return DualSilenceDetector(on_silence_timeout=_noop, **kwargs)

    return asyncio.run(_build())


def test_detector_never_reads_the_environment(monkeypatch):
    monkeypatch.setenv("AUDIO_HEARTBEAT_SEC", "7")
    monkeypatch.setenv("ONOATS_AUDIO_HEARTBEAT_SEC", "8")
    assert _detector(silence_timeout=300.0)._heartbeat_threshold == 120.0


def test_detector_uses_the_passed_threshold():
    assert (
        _detector(silence_timeout=300.0, heartbeat_threshold=45.0)._heartbeat_threshold
        == 45.0
    )


def test_clamp_against_the_silence_timeout_is_unchanged(warnings_seen):
    d = _detector(silence_timeout=100.0, heartbeat_threshold=120.0)
    assert d._heartbeat_threshold == 50.0
    assert any("clamping" in m for m in warnings_seen)


def test_dual_passes_the_session_value_to_the_detector():
    import inspect

    from onoats import dual

    src = inspect.getsource(dual._record_dual)
    assert "heartbeat_threshold=cfg.heartbeat_sec" in src


def test_a_stop_during_a_slow_notification_stays_clean():
    """osascript may take 5 s; the loop's own threads get 1 s at the end."""
    import threading

    from onoats._event_loop import run_bounded_event_loop

    release, started = threading.Event(), threading.Event()
    exits = []

    def notify(message):
        started.set()
        release.wait(20)

    async def stop_meanwhile():
        async def nothing():
            return None

        detector = DualSilenceDetector(
            on_silence_timeout=nothing, heartbeat_notifier=notify
        )
        call = asyncio.create_task(detector._dispatch_heartbeat("silent"))
        while not started.is_set():
            await asyncio.sleep(0.01)
        call.cancel()
        await asyncio.wait({call})
        return 0

    try:
        rc = run_bounded_event_loop(
            stop_meanwhile(),
            cancel_timeout=1.0,
            hard_exit=exits.append,
            on_cleanup_failure=lambda: None,
        )
    finally:
        release.set()
    assert (rc, exits) == (0, [])
