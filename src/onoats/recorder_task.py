"""The pipeline task both recorders run, which knows when the session has given up.

Queued speech is still worth transcribing while a pipeline drains, and no longer
once the session has given up on it. pipecat does not tell the STT services in
time: a CancelFrame waits behind an unfinished EndFrame, and each input transport
closes itself (up to a second for the socket one) before it passes the frame on.
So this task tells them itself, by calling ``abandon_waiting_decodes`` on every
service that has it. Only the MLX Whisper service does.

There are two triggers:

- A CancelFrame is queued. Every way pipecat cancels a pipeline does that:
  ``cancel()``, the runner being cancelled, and a fatal error that reached the task.
- A fatal ErrorFrame is pushed anywhere in the pipeline. While an EndFrame is on
  its way through, ``ParallelPipeline`` keeps errors back until both sides have
  finished everything they had queued, so the task learns of the error too late.
"""

from __future__ import annotations

from collections.abc import Callable

from pipecat.frames.frames import CancelFrame, ErrorFrame, Frame
from pipecat.observers.base_observer import BaseObserver, FramePushed
from pipecat.pipeline.task import PipelineTask
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor


def _abandon_waiting_decodes(processor: FrameProcessor) -> None:
    abandon = getattr(processor, "abandon_waiting_decodes", None)
    if abandon is not None:
        abandon()
    for child in processor.processors:
        _abandon_waiting_decodes(child)


class _FatalErrorObserver(BaseObserver):
    def __init__(self, on_fatal_error: Callable[[], None]) -> None:
        super().__init__()
        self._on_fatal_error = on_fatal_error

    async def on_push_frame(self, data: FramePushed) -> None:
        if isinstance(data.frame, ErrorFrame) and data.frame.fatal:
            self._on_fatal_error()


class RecorderPipelineTask(PipelineTask):
    """A ``PipelineTask`` that starts no queued decode once it is given up on."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.add_observer(_FatalErrorObserver(self._give_up))

    async def queue_frame(
        self, frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM
    ) -> None:
        if isinstance(frame, CancelFrame):
            self._give_up()
        await super().queue_frame(frame, direction)

    def _give_up(self) -> None:
        _abandon_waiting_decodes(self.pipeline)
