"""Two Whisper services must never decode at the same time (MLX is not safe there)."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
import types

import pytest

from onoats import runtime
from onoats.config import OnoatsConfig
from onoats.stt.whisper_mlx import serialize_mlx_whisper


class _Decoder:
    """Stands in for ``mlx_whisper.transcribe`` and records overlapping calls."""

    def __init__(self) -> None:
        self.calls = self.running = self.peak = 0
        self._lock = threading.Lock()

    def __call__(self, audio, **kwargs):
        with self._lock:
            self.calls += 1
            self.running += 1
            self.peak = max(self.peak, self.running)
        time.sleep(0.05)
        with self._lock:
            self.running -= 1
        if audio is None:
            raise ValueError("bad audio")
        return {"segments": [{"text": "hi", "no_speech_prob": 0.0}]}


@pytest.fixture
def fake_mlx(monkeypatch):
    decoder = _Decoder()
    module = types.ModuleType("mlx_whisper")
    module.transcribe = lambda audio, **kwargs: decoder(audio, **kwargs)
    monkeypatch.setitem(sys.modules, "mlx_whisper", module)
    return module, decoder


def _call_from_threads(module, count: int) -> None:
    threads = [
        threading.Thread(target=module.transcribe, args=(b"",)) for _ in range(count)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert not any(t.is_alive() for t in threads)


def test_calls_overlap_without_the_lock(fake_mlx):
    """The harness can see an overlap, so the test below is not vacuous."""
    module, decoder = fake_mlx
    _call_from_threads(module, 3)
    assert decoder.peak > 1


def test_calls_never_overlap(fake_mlx):
    module, decoder = fake_mlx
    serialize_mlx_whisper()
    _call_from_threads(module, 3)
    assert (decoder.calls, decoder.peak) == (3, 1)


def test_repeating_it_does_not_wrap_twice(fake_mlx):
    """A second wrap would take the lock twice in one thread and hang."""
    module, _ = fake_mlx
    serialize_mlx_whisper()
    once = module.transcribe
    serialize_mlx_whisper()
    assert module.transcribe is once


def test_a_failed_decode_releases_the_lock(fake_mlx):
    module, _ = fake_mlx
    serialize_mlx_whisper()
    with pytest.raises(ValueError, match="bad audio"):
        module.transcribe(None)
    _call_from_threads(module, 1)


@pytest.mark.skipif(
    not runtime._mlx_available(), reason="needs MLX Whisper (Apple Silicon)"
)
def test_the_recorders_two_services_never_decode_together(monkeypatch):
    """The real pipecat class, built as the recorder builds it for each side."""
    import mlx_whisper

    decoder = _Decoder()
    monkeypatch.setattr(
        mlx_whisper, "transcribe", lambda audio, **kwargs: decoder(audio, **kwargs)
    )
    monkeypatch.setenv("STT_SERVICE", "whisper")
    cfg = OnoatsConfig(raw={})

    async def decode(service):
        return [f async for f in service.run_stt(b"\0\0" * 1600)]

    async def both():
        services = [
            (await runtime._create_stt_service(config=cfg)).service for _ in range(2)
        ]
        await asyncio.gather(*(decode(s) for s in services))
        return services

    services = asyncio.run(both())
    assert {type(s).__name__ for s in services} == {"WhisperSTTServiceMLX"}
    assert (decoder.calls, decoder.peak) == (2, 1)
