"""The recorder's VAD: speech that is still open at Stop ends there.

A segmented STT service transcribes a segment when the VAD reports its end, and
throws away what it holds if the session ends first. So this processor reports the
end of open speech itself when the ``EndFrame`` arrives, just ahead of it. To the
rest of the pipeline that is an ordinary VAD stop.

What it guarantees, for each start it has reported:

- exactly one stop, whether the VAD, its idle timer or the ``EndFrame`` ends it;
- on ``EndFrame``, the stop comes after all audio that came before the ``EndFrame``
  and before the ``EndFrame`` itself. VAD frames and audio are both system frames,
  which every processor handles in order and ahead of an ``EndFrame``;
- nothing after the ``EndFrame``: the transport still sends a little audio then.

Speech that the VAD has not confirmed yet (its first 0.2 s) has no start, so it gets
no stop. A ``CancelFrame`` ends no speech: a cancel drops what is not transcribed.
"""

from __future__ import annotations

from typing import Any

from pipecat.frames.frames import (
    EndFrame,
    Frame,
    InputAudioRawFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.processors.frame_processor import FrameDirection


class RecorderVADProcessor(VADProcessor):
    """``VADProcessor`` that ends open speech when the session ends."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._speech_open = False
        self._ended = False

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        if self._ended and isinstance(frame, InputAudioRawFrame):
            return
        if isinstance(frame, EndFrame):
            # Set first: audio is analysed on another task, and what that finds from
            # here on must add no start or second stop.
            self._ended = True
            if self._speech_open:
                self._speech_open = False
                # No stop_secs: unlike the VAD's own stop, it follows no silence.
                await super().broadcast_frame(VADUserStoppedSpeakingFrame)
        await super().process_frame(frame, direction)

    async def broadcast_frame(self, frame_cls: type[Frame], **kwargs: Any) -> None:
        """Every VAD frame leaves through here, so this knows if speech is open."""
        if frame_cls in (VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame):
            if self._ended:
                return
            self._speech_open = frame_cls is VADUserStartedSpeakingFrame
        await super().broadcast_frame(frame_cls, **kwargs)
