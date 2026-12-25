"""Unit coverage for the graceful shutdown helper.

``stop_pipeline_for_shutdown`` is the transcript-preserving half of shutdown:
it queues an EndFrame (``stop_when_done``) so an in-flight STT segment can land
before the terminal flush, and only hard-cancels if the drain stalls past its
timeout or a second Ctrl+C forces exit. These tests pin that control flow with a
fake task — they do NOT exercise a real pipecat pipeline, so they verify the
orchestration, not that an EndFrame actually drains the local-audio transport
(that needs a hardware run).
"""

from __future__ import annotations

import asyncio

import pytest

from onoats.runtime import _env_float, stop_pipeline_for_shutdown, wait_or_force


class FakeTask:
    """Stand-in for a pipecat PipelineTask exposing the methods the helper uses."""

    def __init__(self, *, finished: bool = False):
        self._finished = finished
        self.stop_called = False
        self.cancel_called = False

    def has_finished(self) -> bool:
        return self._finished

    async def stop_when_done(self) -> None:
        # Real stop_when_done only queues an EndFrame and returns immediately;
        # the pipeline finishes later. Mirror that — do NOT set _finished here.
        self.stop_called = True

    async def cancel(self) -> None:
        self.cancel_called = True
        self._finished = True

    def finish_now(self) -> None:
        self._finished = True


def test_already_finished_is_a_noop():
    task = FakeTask(finished=True)

    async def scenario():
        # force_exit_event is never touched on this path, so a bare Event is fine.
        await stop_pipeline_for_shutdown(task, asyncio.Event())

    asyncio.run(scenario())
    assert task.stop_called is False
    assert task.cancel_called is False


def test_drain_completes_without_cancel():
    """Pipeline finishes during the drain window -> no hard cancel."""
    task = FakeTask()

    async def scenario():
        force_exit = asyncio.Event()
        # Simulate the pipeline draining shortly after the EndFrame is queued.
        asyncio.get_running_loop().call_later(0.1, task.finish_now)
        await stop_pipeline_for_shutdown(task, force_exit, drain_timeout_sec=5.0)

    asyncio.run(scenario())
    assert task.stop_called is True
    assert task.cancel_called is False


def test_drain_timeout_falls_back_to_cancel():
    """Drain that never finishes hard-cancels once the timeout elapses."""
    task = FakeTask()

    async def scenario():
        await stop_pipeline_for_shutdown(task, asyncio.Event(), drain_timeout_sec=0.1)

    asyncio.run(scenario())
    assert task.stop_called is True
    assert task.cancel_called is True


@pytest.mark.parametrize(
    ("finishes", "forced", "calls"),
    [
        ("before", False, 0),
        ("draining", False, 0),
        ("after-timeout", False, 0),
        ("after-force", "draining", 1),
        ("after-force", "after-timeout", 1),
        ("after-force", "before", 1),
    ],
)
def test_on_force_is_called_once_for_a_force_exit_until_the_pipeline_ends(
    finishes, forced, calls
):
    class _KeepsRunning(FakeTask):
        async def cancel(self) -> None:  # pipecat's waits behind the EndFrame
            self.cancel_called = True

    task = _KeepsRunning(finished=finishes == "before")
    called: list[bool] = []

    def on_force():
        called.append(task.has_finished())
        task.finish_now()

    async def scenario():
        force = asyncio.Event()
        loop = asyncio.get_running_loop()
        at = {"before": 0, "draining": 0.05, "after-timeout": 0.4}
        if forced == "before":
            force.set()
        elif forced:
            loop.call_later(at[forced], force.set)
        elif finishes in at:
            loop.call_later(at[finishes], task.finish_now)
        await asyncio.wait_for(
            stop_pipeline_for_shutdown(
                task, force, drain_timeout_sec=0.2, on_force=on_force
            ),
            5,
        )

    asyncio.run(scenario())
    assert called == [False] * calls
    assert task.cancel_called is (forced is not False or finishes == "after-timeout")


def test_force_exit_during_drain_cancels_immediately():
    """A second Ctrl+C (force_exit_event) short-circuits the drain wait."""
    task = FakeTask()

    async def scenario():
        force_exit = asyncio.Event()
        asyncio.get_running_loop().call_later(0.05, force_exit.set)
        # Generous drain timeout so the test only passes if force_exit is what
        # wakes the wait, not the timeout.
        await asyncio.wait_for(
            stop_pipeline_for_shutdown(task, force_exit, drain_timeout_sec=30.0),
            timeout=5.0,
        )

    asyncio.run(scenario())
    assert task.stop_called is True
    assert task.cancel_called is True


def test_wait_or_force_does_not_join_cancellation_resistant_work(monkeypatch):
    """The force boundary returns even when the cancelled task keeps running."""
    from onoats import runtime

    monkeypatch.setattr(runtime, "SHUTDOWN_CANCEL_TIMEOUT_SEC", 0.01)

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        async def resistant():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release.wait()

        force_exit = asyncio.Event()
        operation = asyncio.create_task(resistant())
        await started.wait()
        force_exit.set()
        await asyncio.wait_for(
            wait_or_force(operation, "resistant fixture", force_exit_event=force_exit),
            timeout=0.2,
        )
        assert not operation.done()
        release.set()
        await operation

    asyncio.run(scenario())


def test_wait_or_force_propagates_completed_task_failure():
    async def scenario():
        async def fails():
            raise RuntimeError("fixture failure")

        with pytest.raises(RuntimeError, match="fixture failure"):
            await wait_or_force(
                fails(), "failing fixture", force_exit_event=asyncio.Event()
            )

    asyncio.run(scenario())


def test_env_float_clamps_negative(monkeypatch):
    """A negative timeout would make asyncio.wait fire immediately and defeat
    the drain; _env_float clamps it up to the floor instead."""
    monkeypatch.setenv("ONOATS_TEST_FLOAT", "-1")
    assert _env_float("ONOATS_TEST_FLOAT", 8.0, min_value=0.0) == 0.0


def test_env_float_falls_back_on_garbage(monkeypatch):
    """A non-numeric value falls back to the default rather than crashing."""
    monkeypatch.setenv("ONOATS_TEST_FLOAT", "not-a-number")
    assert _env_float("ONOATS_TEST_FLOAT", 8.0, min_value=0.0) == 8.0


def test_env_float_passes_valid_value(monkeypatch):
    monkeypatch.setenv("ONOATS_TEST_FLOAT", "3.5")
    assert _env_float("ONOATS_TEST_FLOAT", 8.0, min_value=0.0) == 3.5
