"""The recorder must consume config.toml, not just env vars.

Regression tests for the soak bugs found on the first live `onoats bot` run:
  A. STT service/ws_socket from config.toml were ignored (runtime read only
     env), so a configured `service = "websocket"` silently fell back to
     whisper.
  B. The whisper-cpu fallback passed `device` into `WhisperSTTService.Settings`,
     which rejects it -> TypeError crash (`device` is a constructor kwarg).
  C. `[devices] mic/system` from config.toml were ignored, so the bot
     re-prompted on every launch despite `onoats init`.
"""

from __future__ import annotations

import asyncio
import os

import pytest
from _deepgram import OWN_WEBSOCKET, require_own_websocket

from onoats import runtime
from onoats.config import OnoatsConfig, validate_launchd_label


def test_runtime_has_no_import_time_stt_backend_authority():
    assert not hasattr(runtime, "STT_SERVICE")
    assert not hasattr(runtime, "STT_MODEL")


# --- A. STT selection + ws endpoint come from config.toml -------------------


def test_stt_service_and_ws_socket_from_config_toml():
    cfg = OnoatsConfig(
        raw={"stt": {"service": "websocket", "ws_socket": "~/x/nemotron.sock"}}
    )
    assert cfg.stt_service == "websocket"
    assert cfg.stt_ws_socket == "~/x/nemotron.sock"


def test_ws_env_expands_socket_from_config(monkeypatch):
    monkeypatch.delenv("STT_WS_SOCKET", raising=False)
    cfg = OnoatsConfig(raw={"stt": {"ws_socket": "~/x/nemotron.sock"}})
    env = runtime._ws_env(cfg)
    assert env["STT_WS_SOCKET"] == os.path.expanduser("~/x/nemotron.sock")


def test_env_socket_overrides_config(monkeypatch):
    monkeypatch.setenv("STT_WS_SOCKET", "/run/explicit.sock")
    cfg = OnoatsConfig(raw={"stt": {"ws_socket": "~/x/nemotron.sock"}})
    # cfg.stt_ws_socket resolves env-over-file; _ws_env then expanduser-es it
    # (a no-op for an absolute path).
    assert runtime._ws_env(cfg)["STT_WS_SOCKET"] == "/run/explicit.sock"


def test_stt_service_defaults_to_whisper_when_unset(monkeypatch):
    monkeypatch.delenv("STT_SERVICE", raising=False)
    assert OnoatsConfig(raw={}).stt_service == "whisper"


# --- A1. STT language comes from config.toml (env wins), auto -> None -------


def test_stt_language_defaults_to_en(monkeypatch):
    monkeypatch.delenv("STT_LANGUAGE", raising=False)
    monkeypatch.delenv("STT_WS_LANGUAGE", raising=False)
    assert OnoatsConfig(raw={}).stt_language == "en"


def test_stt_language_from_config_toml(monkeypatch):
    monkeypatch.delenv("STT_LANGUAGE", raising=False)
    monkeypatch.delenv("STT_WS_LANGUAGE", raising=False)
    cfg = OnoatsConfig(raw={"stt": {"language": "sv"}})
    assert cfg.stt_language == "sv"


def test_env_language_overrides_config(monkeypatch):
    monkeypatch.delenv("STT_LANGUAGE", raising=False)
    monkeypatch.setenv("STT_WS_LANGUAGE", "de")
    cfg = OnoatsConfig(raw={"stt": {"language": "sv"}})
    assert cfg.stt_language == "de"


def test_stt_language_env_beats_legacy_alias_and_config(monkeypatch):
    """STT_LANGUAGE is the canonical env var (cross-backend, like STT_SERVICE /
    STT_MODEL); STT_WS_LANGUAGE survives as a legacy alias below it.
    """
    monkeypatch.setenv("STT_LANGUAGE", "fi")
    monkeypatch.setenv("STT_WS_LANGUAGE", "de")
    assert OnoatsConfig(raw={"stt": {"language": "sv"}}).stt_language == "fi"
    monkeypatch.delenv("STT_LANGUAGE")
    assert OnoatsConfig(raw={"stt": {"language": "sv"}}).stt_language == "de"


def test_whitespace_only_language_falls_back_to_en(monkeypatch):
    """A whitespace-only file value must resolve to "en", never reach the
    backend as language="" (the pre-config inline code had this guard too).
    """
    monkeypatch.delenv("STT_LANGUAGE", raising=False)
    monkeypatch.delenv("STT_WS_LANGUAGE", raising=False)
    assert OnoatsConfig(raw={"stt": {"language": "   "}}).stt_language == "en"
    monkeypatch.setenv("STT_WS_LANGUAGE", "   ")
    assert OnoatsConfig(raw={}).stt_language == "en"


def test_resolve_stt_language_maps_auto_to_none(monkeypatch):
    """``auto`` must reach the backends as None, never the literal string.

    whisper/mlx raises on a literal "auto"; None means auto-detect uniformly
    (mlx built-in detection / nemotron's own auto language-ID).
    """
    monkeypatch.delenv("STT_LANGUAGE", raising=False)
    monkeypatch.delenv("STT_WS_LANGUAGE", raising=False)
    assert runtime._resolve_stt_language(OnoatsConfig(raw={})) == "en"
    assert (
        runtime._resolve_stt_language(OnoatsConfig(raw={"stt": {"language": "Auto"}}))
        is None
    )
    monkeypatch.setenv("STT_WS_LANGUAGE", "auto")
    assert runtime._resolve_stt_language(OnoatsConfig(raw={})) is None


def test_whisper_settings_accept_language_none():
    """The auto-detect path builds Settings(language=None) — pin that the
    pinned pipecat accepts it (assert_given rejects only NOT_GIVEN, not None).
    """
    from pipecat.services.whisper.stt import WhisperSTTService

    settings = WhisperSTTService.Settings(model="base", language=None)
    assert settings.language is None


# --- A2. the RSS probe resolves the SAME endpoint as the data path ----------


def test_rss_probe_uses_config_socket_not_env_default(monkeypatch):
    """`log_stt_server_rss` must resolve from the config-layered env.

    Regression for the probe reporting the wrong stt_server: it resolved its
    endpoint from bare `os.environ`, missed the config.toml `[stt] ws_socket`,
    and fell back to the default socket (a stale/wrong server). The data path
    (`_create_stt_service`) and banner both go through `_ws_env(cfg)`; the
    probe must too. Pin it by capturing the socket the probe hands to the
    client and asserting it is the configured one, not the default.
    """
    import asyncio

    import stt_server.client as stt_client

    monkeypatch.delenv("STT_WS_SOCKET", raising=False)
    monkeypatch.setattr(
        "onoats.config.load_config",
        lambda: OnoatsConfig(
            raw={"stt": {"service": "websocket", "ws_socket": "~/x/nemotron.sock"}}
        ),
    )

    captured: dict = {}

    class _FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def connect(self):
            raise OSError("no server in test")  # swallowed by the probe

        async def close_session(self):
            pass

        async def close(self):
            pass

    monkeypatch.setattr(stt_client, "TranscriptionClient", _FakeClient)

    asyncio.run(runtime.log_stt_server_rss("startup"))

    assert captured["socket_path"] == os.path.expanduser("~/x/nemotron.sock")
    assert captured["host"] is None and captured["port"] is None


def test_rss_probe_redacts_leaky_connect_exception_text(monkeypatch):
    """Round 8 finding 2 (the missed 5th call site): `log_stt_server_rss`
    builds its own `TranscriptionClient` from the same `STT_WS_URI` and
    calls `connect()` — the same `InvalidURI`-shaped userinfo-leak exposure
    as `_preflight_stt_ws`/`_kickstart_and_retry`/`_ensure_connected`, but
    its `except Exception as exc: logger.debug(f"...({exc})")` interpolated
    the raw exception text instead of routing it through `_safe_exc_text`.
    Pin that the probe's debug log no longer leaks the credential.
    """
    import asyncio

    import stt_server.client as stt_client

    monkeypatch.delenv("STT_WS_SOCKET", raising=False)
    monkeypatch.setattr(
        "onoats.config.load_config",
        lambda: OnoatsConfig(raw={"stt": {"service": "websocket"}}),
    )

    leaky_uri = "ws://secretuser:hunter2@stt.example.internal/v1"

    class _InvalidURILikeError(Exception):
        def __init__(self, uri: str, msg: str):
            super().__init__(f"{uri} isn't a valid URI: {msg}")

    class _FakeClient:
        def __init__(self, **kwargs):
            pass

        async def connect(self):
            raise _InvalidURILikeError(leaky_uri, "bad")

        async def close_session(self):
            pass

        async def close(self):
            pass

    monkeypatch.setattr(stt_client, "TranscriptionClient", _FakeClient)

    logged: list[str] = []
    monkeypatch.setattr(runtime.logger, "debug", lambda msg: logged.append(msg))

    asyncio.run(runtime.log_stt_server_rss("startup"))

    assert logged, "expected the probe-failed debug log to fire"
    combined = "\n".join(logged)
    assert "secretuser" not in combined
    assert "hunter2" not in combined
    assert "isn't a valid URI" in combined


def test_rss_probe_teardown_is_deadline_bounded(monkeypatch):
    """Round-4 finding 5: `log_stt_server_rss`'s shutdown-probe teardown
    called `_closing.close_quietly(client)` with NO deadline, so its two
    fixed-`CLOSE_TIMEOUT_SEC` (5.0s each) closers could cost up to ~10s
    against an unreachable server — on top of the ~2s the probe's own
    `wait_for` already spent — despite this function's own docstring
    calling the probe "2s-bounded". A `close_session`/`close` pair that
    each hang past the bound must not push total elapsed anywhere near
    the old ~12s; the fix caps teardown to the same
    `_RSS_PROBE_TIMEOUT_SEC` window the probe itself gets.
    """
    import asyncio
    import time

    import stt_server.client as stt_client

    monkeypatch.delenv("STT_WS_SOCKET", raising=False)
    monkeypatch.setattr(
        "onoats.config.load_config",
        lambda: OnoatsConfig(raw={"stt": {"service": "websocket"}}),
    )
    monkeypatch.setattr(runtime, "_RSS_PROBE_TIMEOUT_SEC", 0.05)

    class _HangingCloseClient:
        def __init__(self, **kwargs):
            pass

        async def connect(self):
            raise OSError("no server in test")  # probe fails fast

        async def close_session(self):
            await asyncio.sleep(10)

        async def close(self):
            await asyncio.sleep(10)

    monkeypatch.setattr(stt_client, "TranscriptionClient", _HangingCloseClient)

    started = time.monotonic()
    asyncio.run(runtime.log_stt_server_rss("startup"))
    elapsed = time.monotonic() - started

    # Old behaviour: unbounded teardown could burn ~10s (2 closers x
    # CLOSE_TIMEOUT_SEC=5.0) on top of the probe's own ~0.05s. Bounded to
    # the probe's own window, total elapsed must stay well under 1s.
    assert elapsed < 1.0


def test_rss_probe_events_generator_is_explicitly_closed(monkeypatch):
    """Round-4 finding 5: the probe's `async for event in client.events()`
    left the underlying async generator without an explicit `aclose()` when
    `wait_for` cancels the probe (timeout) — cancellation unwinds the
    generator's own suspended frame but does not mark it closed. Assert the
    generator instance the probe iterates is explicitly closed."""
    import asyncio

    import stt_server.client as stt_client

    monkeypatch.delenv("STT_WS_SOCKET", raising=False)
    monkeypatch.setattr(
        "onoats.config.load_config",
        lambda: OnoatsConfig(raw={"stt": {"service": "websocket"}}),
    )

    closed = {"n": 0}

    class _TrackingEvents:
        def __aiter__(self):
            return self

        async def __anext__(self):
            # Never yields a `server.status` event — forces the probe to
            # fall through to "status reply missing" without ever
            # `return`-ing out of the `async for` early.
            raise StopAsyncIteration

        async def aclose(self):
            closed["n"] += 1

    class _FakeClient:
        def __init__(self, **kwargs):
            pass

        async def connect(self):
            pass

        async def status(self):
            pass

        def events(self):
            return _TrackingEvents()

        async def close_session(self):
            pass

        async def close(self):
            pass

    monkeypatch.setattr(stt_client, "TranscriptionClient", _FakeClient)

    asyncio.run(runtime.log_stt_server_rss("startup"))

    assert closed["n"] == 1


# --- B. whisper-cpu Settings must not carry `device` ------------------------


def test_whisper_settings_reject_device_kwarg():
    """`device` is a WhisperSTTService constructor kwarg, NOT a Settings field.

    Pins the contract behind Bug B: building Settings with `device` must raise,
    so the runtime is forced to pass it to the service constructor instead.
    """
    from pipecat.services.whisper.stt import WhisperSTTService

    # the shape the runtime now uses — valid
    WhisperSTTService.Settings(model="base", language="en")

    try:
        WhisperSTTService.Settings(model="base", device="cpu", language="en")
    except TypeError:
        pass
    else:
        raise AssertionError(
            "WhisperSTTService.Settings unexpectedly accepted `device`; "
            "the runtime's constructor-kwarg fix may be unnecessary — re-check."
        )


# --- C. devices come from config.toml ---------------------------------------


def test_devices_from_config_toml():
    cfg = OnoatsConfig(
        raw={"devices": {"mic": "Scarlett Solo USB", "system": "BlackHole 2ch"}}
    )
    assert cfg.mic_device == "Scarlett Solo USB"
    assert cfg.system_device == "BlackHole 2ch"


def test_env_overrides_config_devices(monkeypatch):
    monkeypatch.setenv("MIC_INPUT_DEVICE", "Opal C1 Audio Mic")
    cfg = OnoatsConfig(raw={"devices": {"mic": "Scarlett Solo USB"}})
    assert cfg.mic_device == "Opal C1 Audio Mic"


# --- D. stt_launchd_label: fully optional, defaults to today's behavior -----
#
# Design intent (dev plan Phase 1): the new key is opt-in only. Absent means
# self-healing kickstart is skipped entirely and today's plain
# SttPreflightError / silent reconnect-failure behavior is preserved exactly
# -- no existing config.toml should observe any change from this property
# existing at all.


def test_stt_launchd_label_absent_is_none(monkeypatch):
    """No config, no env -> None (today's exact behavior: no kickstart)."""
    monkeypatch.delenv("STT_LAUNCHD_LABEL", raising=False)
    assert OnoatsConfig(raw={}).stt_launchd_label is None


def test_stt_launchd_label_from_config_toml(monkeypatch):
    monkeypatch.delenv("STT_LAUNCHD_LABEL", raising=False)
    cfg = OnoatsConfig(raw={"stt": {"launchd_label": "pipecat.stt-server.nemotron"}})
    assert cfg.stt_launchd_label == "pipecat.stt-server.nemotron"


def test_stt_launchd_label_from_env_only(monkeypatch):
    monkeypatch.setenv("STT_LAUNCHD_LABEL", "pipecat.stt-server")
    cfg = OnoatsConfig(raw={})
    assert cfg.stt_launchd_label == "pipecat.stt-server"


def test_stt_launchd_label_env_overrides_config(monkeypatch):
    monkeypatch.setenv("STT_LAUNCHD_LABEL", "pipecat.stt-server")
    cfg = OnoatsConfig(raw={"stt": {"launchd_label": "pipecat.stt-server.nemotron"}})
    assert cfg.stt_launchd_label == "pipecat.stt-server"


def test_stt_launchd_label_empty_string_config_is_absent(monkeypatch):
    """An empty-string file value must resolve to None, not "" -- kickstart
    call sites treat "no label configured" as the skip condition, so a
    stray `launchd_label = ""` in config.toml must not be mistaken for a
    configured (but empty) label.
    """
    monkeypatch.delenv("STT_LAUNCHD_LABEL", raising=False)
    assert OnoatsConfig(raw={"stt": {"launchd_label": ""}}).stt_launchd_label is None


def test_stt_launchd_label_whitespace_only_config_is_absent(monkeypatch):
    monkeypatch.delenv("STT_LAUNCHD_LABEL", raising=False)
    assert OnoatsConfig(raw={"stt": {"launchd_label": "   "}}).stt_launchd_label is None


# ---------------------------------------------------------------------------
# Round-2 review-gauntlet fix (finding 16): label allowlist at resolution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "gui/501/some.other.job",
        "label; forged",
        "label: forged",
        "bad\x00label",
    ],
)
def test_malformed_launchd_label_resolves_to_none(monkeypatch, bad):
    """The label is env/config-sourced and lands in two delimiter-sensitive
    places: launchctl's `gui/<uid>/<label>` service target, and the status
    `warning` string whose merge splits on exactly `"; "` and `": "`.
    Validate once, here, at the single resolution point; a non-conforming
    value is treated as absent (self-healing simply off)."""
    monkeypatch.delenv("STT_LAUNCHD_LABEL", raising=False)
    cfg = OnoatsConfig(raw={"stt": {"launchd_label": bad}})
    assert cfg.stt_launchd_label is None


def test_malformed_launchd_label_from_env_also_resolves_to_none(monkeypatch):
    monkeypatch.setenv("STT_LAUNCHD_LABEL", "gui/0/evil")
    cfg = OnoatsConfig(raw={"stt": {"launchd_label": "pipecat.stt-server"}})
    assert cfg.stt_launchd_label is None


def test_wellformed_launchd_label_still_resolves(monkeypatch):
    monkeypatch.delenv("STT_LAUNCHD_LABEL", raising=False)
    cfg = OnoatsConfig(raw={"stt": {"launchd_label": "pipecat.stt-server.nemotron"}})
    assert cfg.stt_launchd_label == "pipecat.stt-server.nemotron"


# ---------------------------------------------------------------------------
# Round-4 review-gauntlet fix (finding 1): reject non-string values before
# coercion, not after
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [True, False, 42, 3.14, ["a"], {"x": 1}])
def test_non_string_launchd_label_config_resolves_to_none(monkeypatch, bad):
    """A typed `config.toml` value (`launchd_label = true`, `= 42`, ...) must
    be rejected on TYPE before the old `str(val).strip()` coercion, which
    would otherwise turn e.g. `true` into the string "True" -- a value that
    passes `_LAUNCHD_LABEL_RE` and would silently enable kickstart against a
    value the user never intended as a launchd label."""
    monkeypatch.delenv("STT_LAUNCHD_LABEL", raising=False)
    cfg = OnoatsConfig(raw={"stt": {"launchd_label": bad}})
    assert cfg.stt_launchd_label is None


def test_non_string_launchd_label_config_is_ignored_even_when_stringlike(
    monkeypatch,
):
    """`true` coerced via `str()` becomes "True", which IS well-formed per
    `_LAUNCHD_LABEL_RE` -- pinning this specifically guards against a fix
    that only rejects labels that would otherwise fail the regex."""
    monkeypatch.delenv("STT_LAUNCHD_LABEL", raising=False)
    cfg = OnoatsConfig(raw={"stt": {"launchd_label": True}})
    assert cfg.stt_launchd_label is None
    assert validate_launchd_label("True") == "True"  # regex alone would accept it


# --- launchd label validation (moved here from tests/test_stt_launchd.py:
# the validator is config-value validation and now lives in onoats.config,
# so `config` no longer imports the STT subsystem it configures) ---------


@pytest.mark.parametrize(
    "label",
    [
        "pipecat.stt-server",
        "pipecat.stt-server.nemotron",
        "a",
        "A0_-.",
    ],
)
def test_validate_launchd_label_accepts_wellformed(label):
    assert validate_launchd_label(label) == label


@pytest.mark.parametrize(
    "label",
    [
        "gui/501/other.job",  # redirects the kickstart at a different job
        "evil; stt",  # forges a "; "-separated pseudo-branch in `warning`
        "evil: pwned",  # forges a ": "-keyed pseudo-branch in `warning`
        "bad\x00label",  # reaches subprocess.run as a ValueError
        ".leading-dot",  # must start alphanumeric
        "",
        "x" * 129,
    ],
)
def test_validate_launchd_label_rejects_malformed(label):
    """Finding 16: the label is interpolated into launchctl's
    `gui/<uid>/<label>` service target AND into a status warning message
    whose merge format splits on exactly `"; "` and `": "`. Validate once at
    resolution; a non-conforming value is treated as absent (self-healing
    off), never passed through."""
    assert validate_launchd_label(label) is None


def test_validate_launchd_label_passes_none_through():
    assert validate_launchd_label(None) is None


def test_validate_launchd_label_rejects_trailing_newline():
    """Round-2 finding 19: `re.match` with a `$` anchor also matches just
    before a trailing newline, so `"label\\n"` passed a validator that
    documents itself as a self-sufficient trust boundary. `fullmatch` closes
    it without depending on every caller stripping first."""
    assert validate_launchd_label("pipecat.stt-server\n") is None
    assert validate_launchd_label("pipecat.stt-server\n\n") is None


# --- D. diarization flag + a backend that cannot stamp fails loud ------------


def test_diarization_with_cpu_whisper_fails_loud(monkeypatch):
    from onoats.runtime import DiarizationPreflightError, SttPreflightError

    pytest.importorskip("faster_whisper")
    # Even with the extra + weights "present", the class check must refuse.
    monkeypatch.setattr(runtime, "_mlx_available", lambda: False)
    monkeypatch.setattr(runtime, "_diarization_extra_installed", lambda: True)
    monkeypatch.setattr(runtime, "_diarization_weights_cached", lambda repo: True)
    cfg = OnoatsConfig(raw={"stt": {"service": "whisper", "diarization": True}})
    with pytest.raises(DiarizationPreflightError) as ei:
        asyncio.run(runtime._preflight_diarization(cfg))
    assert isinstance(ei.value, SttPreflightError)  # => rc=1 at every boundary
    assert "STT_SERVICE=whisper" in str(ei.value)
    assert "RecorderWhisperSTTService" in str(ei.value)


@pytest.mark.parametrize("service", ["websocket", "deepgram"])
def test_diarization_with_stamped_backend_passes(monkeypatch, service):
    monkeypatch.setattr(runtime, "_diarization_extra_installed", lambda: True)
    monkeypatch.setattr(runtime, "_diarization_weights_cached", lambda repo: True)
    cfg = OnoatsConfig(raw={"stt": {"service": service, "diarization": True}})
    asyncio.run(runtime._preflight_diarization(cfg))


def test_diarization_flag_with_websocket_backend_passes(monkeypatch):
    import importlib.util

    import huggingface_hub

    monkeypatch.setattr(importlib.util, "find_spec", lambda *a, **k: object())
    monkeypatch.setattr(
        huggingface_hub, "try_to_load_from_cache", lambda *a, **k: "/cached/path"
    )
    cfg = OnoatsConfig(raw={"stt": {"service": "websocket", "diarization": True}})
    asyncio.run(runtime._preflight_diarization(cfg))  # must not raise


# --- Phase 4: stamp_segment_samples kwarg wiring ----------------------------


def _ws_service(monkeypatch, *, raw, **kwargs):
    """Build the websocket service through the real `_create_stt_service` with
    the network preflight stubbed out."""
    import asyncio

    monkeypatch.setattr("onoats.config.load_config", lambda: OnoatsConfig(raw=raw))
    monkeypatch.delenv("STT_SERVICE", raising=False)
    monkeypatch.delenv("ONOATS_DIARIZATION", raising=False)

    async def _no_preflight(*a, **k):
        return None

    monkeypatch.setattr(runtime, "_preflight_stt_ws", _no_preflight)
    result = asyncio.run(runtime._create_stt_service(**kwargs))
    return result.service


def test_create_stt_service_stamp_kwarg_threads_through(monkeypatch):
    raw = {"stt": {"service": "websocket", "ws_socket": "/tmp/x.sock"}}
    svc = _ws_service(monkeypatch, raw=raw, stamp_segment_samples=True)
    assert svc._stamp_segment_samples is True


def test_create_stt_service_stamp_kwarg_defaults_false(monkeypatch):
    raw = {"stt": {"service": "websocket", "ws_socket": "/tmp/x.sock"}}
    svc = _ws_service(monkeypatch, raw=raw)
    assert svc._stamp_segment_samples is False


def test_create_stt_service_never_derives_stamp_from_config(monkeypatch):
    """Diarization flag ON in config but no explicit kwarg -> still False: the
    caller (dual.py, system arm only) decides, never `_create_stt_service`."""
    raw = {
        "stt": {
            "service": "websocket",
            "ws_socket": "/tmp/x.sock",
            "diarization": True,
        }
    }
    svc = _ws_service(monkeypatch, raw=raw)
    assert svc._stamp_segment_samples is False


def test_create_stt_service_adapts_ui_callbacks_to_neutral_connection_events(
    monkeypatch,
):
    raw = {"stt": {"service": "websocket", "ws_socket": "/tmp/x.sock"}}
    seen: list[str] = []
    svc = _ws_service(
        monkeypatch,
        raw=raw,
        on_ready=lambda: seen.append("ready"),
        on_recovering=lambda: seen.append("recovering"),
        on_failed=seen.append,
    )

    assert callable(svc._on_connection_event)
    from onoats.stt.websocket_stt_service import (
        SttConnectionEvent,
        SttConnectionState,
    )

    svc._on_connection_event(SttConnectionEvent(SttConnectionState.READY))
    svc._on_connection_event(SttConnectionEvent(SttConnectionState.RECOVERING))
    svc._on_connection_event(SttConnectionEvent(SttConnectionState.FAILED, "failed"))
    assert seen == ["ready", "recovering", "failed"]
    assert _ws_service(monkeypatch, raw=raw)._on_connection_event is None
    svc = _ws_service(monkeypatch, raw=raw, branch_instance="system")
    assert svc._stamp_segment_samples is False


@pytest.mark.parametrize("wired", [False, True])
@pytest.mark.parametrize("detail", [None, "why"])
@pytest.mark.parametrize("state", ["starting", "ready", "recovering", "failed"])
def test_connection_event_adapter_calls_one_callback_per_state(state, detail, wired):
    from onoats.stt import connection_events, websocket_stt_service

    # One type for both services, still importable from the websocket module.
    event_type = connection_events.SttConnectionEvent
    assert websocket_stt_service.SttConnectionEvent is event_type
    seen: list[tuple] = []
    callbacks = [
        lambda: seen.append(("ready",)),
        lambda: seen.append(("recovering",)),
        lambda text: seen.append(("failed", text)),
    ]
    adapt = runtime._connection_event_adapter(*(callbacks if wired else [None] * 3))
    adapt(event_type(connection_events.SttConnectionState(state), detail))
    expected = {
        "starting": [],
        "ready": [("ready",)],
        "recovering": [("recovering",)],
        "failed": [("failed", detail or "STT connection failed")],
    }
    assert seen == (expected[state] if wired else [])


def test_websocket_service_has_no_ui_specific_callback_contract():
    """Mutation guard: transport exposes one neutral event seam only."""
    import inspect

    from onoats.stt.websocket_stt_service import WebSocketSTTService

    signature = inspect.signature(WebSocketSTTService.__init__)
    assert "on_connection_event" in signature.parameters
    assert not {"on_ready", "on_recovering", "on_failed"} & set(signature.parameters)
    source = inspect.getsource(WebSocketSTTService)
    assert "_ui_state" not in source
    assert "_fire_ui_callback" not in source


@pytest.mark.parametrize(("supplied", "expected_loads"), [(False, 1), (True, 0)])
def test_create_stt_service_config_snapshot_boundary(
    monkeypatch, supplied, expected_loads
):
    """Callers may pin a session snapshot; standalone calls still load now."""
    import asyncio

    cfg = OnoatsConfig(
        raw={"stt": {"service": "websocket", "ws_socket": "/tmp/x.sock"}}
    )
    snapshot = runtime.RecorderSessionConfig.capture(cfg)
    loads = 0

    def load():
        nonlocal loads
        loads += 1
        return cfg

    async def no_preflight(*_args, **_kwargs):
        return None

    monkeypatch.setattr("onoats.config.load_config", load)
    monkeypatch.setattr(runtime, "_preflight_stt_ws", no_preflight)
    kwargs = {"config": snapshot} if supplied else {}
    result = asyncio.run(runtime._create_stt_service(**kwargs))

    assert result.service is not None
    assert loads == expected_loads


def test_recorder_session_config_retains_all_stt_consumers_after_env_mutation(
    monkeypatch,
):
    monkeypatch.delenv("STT_SERVICE", raising=False)
    monkeypatch.delenv("STT_WS_SOCKET", raising=False)
    monkeypatch.delenv("STT_LAUNCHD_LABEL", raising=False)
    cfg = OnoatsConfig(
        raw={
            "stt": {
                "service": "websocket",
                "ws_socket": "/tmp/captured.sock",
                "launchd_label": "net.varunsingh.captured-stt",
                "language": "sv",
                "diarization": True,
                "diarization_idle_remint_sec": 321,
                "diarization_other_speaker_sec": 0.3,
            }
        }
    )
    snapshot = runtime.RecorderSessionConfig.capture(cfg)

    monkeypatch.setenv("STT_SERVICE", "whisper")
    monkeypatch.setenv("STT_WS_SOCKET", "/tmp/mutated.sock")
    monkeypatch.setenv("STT_LAUNCHD_LABEL", "net.varunsingh.mutated-stt")

    assert snapshot.stt_service == "websocket"
    assert snapshot.stt_endpoint["socket_path"] == "/tmp/captured.sock"
    assert snapshot.stt_launchd_label == "net.varunsingh.captured-stt"
    assert snapshot.stt_language == "sv"
    assert snapshot.diarization is True
    assert snapshot.diarization_idle_remint_sec == 321
    assert snapshot.diarization_other_speaker_sec == 0.3
    assert "captured.sock" in runtime.stt_banner(snapshot)
    with pytest.raises(TypeError):
        snapshot.stt_endpoint["socket_path"] = "/tmp/forbidden.sock"


@pytest.mark.parametrize("service", ["whisper", "deepgram"])
def test_session_snapshot_ignores_invalid_websocket_only_settings_for_other_backends(
    monkeypatch, service
):
    cfg = OnoatsConfig(raw={"stt": {"service": service, "ws_port": "not-a-port"}})
    snapshot = runtime.RecorderSessionConfig.capture(cfg)
    assert snapshot.stt_service == service
    assert dict(snapshot.stt_endpoint) == {}


def test_session_snapshot_validates_websocket_settings_for_websocket_backend():
    cfg = OnoatsConfig(raw={"stt": {"service": "websocket", "ws_port": "not-a-port"}})
    with pytest.raises(ValueError):
        runtime.RecorderSessionConfig.capture(cfg)


def _run_dual_until_stt(monkeypatch, tmp_path, *, flag):
    """Run `run_onoats_dual` up to the two `_create_stt_service` calls and
    return `[(branch_instance, stamp_segment_samples), ...]`."""
    import asyncio

    import pipecat.audio.vad.silero as silero
    import onoats.processors.recorder_vad as vadp

    from onoats import dual as dual_mod

    monkeypatch.setenv("ONOATS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ONOATS_DIARIZATION", flag)
    monkeypatch.setenv("AUDIO_SOURCE", "portaudio")
    monkeypatch.setattr(dual_mod, "_acquire_instance_lock", lambda d: None)

    async def _no_diar_preflight(cfg):
        return None

    monkeypatch.setattr(runtime, "_preflight_diarization", _no_diar_preflight)
    monkeypatch.setattr(
        dual_mod,
        "_build_portaudio_transports",
        lambda cfg: (object(), object(), "mic", "sys"),
    )
    monkeypatch.setattr("onoats.config.audio_devices.require_portaudio", lambda: None)

    async def _noop_recovery(**kw):
        return None

    monkeypatch.setattr(dual_mod, "run_crash_recovery", _noop_recovery)
    monkeypatch.setattr(silero, "SileroVADAnalyzer", lambda *a, **k: object())
    monkeypatch.setattr(vadp, "RecorderVADProcessor", lambda *a, **k: object())

    class _Stop(Exception):
        pass

    calls: list[tuple] = []
    configs: list[OnoatsConfig] = []

    async def _spy(**kw):
        configs.append(kw["config"])
        calls.append((kw.get("branch_instance"), kw.get("stamp_segment_samples")))
        if len(calls) == 2:
            raise _Stop
        return runtime.SttServiceResult(object(), None)

    monkeypatch.setattr(dual_mod, "_create_stt_service", _spy)
    with pytest.raises(_Stop):
        asyncio.run(dual_mod.run_onoats_dual(data_dir=tmp_path))
    assert len(configs) == 2 and configs[0] is configs[1]
    return calls


def test_dual_passes_stamp_true_on_system_arm_only_when_flag_on(monkeypatch, tmp_path):
    calls = _run_dual_until_stt(monkeypatch, tmp_path, flag="1")
    by_branch = dict(calls)
    assert by_branch["system"] is True
    # mic never stamps: the kwarg is absent (default False) or explicitly False
    assert not by_branch["mic"]


def test_dual_passes_stamp_false_on_both_arms_when_flag_off(monkeypatch, tmp_path):
    calls = _run_dual_until_stt(monkeypatch, tmp_path, flag="0")
    by_branch = dict(calls)
    assert not by_branch["system"]
    assert not by_branch["mic"]


# --- Deepgram: model, language and vocabulary reach the service -------------


def _build_deepgram(monkeypatch, **kwargs):
    """Build the real Deepgram service and return its connect parameters.

    pipecat 1.19 dropped the Deepgram SDK and lists the query as pairs, one per
    vocabulary term; older versions build keyword arguments for the SDK.
    """
    service = _build_deepgram_service(monkeypatch, **kwargs)
    if not hasattr(service, "_query_params"):
        return service._build_connect_kwargs()
    sent: dict = {}
    for name, value in service._query_params():
        if name in ("keyterm", "keywords"):
            sent.setdefault(name, []).append(value)
        else:
            assert name not in sent
            sent[name] = value
    return sent


def _build_deepgram_service(
    monkeypatch, *, vocabulary=(), api_key="k" * 40, stamp=False, **stt
):
    import asyncio

    for name in ("STT_SERVICE", "STT_MODEL", "STT_LANGUAGE", "STT_WS_LANGUAGE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEEPGRAM_API_KEY", api_key)
    monkeypatch.setattr(runtime, "_vocabulary_bias", lambda: list(vocabulary))
    cfg = OnoatsConfig(raw={"stt": {"service": "deepgram", **stt}})
    return asyncio.run(
        runtime._create_stt_service(config=cfg, stamp_segment_samples=stamp)
    ).service


@pytest.mark.parametrize(
    ("model", "field"), [("nova-3", "keyterm"), ("nova-2", "keywords")]
)
@pytest.mark.parametrize("stamp", [False, True], ids=["streaming", "segmented"])
def test_both_deepgram_classes_get_the_same_settings(monkeypatch, stamp, model, field):
    service = _build_deepgram_service(
        monkeypatch,
        stamp=stamp,
        vocabulary=["onoats", "pipecat"],
        model=model,
        language="de",
    )
    sent: dict = {}
    for name, value in service._query_params():
        sent.setdefault(name, []).append(value)

    assert type(service).__name__ == (
        "RecorderDeepgramSegmentedSTTService" if stamp else "RecorderDeepgramSTTService"
    )
    assert sent["model"] == [model]
    assert sent["language"] == ["de"]
    assert sent[field] == ["onoats", "pipecat"]
    assert sent.get("diarize", ["false"]) in (["false"], [False])
    assert "diarize_model" not in sent


def test_deepgram_builds_with_model_language_and_vocabulary(monkeypatch):
    """Regression: `from deepgram import LiveOptions` failed on the locked SDK
    whenever a model or a vocabulary term was set."""
    sent = _build_deepgram(
        monkeypatch, vocabulary=["onoats", "Pipecat"], model="nova-3", language="hi"
    )
    assert sent["model"] == "nova-3"
    assert sent["language"] == "hi"
    assert sent["keyterm"] == ["onoats", "Pipecat"]
    assert "keywords" not in sent


def test_deepgram_default_model_is_nova_3_and_takes_keyterm(monkeypatch):
    """`_deepgram_settings` assumes pipecat's default model is a Nova-3 one."""
    sent = _build_deepgram(monkeypatch, vocabulary=["onoats"])
    assert sent["model"].startswith("nova-3")
    assert sent["language"] == "en"
    assert sent["keyterm"] == ["onoats"]


def test_deepgram_older_model_takes_keywords(monkeypatch):
    sent = _build_deepgram(monkeypatch, vocabulary=["onoats"], model="nova-2")
    assert sent["keywords"] == ["onoats"]
    assert "keyterm" not in sent


@pytest.mark.parametrize(
    ("model", "expected"),
    [(None, "multi"), ("nova-2", "multi"), ("nova-2-meeting", "en"), ("base", "en")],
)
def test_deepgram_auto_language(monkeypatch, model, expected):
    stt = {"language": "auto"} | ({"model": model} if model else {})
    assert _build_deepgram(monkeypatch, **stt)["language"] == expected


@pytest.mark.parametrize(
    ("language", "sent"),
    [
        ("de", "de"),
        ("EN", "en"),
        ("pt-BR", "pt-BR"),
        ("es-419", "es-419"),
        ("zh-Hant", "zh-Hant"),
        ("ZH-hant-TW", "zh-hant-TW"),
        ("multi", "multi"),
        # None: English and a WARNING that does not repeat the value.
        ("zz", None),
        ("zz-US", None),
        ("qqq", None),
        ("multi-US", None),
        ("de_DE", None),
        ("de-", None),
        ("en-123456789", None),
        ("German", None),  # Whisper accepts names; Deepgram does not
        ("https://user:secret-example@host", None),
    ],
)
def test_deepgram_language_is_a_real_code(monkeypatch, language, sent):
    from loguru import logger

    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(m.record["message"]), level="DEBUG")
    try:
        params = _build_deepgram(monkeypatch, language=language)
    finally:
        logger.remove(sink)
    assert params["language"] == (sent or "en")
    warnings = [m for m in messages if "language code" in m]
    assert len(warnings) == (sent is None)
    if sent is None:
        assert not [m for m in messages if language in m]


# How many languages Deepgram's page listed per model on 2026-12-21, `multi`
# included, to catch a slip in the table itself.
_DG_LANGUAGE_COUNTS = {
    "nova-3": 99,
    "nova-3-medical": 2,
    "nova-3-pharma": 1,
    "nova-2": 34,
    "nova-2-meeting": 1,
    "nova-2-atc": 1,
    "nova": 3,
    "nova-medical": 1,
    "enhanced": 16,
    "enhanced-finance": 1,
    "base": 20,
    "base-video": 1,
}


def test_deepgram_language_support_state_space():
    """Every model x every language anyone lists (and none) x spelling."""
    from onoats.stt.deepgram_models import DEEPGRAM_LANGUAGES as table

    assert {m: len(table[m]) for m in _DG_LANGUAGE_COUNTS} == _DG_LANGUAGE_COUNTS
    assert all("en" in codes for codes in table.values())  # the fallback
    everything = frozenset().union(*table.values())
    models = {name: (name, codes) for name, codes in table.items()}
    models |= {f"{m}-general": models[m] for m in ("nova-3", "nova-2", "nova")}
    models |= {f"{m}-general": models[m] for m in ("enhanced", "base")}
    models |= {m: (None, everything) for m in ("my-model", "nova-4", "flux-general-en")}
    for model, (listed_as, codes) in models.items():
        for spelled in (model, model.upper()):
            for code in everything | {"la", "zz", "qqq"}:
                for text in (code, code.upper(), f"{code}-US"):
                    if code == "multi" and "-" in text:
                        continue
                    got = runtime._deepgram_settings(spelled, text, []).get("language")
                    want = code + text[len(code) :] if code in codes else "en"
                    assert got == want, (spelled, text)
            auto = runtime._deepgram_settings(spelled, None, []).get("language")
            multi = listed_as is not None and "multi" in codes
            assert auto == ("multi" if multi else "en"), spelled


@pytest.mark.parametrize(
    ("model", "language", "sent"),
    [
        ("nova-2-meeting", "multi", None),
        ("nova-2-meeting", "de", None),
        ("nova-2-meeting", "en-AU", "en-AU"),
        ("nova-3-general", "la", None),
        ("nova-3-medical", "multi", "multi"),
        ("nova-3-pharma", "multi", None),
        ("nova", "es", "es"),
        ("nova-phonecall", "es", None),
        ("enhanced", "taq", "taq"),
        ("nova-2", "taq", None),
        ("base-general", "uk", "uk"),
        ("my-custom-model", "yo", "yo"),
        ("my-custom-model", "la", None),
        # Deepgram lists these; pipecat's Language enum does not.
        *(
            ("nova-3", code, code)
            for code in "ab ady ak dv mhr kbd kln rw kmr nr dav tn ve fy".split()
        ),
    ],
)
def test_deepgram_gets_only_a_language_its_model_lists(
    monkeypatch, model, language, sent
):
    from loguru import logger

    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(m.record["message"]), level="WARNING")
    try:
        params = _build_deepgram(monkeypatch, model=model, language=language)
    finally:
        logger.remove(sink)
    assert params["language"] == (sent or "en")
    assert len(messages) == (sent is None)


def _build_whisper(monkeypatch, *, mlx, language, model="large-v3"):
    """The language the real local Whisper service gets, and the WARNINGs."""
    import asyncio

    from loguru import logger

    for name in ("STT_SERVICE", "STT_MODEL", "STT_LANGUAGE", "STT_WS_LANGUAGE"):
        monkeypatch.delenv(name, raising=False)
    pytest.importorskip("mlx_whisper" if mlx else "faster_whisper")
    from pipecat.services.whisper.stt import WhisperSTTService

    monkeypatch.setattr(WhisperSTTService, "_load", lambda self: None)
    monkeypatch.setattr(runtime, "_mlx_available", lambda: mlx)
    monkeypatch.setattr(runtime, "_vocabulary_bias", lambda: [])
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(m.record["message"]), level="WARNING")
    try:
        stt = {"service": "whisper", "language": language, "whisper": {"model": model}}
        cfg = OnoatsConfig(raw={"stt": stt})
        service = asyncio.run(runtime._create_stt_service(config=cfg)).service
    finally:
        logger.remove(sink)
    ours = [m for m in messages if m.startswith("STT: ")]
    return service._settings.language, ours


@pytest.mark.parametrize("mlx", [True, False])
@pytest.mark.parametrize(
    ("language", "sent", "warned"),
    [
        ("en", "en", False),
        ("DE", "de", False),
        ("pt-BR", "pt", False),
        ("zh-Hant", "zh", False),
        ("auto", None, False),
        ("multi", None, False),
        ("Multi", None, False),
        ("German", "de", False),
        ("Haitian Creole", "ht", False),
        ("lao", "lo", False),
        ("de_DE", "de", False),
        ("Deutsch", None, True),
        ("qqqq", None, True),
        ("https://user:secret@host", None, True),
        ("taq", None, True),
        ("kbd", None, True),
        ("zz-US", None, True),
    ],
)
def test_whisper_gets_a_language_it_has(monkeypatch, mlx, language, sent, warned):
    """A value set for Deepgram must not fail every segment after a switch."""
    got, messages = _build_whisper(monkeypatch, mlx=mlx, language=language)
    assert got == sent
    assert len(messages) == warned
    assert not [m for m in messages if language in m]


def test_whisper_languages_match_the_installed_whisper():
    tokenizer = pytest.importorskip("mlx_whisper.tokenizer")
    codes = {code: code for code in tokenizer.LANGUAGES}
    assert runtime._WHISPER_LANGUAGES == codes | tokenizer.TO_LANGUAGE_CODE


@pytest.mark.parametrize(
    ("service", "expected"),
    [("deepgram", "multi"), ("whisper", None), ("websocket", None)],
)
def test_multi_means_detect_except_on_deepgram(monkeypatch, service, expected):
    for name in ("STT_SERVICE", "STT_LANGUAGE", "STT_WS_LANGUAGE"):
        monkeypatch.delenv(name, raising=False)
    cfg = OnoatsConfig(raw={"stt": {"service": service, "language": "multi"}})
    assert runtime._resolve_stt_language(cfg) == expected


@pytest.mark.parametrize(
    "extra", ["\u200b", "\ufeff", "\u00ad", "\\", "'", " x", "\x7f"]
)
def test_deepgram_key_that_could_not_be_masked_is_refused(monkeypatch, extra):
    """Printing the request headers escapes these, so masking would miss the key."""
    with pytest.raises(RuntimeError, match="looks invalid") as refused:
        _build_deepgram_service(monkeypatch, api_key="0123456789abcdef" * 2 + extra)
    assert "0123456789" not in str(refused.value)


def test_every_deepgram_model_with_languages_is_recognised():
    from onoats.config import stt_model_owner
    from onoats.stt.deepgram_models import DEEPGRAM_LANGUAGES

    owners = {name: stt_model_owner(name) for name in DEEPGRAM_LANGUAGES}
    assert owners.pop("base") is None  # also a Whisper model
    assert set(owners.values()) == {"deepgram"}


def test_whisper_model_names_match_the_installed_backends():
    from onoats.config import _WHISPER_MODEL_NAMES

    utils = pytest.importorskip("faster_whisper.utils")
    from onoats.stt import whisper_model

    installed = set(utils.available_models()) | set(whisper_model.MLX_REPO_IDS)
    assert _WHISPER_MODEL_NAMES == installed - {"base"}


@pytest.mark.parametrize(
    ("mlx", "model", "sent"),
    [
        (True, "", "yue"),
        (True, "large-v3", "yue"),
        (True, "distil-large-v3", "yue"),
        (True, "unknown-name", "yue"),  # falls back to large-v3-turbo
        (True, "medium", None),
        (True, "tiny", None),
        (False, "", None),  # the CPU default is base
        (False, "large-v2", None),
        (False, "small.en", None),
        (False, "openai/whisper-small", None),
        (False, "large-v3", "yue"),
        (False, "turbo", "yue"),
        (False, "large", "yue"),
        (False, "/models/small/cantonese-ct2", "yue"),
    ],
)
def test_cantonese_only_reaches_a_whisper_model_that_has_it(
    monkeypatch, mlx, model, sent
):
    got, messages = _build_whisper(monkeypatch, mlx=mlx, language="yue", model=model)
    assert got == sent
    assert len(messages) == (sent is None)


@pytest.mark.parametrize("english", [False, True])
@pytest.mark.parametrize("name", ["base.en", "models/my-model"])
@pytest.mark.parametrize("language", ["en", "English", "de", "pt-BR", "auto"])
def test_an_english_only_whisper_model_gets_no_other_language(
    monkeypatch, tmp_path, language, name, english
):
    """faster-whisper refuses to load it for another language. Its files decide."""
    from onoats.stt import whisper_download

    words = ["a", "<|endoftext|>"] if english else ["a", "", "<|endoftext|>"]
    (tmp_path / "vocabulary.txt").write_text("\n".join(words) + "\n")
    monkeypatch.setattr(whisper_download, "model_folder", lambda *a, **k: str(tmp_path))
    got, messages = _build_whisper(
        monkeypatch, mlx=False, language=language, model=name
    )
    code = {"English": "en", "pt-BR": "pt", "auto": None}.get(language, language)
    refused = english and code not in (None, "en")
    assert got == (None if refused else code)
    assert len(messages) == refused
    assert (
        not refused or "English" in messages[0] and language not in messages[0].split()
    )


@pytest.fixture(autouse=True)
def _restore_log_masking(monkeypatch):
    """Building the Deepgram service masks its key process-wide."""
    from loguru import logger

    monkeypatch.setattr(runtime, "_log_secrets", set())
    yield
    logger.configure(patcher=lambda record: None)


_DG_KEY = "dummykey" * 5


def _log_plain(logger, exc):
    logger.warning(f"connection lost: {exc}")


def _log_argument(logger, exc):
    logger.warning("connection lost: {}", exc)


def _log_colors(logger, exc):
    logger.opt(colors=True).warning("<red>lost</red>: {}", exc)


def _log_exception(logger, exc):
    try:
        raise exc
    except RuntimeError:
        logger.exception("connection lost")


def _log_chained_exception(logger, exc):
    try:
        try:
            raise exc
        except RuntimeError as cause:
            raise ValueError("wrapped") from cause
    except ValueError:
        logger.exception("connection lost")


def _log_exception_with_key_only_in_a_local(logger, exc):
    headers = {"Authorization": str(exc)}
    try:
        int(headers)
    except TypeError:
        logger.exception("connection lost")


class _Headers:
    def __init__(self, text, representation):
        self._text, self._repr = text, representation

    def __str__(self):
        return self._text

    def __repr__(self):
        return self._repr


def _log_keyword(logger, exc):
    logger.warning("connection lost: {headers}", headers={"Authorization": str(exc)})


def _log_unused_keyword(logger, exc):
    logger.warning("connection lost", header=str(exc))


def _log_bound(logger, exc):
    logger.bind(headers=[("Authorization", str(exc))]).warning("connection lost")


def _log_contextualized(logger, exc):
    with logger.contextualize(headers={"Authorization": str(exc)}):
        logger.warning("connection lost")


def _log_nested(logger, exc):
    nested = {"request": [{"headers": ({"Authorization": str(exc)},)}]}
    logger.bind(ctx=nested).warning("connection lost")


def _log_exception_in_dict(logger, exc):
    logger.bind(ctx={"error": exc}, error=exc).warning("connection lost")


def _log_key_only_in_str(logger, exc):
    value = _Headers(str(exc), "<headers>")
    logger.bind(a=value, b={"h": value}, c=[value]).warning("connection lost")


def _log_key_only_in_str_in_a_tuple(logger, exc):
    logger.bind(ctx=(_Headers(str(exc), "<headers>"),)).warning("connection lost")


def _log_key_only_in_repr(logger, exc):
    logger.bind(headers=_Headers("<headers>", str(exc))).warning("connection lost")


def _log_dict_key_and_bytes(logger, exc):
    logger.bind(ctx={str(exc): 1}, raw=str(exc).encode()).warning("connection lost")


def _log_cyclic(logger, exc):
    ctx = {"error": exc}
    ctx["self"] = ctx
    logger.bind(ctx=ctx).warning("connection lost")


@pytest.mark.parametrize("sink_added", ["before", "after"])
@pytest.mark.parametrize("serialize", [False, True])
@pytest.mark.parametrize(
    "log",
    [
        _log_plain,
        _log_argument,
        _log_colors,
        _log_exception,
        _log_chained_exception,
        _log_exception_with_key_only_in_a_local,
        _log_keyword,
        _log_unused_keyword,
        _log_bound,
        _log_contextualized,
        _log_nested,
        _log_exception_in_dict,
        _log_key_only_in_str,
        _log_key_only_in_str_in_a_tuple,
        _log_key_only_in_repr,
        _log_dict_key_and_bytes,
        _log_cyclic,
    ],
)
def test_deepgram_key_never_reaches_a_log_sink(monkeypatch, log, serialize, sink_added):
    """However a log call carries the key, and whenever the sink was added."""
    from loguru import logger

    out: list[str] = []

    def add():
        def sink(message):
            # `{extra[name]}` in a format string prints the value's str().
            out.extend([message, *map(str, message.record["extra"].values())])

        # `diagnose` is loguru's default, spelled out: it prints local variables.
        return logger.add(
            sink,
            format="{message} {extra}",
            serialize=serialize,
            colorize=True,
            diagnose=True,
            level=0,
        )

    sink = add() if sink_added == "before" else None
    _build_deepgram(monkeypatch, api_key=_DG_KEY)
    sink = add() if sink is None else sink
    try:
        log(logger, RuntimeError(f"headers: {{'Authorization': 'Token {_DG_KEY}'}}"))
    finally:
        logger.remove(sink)
    text = "".join(str(m) for m in out)
    assert "lost" in text
    assert _DG_KEY not in text
    if log is _log_chained_exception:  # the traceback itself is still there
        assert "ValueError: wrapped" in text


def test_log_masking_leaves_other_values_and_the_callers_objects_alone(monkeypatch):
    from loguru import logger

    _build_deepgram(monkeypatch, api_key=_DG_KEY)
    clean = {"n": 1, "deep": [(1.5, None, True)], "error": ValueError("x")}
    headers = {"Authorization": _DG_KEY, "n": 1, "clean": clean}
    seen: list[dict] = []
    sink = logger.add(lambda m: seen.append(m.record["extra"]), level="WARNING")
    try:
        logger.bind(clean=clean, headers=headers).warning("lost")
    finally:
        logger.remove(sink)
    (extra,) = seen
    assert extra["clean"] is clean
    assert extra["headers"] == {"Authorization": "[REDACTED]", "n": 1, "clean": clean}
    assert headers["Authorization"] == _DG_KEY


class _Unprintable:
    def __str__(self):
        raise ValueError("no text")

    __repr__ = __str__


class _UnformattableError(Exception):
    @property
    def __cause__(self):
        raise ValueError("no cause")


@pytest.mark.parametrize(
    "log",
    [
        lambda logger: logger.bind(ctx={"value": _Unprintable()}).warning("lost"),
        lambda logger: logger.opt(exception=_UnformattableError()).warning("lost"),
    ],
)
def test_log_masking_never_raises_into_the_log_call(monkeypatch, log):
    from loguru import logger

    _build_deepgram(monkeypatch, api_key=_DG_KEY)
    out: list[str] = []
    sink = logger.add(out.append, format="{message} {extra}", level="WARNING")
    try:
        log(logger)
    finally:
        logger.remove(sink)
    assert len(out) == 1 and out[0].startswith("lost")


class _Quotes:
    def __init__(self, text):
        self.text = text

    def __repr__(self):
        return f"<{self.text!r}>"


@pytest.mark.parametrize("seed", ["0", "1", "2", "3"])
@pytest.mark.parametrize("order", [1, -1])
def test_overlapping_secrets_are_masked_whole(seed, order):
    """The order of a set changes with the hash seed of each process."""
    import subprocess
    import sys

    script = f"""
from onoats import runtime
secrets = ["user:p\u00e4", "user:p\u00e4/S3C@", "p\u00e4/S3C"][::{order}]
for secret in secrets:
    runtime._keep_out_of_logs(secret)
url = "http://user:p\u00e4/S3C@host:9"
print(ascii([runtime._mask_log_text(url), runtime._mask_log_value({{"a": [url]}})]))
"""
    run = subprocess.run(
        [sys.executable, "-c", script],
        env=os.environ | {"PYTHONHASHSEED": seed},
        capture_output=True,
        text=True,
        check=True,
    )
    masked = "http://[REDACTED]host:9"
    assert run.stdout.strip() == ascii([masked, {"a": [masked]}])


def test_a_secret_is_masked_as_repr_writes_it_too():
    r"""``!r`` of an error doubles each backslash of a password in it."""
    secret = "user:p\\w\u200b@"
    runtime._keep_out_of_logs(secret)
    error = ValueError(f"bad proxy http://{secret}host")
    for text in (f"{error}", f"{error!r}"):
        assert runtime._mask_log_text(text).count("[REDACTED]host") == 1
    masked = runtime._mask_log_value({"error": _Quotes(secret)})
    assert masked == {"error": "<'[REDACTED]'>"}


def test_building_deepgram_twice_does_not_stack_log_masking(monkeypatch):
    from loguru import logger

    _build_deepgram(monkeypatch, api_key=_DG_KEY)
    _build_deepgram(monkeypatch, api_key=_DG_KEY)
    assert runtime._log_secrets == {_DG_KEY}
    assert logger._core.patcher is runtime._mask_log_secrets


def test_failed_deepgram_connection_does_not_log_the_key(monkeypatch):
    """pipecat 1.19+ opens the websocket itself, key in a header, and logs any
    error from it. pipecat redacts only a labelled key (`Authorization: ...`), so
    the error here quotes the header's value alone."""
    import asyncio

    from loguru import logger

    require_own_websocket()
    service = _build_deepgram_service(monkeypatch, api_key=_DG_KEY)
    sent: list[dict] = []

    async def _refused(url, *, additional_headers, **kwargs):
        sent.append(additional_headers)
        raise ConnectionError(f"refused {additional_headers['Authorization']}")

    monkeypatch.setattr(service, "_websocket_connect", _refused)
    out: list[str] = []
    sink = logger.add(lambda m: out.append(str(m)), level=0)
    try:
        asyncio.run(service._connect_websocket())
    finally:
        logger.remove(sink)
    text = "".join(out)
    assert sent == [{"Authorization": f"Token {_DG_KEY}"}]
    assert "refused Token [REDACTED]" in text
    assert _DG_KEY not in text


def test_refused_deepgram_handshake_does_not_log_the_key(monkeypatch):
    """The real pipecat and SDK path before pipecat 1.19: the SDK puts the request
    headers, with the key, in its error, and pipecat logs that error."""
    import asyncio

    from loguru import logger

    # Not "is the SDK installed": `uv run` keeps it when it upgrades pipecat.
    if OWN_WEBSOCKET:
        pytest.skip("pipecat 1.19+ does not use the SDK")
    service = _build_deepgram_service(monkeypatch, api_key=_DG_KEY)
    from deepgram.listen.v1 import client as dg_client

    class _Refused:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            raise dg_client.InvalidWebSocketStatus(503, {})

        async def __aexit__(self, *a):
            return None

    monkeypatch.setattr(dg_client, "websockets_client_connect", _Refused)
    out: list[str] = []
    sink = logger.add(lambda m: out.append(str(m)), level="DEBUG")

    async def _connect():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(service._connection_handler(), 0.3)

    try:
        asyncio.run(_connect())
    finally:
        logger.remove(sink)
    text = "".join(out)
    assert "Connection lost" in text and "Authorization" in text
    assert _DG_KEY not in text


@pytest.mark.parametrize(
    ("model", "field", "sent_count"),
    # Each byte counts as a token, so 10-byte terms: 500 / 10 = 50.
    [("nova-3", "keyterm", 50), ("nova-2", "keywords", 100)],
)
def test_deepgram_vocabulary_is_capped_in_order(model, field, sent_count):
    from loguru import logger

    terms = [f"term{i:06d}" for i in range(150)]
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    try:
        assert (
            runtime._deepgram_settings(model, "en", terms)[field] == terms[:sent_count]
        )
        assert (
            runtime._deepgram_settings(model, "en", terms[:sent_count])[field]
            == terms[:sent_count]
        )
    finally:
        logger.remove(sink)
    assert len(messages) == 1
    assert f"first {sent_count} of 150" in messages[0]


@pytest.mark.parametrize("service", ["whisper", "websocket", "deepgram"])
def test_a_deepgram_key_pasted_elsewhere_is_never_shown(monkeypatch, service):
    """Whatever the service: the key is in the settings, so it can be in the wrong one."""
    from loguru import logger

    from onoats.config import OnoatsConfig

    monkeypatch.setenv("STT_SERVICE", service)
    monkeypatch.setenv("DEEPGRAM_API_KEY", _DG_KEY + " ")
    monkeypatch.setenv("STT_MODEL", _DG_KEY)
    monkeypatch.setenv("STT_WS_URI", f"ws://localhost:1/{_DG_KEY}")
    # This one is quoted in a warning before the label is built.
    monkeypatch.setenv("ONOATS_DIARIZATION", _DG_KEY)
    monkeypatch.setattr("onoats.config._warned_diarization_values", set())
    monkeypatch.setattr(runtime, "_mlx_available", lambda: True)
    out: list[str] = []
    sink = logger.add(lambda m: out.append(str(m)), level=0)
    try:
        snapshot = runtime.RecorderSessionConfig.capture(OnoatsConfig(raw={}))
        out.append(snapshot.display_label)
        out.append(runtime.stt_banner(snapshot))
        out.append(runtime.stt_banner(OnoatsConfig(raw={})))
        if service == "whisper":
            runtime._whisper_model(snapshot)
            assert any("model name is unknown" in text for text in out)
    finally:
        logger.remove(sink)
    assert not [text for text in out if _DG_KEY in text]
