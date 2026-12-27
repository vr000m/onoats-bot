"""Shared pytest fixtures.

The single-instance lock (`onoats.runtime._instance_lock_fd`) is held for the
recorder's whole process lifetime — in production the kernel releases it on exit,
so there is no teardown release call. But pytest runs every test in ONE process,
so a test that acquires the lock (directly, via `_write_pid_file`, or by driving
the socket supervisor) would otherwise leak the held fd into the next test and,
because acquisition is idempotent (already-held → no-op), silently suppress the
next test's acquire. Release it after every test so each starts from a clean slot.
"""

from __future__ import annotations

import sys

import pytest


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown():
    """No test may leave PyAudio imported: later ones assert that it never was.

    One that stubs the PortAudio transport must stub ``require_portaudio`` too, which
    also lets it run where PyAudio is not installed. Checked after every fixture's own
    teardown, so a fake one that ``monkeypatch`` installed is gone by then.
    """
    result = yield
    if sys.modules.pop("pyaudio", None) is not None:
        pytest.fail("the test imported PyAudio and left it in sys.modules")
    return result


@pytest.fixture(autouse=True)
def _release_instance_lock_after_each():
    yield
    from onoats.runtime import _release_instance_lock

    _release_instance_lock()


@pytest.fixture(autouse=True)
def _no_stt_check_at_start(monkeypatch):
    """The check contacts Deepgram or downloads a model; a test must do neither.

    ``tests/test_stt_start_check.py`` puts the real one back.
    """
    from onoats import runtime

    async def passed(cfg, *, on_wait=None):
        return None

    monkeypatch.setattr(runtime, "check_stt_at_start", passed)
