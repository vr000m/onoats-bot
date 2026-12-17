"""The [tuning] seconds the recorder reads: silence timeout and segment-hint gap.

Each resolves env > [tuning] > built-in default, captured once per Start.
"""

from __future__ import annotations

import pytest
from loguru import logger

from onoats import runtime
from onoats.config import _DEFAULTS, OnoatsConfig


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("SILENCE_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("SEGMENT_HINT_THRESHOLD", raising=False)


@pytest.fixture
def warnings_seen():
    seen: list[str] = []
    handler = logger.add(lambda m: seen.append(str(m)), level="WARNING")
    yield seen
    logger.remove(handler)


def _cfg(value=None) -> OnoatsConfig:
    tuning = {} if value is None else {"silence_timeout_sec": value}
    return OnoatsConfig(raw={"tuning": tuning})


def test_default_matches_the_config_default():
    assert (
        float(_DEFAULTS["tuning"]["silence_timeout_sec"])
        == runtime.SILENCE_TIMEOUT_DEFAULT_SEC
    )


def test_unset_config_yields_the_default():
    assert runtime.resolve_silence_timeout_sec(_cfg()) == 300.0


def test_config_key_takes_effect():
    assert runtime.resolve_silence_timeout_sec(_cfg(120)) == 120.0
    assert runtime.resolve_silence_timeout_sec(_cfg("45.5")) == 45.5


def test_env_beats_config(monkeypatch):
    monkeypatch.setenv("SILENCE_TIMEOUT_SEC", "600")
    assert runtime.resolve_silence_timeout_sec(_cfg(120)) == 600.0


@pytest.mark.parametrize("bad", [0, -5, "0", "nan", "inf", "-inf"])
def test_unusable_value_falls_back_with_one_warning(bad, warnings_seen):
    assert runtime.resolve_silence_timeout_sec(_cfg(bad)) == 300.0
    assert len(warnings_seen) == 1
    assert "silence timeout" in warnings_seen[0]


def test_non_numeric_text_uses_the_config_default_quietly(warnings_seen):
    # OnoatsConfig already maps unparseable text to its built-in default.
    assert runtime.resolve_silence_timeout_sec(_cfg("soon")) == 300.0
    assert warnings_seen == []


@pytest.mark.parametrize("bad", [True, False, 10**400, [1], {"a": 1}])
def test_boolean_and_unrepresentable_values_use_the_default(bad, warnings_seen):
    # ``float(True)`` is 1.0: a TOML ``true`` must not become a 1 s timeout, and an
    # integer float() cannot represent must not raise out of ``capture()``.
    assert runtime.resolve_silence_timeout_sec(_cfg(bad)) == 300.0
    assert warnings_seen == []


@pytest.mark.parametrize("tuning", ["x", 5, [1], True])
def test_a_malformed_tuning_table_uses_the_default(tuning):
    # ``tuning = "x"`` (not a table) must not crash every Start.
    cfg = OnoatsConfig(raw={"tuning": tuning})
    assert runtime.resolve_silence_timeout_sec(cfg) == 300.0
    assert runtime.RecorderSessionConfig.capture(cfg).silence_timeout_sec == 300.0


def test_a_malformed_tuning_table_still_honours_the_env(monkeypatch):
    monkeypatch.setenv("SILENCE_TIMEOUT_SEC", "75")
    cfg = OnoatsConfig(raw={"tuning": "x"})
    assert runtime.resolve_silence_timeout_sec(cfg) == 75.0


def test_entrypoints_pass_the_session_value_to_the_detectors():
    import inspect
    from pathlib import Path

    from onoats import dual

    dual_src = inspect.getsource(dual.run_onoats_dual)
    single_src = (Path(dual.__file__).parent / "__main__.py").read_text()
    for src in (dual_src, single_src):
        assert "silence_timeout_sec = cfg.silence_timeout_sec" in src
        # Neither entrypoint reads the environment for it again.
        assert 'getenv("SILENCE_TIMEOUT_SEC"' not in src
        assert 'environ.get("SILENCE_TIMEOUT_SEC"' not in src


def test_session_snapshot_carries_the_value(monkeypatch):
    snap = runtime.RecorderSessionConfig.capture(_cfg(90))
    assert snap.silence_timeout_sec == 90.0
    monkeypatch.setenv("SILENCE_TIMEOUT_SEC", "200")
    # Captured once: a later env change does not move an existing snapshot.
    assert snap.silence_timeout_sec == 90.0
    assert runtime.RecorderSessionConfig.capture(_cfg(90)).silence_timeout_sec == 200.0


# ---- segment_hint_threshold: same rules, same resolver shape ----------------


def _hint_cfg(value=None) -> OnoatsConfig:
    tuning = {} if value is None else {"segment_hint_threshold": value}
    return OnoatsConfig(raw={"tuning": tuning})


def test_hint_default_matches_the_config_and_buffer_defaults():
    from onoats.processors import transcript_buffer

    default = float(_DEFAULTS["tuning"]["segment_hint_threshold"])
    assert default == runtime.SEGMENT_HINT_DEFAULT_SEC
    assert default == float(transcript_buffer._SEGMENT_HINT_THRESHOLD_DEFAULT)


def test_hint_config_key_and_env_precedence(monkeypatch):
    assert runtime.resolve_segment_hint_threshold(_hint_cfg()) == 120.0
    assert runtime.resolve_segment_hint_threshold(_hint_cfg(45)) == 45.0
    monkeypatch.setenv("SEGMENT_HINT_THRESHOLD", "30")
    assert runtime.resolve_segment_hint_threshold(_hint_cfg(45)) == 30.0


@pytest.mark.parametrize("bad", [0, -5, "nan", "inf"])
def test_hint_unusable_number_warns_once_and_uses_the_default(bad, warnings_seen):
    assert runtime.resolve_segment_hint_threshold(_hint_cfg(bad)) == 120.0
    assert len(warnings_seen) == 1
    assert "segment hint threshold" in warnings_seen[0]


@pytest.mark.parametrize("bad", [True, 10**400, "soon", [1]])
def test_hint_boolean_text_and_huge_values_use_the_default_quietly(bad, warnings_seen):
    assert runtime.resolve_segment_hint_threshold(_hint_cfg(bad)) == 120.0
    assert warnings_seen == []


def test_hint_snapshot_and_entrypoints():
    import inspect
    from pathlib import Path

    from onoats import dual

    assert (
        runtime.RecorderSessionConfig.capture(_hint_cfg(60)).segment_hint_threshold
        == 60.0
    )
    dual_src = inspect.getsource(dual.run_onoats_dual)
    single_src = (Path(dual.__file__).parent / "__main__.py").read_text()
    for src in (dual_src, single_src):
        assert "segment_hint_threshold=cfg.segment_hint_threshold" in src
