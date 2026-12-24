"""Segment-sample spans for VAD-segmented STT services (them-channel diarization).

:class:`SegmentSpanMixin` is the one owner of the span queue and of the frame
attributes the ``DiarizationLabeler`` reads. List it BEFORE the pipecat
``SegmentedSTTService`` class in the bases.

A service that inherits pipecat's ``run_stt`` needs nothing else. One that
defines its own calls :meth:`SegmentSpanMixin._take_segment_span` when it starts
and :meth:`SegmentSpanMixin._stamp_segment_span` on each frame it builds.
"""

from __future__ import annotations

from collections import deque
from collections.abc import AsyncGenerator
from typing import NamedTuple

from loguru import logger
from pipecat.frames.frames import (
    AudioRawFrame,
    Frame,
    StartFrame,
    STTMuteFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection

from onoats.stt.diarization_timeline import SAMPLE_RATE_HZ, SampleCounter

SEGMENT_START_ATTR = "onoats_segment_start_sample"
SEGMENT_END_ATTR = "onoats_segment_end_sample"
#: Where the audio that was transcribed begins: at the start above or before it.
SEGMENT_AUDIO_START_ATTR = "onoats_segment_audio_start_sample"

#: How much audio from before the VAD start pipecat puts into a segment, at most.
#: pipecat has no public name for it; ``tests/test_segment_spans.py`` measures it.
PRE_SPEECH_SEC = 1.0


class SegmentSpan(NamedTuple):
    """One segment on the sample clock. ``start`` and ``end`` are the VAD's."""

    start: int
    end: int
    audio_start: int


class SegmentSpanMixin:
    """Queue one sample span per VAD stop and stamp it on the transcript."""

    def __init__(self, *args, stamp_segment_samples: bool = False, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # Segment-sample stamping (them-channel diarization; system arm only).
        # ``_sample_counter`` is the same helper the upstream feeder uses, so
        # both count the 16 kHz sample clock identically. ``_span_queue`` holds
        # one entry per segment pipecat will hand to ``run_stt``, in VAD-stop
        # order: pipecat 1.3.0-1.8.x run ``run_stt`` INLINE inside
        # ``process_frame(VADUserStoppedSpeakingFrame)`` (so the queue never
        # holds more than one), 1.9+ queue the segment and ONE task drains the
        # queue in order. Either way segments reach ``run_stt`` in the order
        # their VAD-stops were seen, so the entry is appended BEFORE delegating
        # the frame to ``super()`` and popped at the head of ``run_stt``. An
        # entry is ``None`` when the segment must go unstamped; it is kept so
        # later segments stay aligned.
        self._stamp_segment_samples = stamp_segment_samples
        self._sample_counter = SampleCounter()
        self._vad_start_sample: int | None = None
        # Where the audio of the next segment can begin at the earliest. pipecat
        # empties its buffer at every VAD stop, and keeps no audio while muted.
        self._kept_from = 0
        self._audio_start_sample = 0
        self._span_queue: deque[SegmentSpan | None] = deque()

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        count_before: int | None = None
        if self._stamp_segment_samples:
            count_before = self._track_segment_span(frame)
        await super().process_frame(frame, direction)
        if count_before is not None:
            self._drop_span_of_empty_segment(count_before)

    def _drop_span_of_empty_segment(self, count_before: int) -> None:
        """Undo this stop's span when pipecat 1.18+ queued no segment for it.

        A stop with no audio kept (a turn spoken while muted) returns early
        after decrementing ``_segment_count``, so no ``run_stt`` call will pop
        the span appended for it and every later span would pair with the
        wrong segment. ``segmented_stt_orders_spans`` accepts only that exact
        two-statement guard, so the decrement is the signal. The span is the
        queue's tail: it was appended last, and a consumer only pops the head,
        so it is still there unless its own segment ran. Older pipecat never
        decrements, so this is a no-op there.
        """
        if getattr(self, "_segment_count", count_before) < count_before:
            if self._span_queue:
                self._span_queue.pop()

    def _track_segment_span(self, frame: Frame) -> int | None:
        """Count samples and queue the VAD span BEFORE ``super()`` runs.

        The entry must be appended here, ahead of ``super().process_frame``:
        on pipecat <= 1.8 that call runs ``run_stt`` inline for a VAD-stop
        frame, so an entry appended afterwards would be missing when
        ``run_stt`` pops it.

        Returns pipecat's segment count when this call appended a span for a
        VAD stop (so ``process_frame`` can undo it, see
        :meth:`_drop_span_of_empty_segment`), else ``None``.
        """
        counter = self._sample_counter
        if isinstance(frame, StartFrame):
            counter.reset()
            self._vad_start_sample = None
            self._kept_from = 0
            self._span_queue.clear()
        elif isinstance(frame, AudioRawFrame):
            counter.add_pcm16_bytes(len(frame.audio))
        elif isinstance(frame, STTMuteFrame):
            self._kept_from = counter.samples
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            if self._vad_start_sample is not None:
                # pipecat keeps decoding from the FIRST start while the user is
                # still "speaking"; keep that start so the stamp is not narrower
                # than the decoded audio.
                logger.error(
                    f"{self.name}: VAD start while a span is already open; "
                    "keeping the first start"
                )
            else:
                self._vad_start_sample = counter.samples
                if getattr(self, "is_muted", False):
                    self._kept_from = counter.samples
                self._audio_start_sample = max(
                    self._kept_from,
                    counter.samples - int(PRE_SPEECH_SEC * SAMPLE_RATE_HZ),
                )
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            start, self._vad_start_sample = self._vad_start_sample, None
            end = self._kept_from = counter.samples
            if not getattr(self, "is_usable", True):
                # pipecat 1.9+ drops the segment of a service that can no
                # longer work: no run_stt call will pop an entry.
                return None
            if start is None:
                logger.error(
                    f"{self.name}: VAD stop without a recorded VAD start; "
                    "leaving this segment unstamped"
                )
                self._span_queue.append(None)
            else:
                self._span_queue.append(
                    SegmentSpan(start, end, self._audio_start_sample)
                )
            return getattr(self, "_segment_count", None)
        return None

    def _take_segment_span(self) -> SegmentSpan | None:
        """Pop the span of the segment whose ``run_stt`` is starting."""
        if not self._stamp_segment_samples:
            return None
        if not self._span_queue:
            logger.error(
                f"{self.name}: run_stt found no pending VAD span; "
                "transcription will be unstamped"
            )
            return None
        return self._span_queue.popleft()

    def _drop_pending_spans(self) -> int:
        """Drop the spans no ``run_stt`` has taken, and return how many there were.

        Stamping ends here: a segment that still ran would take a later one's span.
        """
        dropped = len(self._span_queue)
        self._span_queue.clear()
        self._stamp_segment_samples = False
        return dropped

    def _stamp_segment_span(self, frame: Frame, span: SegmentSpan | None) -> None:
        if span is not None:
            setattr(frame, SEGMENT_START_ATTR, span.start)
            setattr(frame, SEGMENT_END_ATTR, span.end)
            setattr(frame, SEGMENT_AUDIO_START_ATTR, span.audio_start)

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame, None]:
        # Taken before delegating, so a segment that yields nothing or raises
        # still consumes its own span.
        span = self._take_segment_span()
        async for frame in super().run_stt(audio):
            if isinstance(frame, TranscriptionFrame):
                self._stamp_segment_span(frame, span)
            yield frame
