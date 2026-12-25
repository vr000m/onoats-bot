"""Deepgram for a recorder: keep reconnecting, and say when it is down.

pipecat 1.19 gives up on a connection after three or four failed attempts (an
outage of about ten seconds), marks the service unusable and ends its receive
loop. A bot can then switch service; a recorder would go on with no transcript
for the rest of the session. Here only an error pipecat classes as permanent
(a rejected key, model or request) ends the retries. The next attempt starts at
most 10 s after a failed one, or 30 s if Deepgram asked for that long a wait in a
``Retry-After`` given in seconds (pipecat ignores one given as a date).

onoats needs pipecat 1.19 or newer. Checks for older versions are still in the
code, but no supported install reaches them.

It imports pipecat's Deepgram service, so import it only when Deepgram is the
chosen service.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable

from loguru import logger
from pipecat.frames.frames import EndFrame, Frame, VADUserStoppedSpeakingFrame
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.deepgram.stt import DeepgramSTTService
from websockets import exceptions as _ws_exceptions
from websockets.protocol import State

from onoats.stt.connection_events import (
    SttConnectionEvent,
    SttConnectionReason,
    SttConnectionState,
)
from onoats.stt.deepgram_models import pipecat_connects_to_deepgram

# websockets before 15, which pipecat allows, has no proxy support.
_PROXY_ERROR = getattr(_ws_exceptions, "ProxyError", ())

# Pause between rounds of pipecat's own attempts, which back off by 4-10 s each.
# It also paces a server that accepts each connection and drops it at once.
RETRY_PAUSE_SEC = 5.0

# How long a new connection must last before it is reported as ready.
SETTLE_SEC = 1.0

# How long a Stop still waits for the last words after Deepgram was asked for them.
# Deepgram answers in about 0.05 s.
LAST_WORDS_SEC = 2.0

# How long the check at Start waits for Deepgram before recording starts anyway.
CHECK_TIMEOUT_SEC = 5.0


class RecorderDeepgramSTTService(DeepgramSTTService):
    """``DeepgramSTTService`` that retries for as long as the session runs.

    ``on_connection_event`` gets an :class:`SttConnectionEvent` for each connection
    that lasts, drop, failed attempt and permanent rejection. An event repeats:
    every failed attempt reports.

    pipecat asks Deepgram for the last words when the VAD reports the end of speech,
    but at a Stop it stops listening before they arrive. So :meth:`stop` waits for
    them first, for at most ``LAST_WORDS_SEC`` after that request was sent. (A stop
    cannot begin during the send: pipecat handles a VAD stop to its end before it
    takes up the ``EndFrame``.) It ends the wait early only once every request on the
    connection has its answer. An answer does not name its request, so they are
    counted, and time says nothing: a late answer looks like a missing one. Deepgram
    may leave a request unanswered. A Stop soon after speech then waits until the
    limit for as long as that connection lasts, because ending too early would lose
    words.
    """

    # At its limit pipecat stops recording the wait before the next handshake,
    # Retry-After included, because it expects no further one.
    _connect_max_failures = math.inf

    def __init__(
        self,
        *,
        on_connection_event: Callable[[SttConnectionEvent], None] | None = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._last_words = asyncio.Event()
        self._last_words_due = 0.0
        self._answers_due = 0
        self._asked_on = None  # the connection they are due on
        self._asked = False  # the VAD stop being handled led to a request
        self._no_credit = False
        self._retry_summary = None
        self._settling = None
        if on_connection_event is None:
            return

        def _failed_attempt(service, error) -> None:
            if error is not service._retry_summary:
                # pipecat 1.3 errors carry no category.
                category = getattr(error, "category", None)
                service._no_credit = getattr(category, "name", None) == "QUOTA"

        def _down(service, *_args) -> None:
            service._settling = None
            # Read when the handler runs: pipecat settles usability first, then
            # reports the same failure through on_connection_error.
            if not getattr(service, "is_usable", True):
                event = SttConnectionEvent(SttConnectionState.FAILED)
            else:
                event = SttConnectionEvent(
                    SttConnectionState.RECOVERING,
                    reason=(
                        SttConnectionReason.NO_CREDIT if service._no_credit else None
                    ),
                )
            on_connection_event(event)

        def _disconnected(service, *_args) -> None:
            # pipecat fires this before each reconnect attempt, which can hang for
            # 10 s on a dead network, and also when the session ends.
            if not getattr(service, "_disconnecting", False):
                _down(service)

        async def _connected(service) -> None:
            service._no_credit = False
            ws = service._settling = service._websocket
            if ws is None:
                return
            # pipecat reports the handshake; a server can still close at once.
            # A stop closes the connection too, which ends this wait.
            try:
                await asyncio.wait_for(ws.wait_closed(), SETTLE_SEC)
            except TimeoutError:
                pass
            # Closed: the drop is about to be reported. Not settling: it was.
            if service._settling is ws and ws.state is State.OPEN:
                on_connection_event(SttConnectionEvent(SttConnectionState.READY))

        def _usable_changed(service, usable: bool) -> None:
            if not usable:
                _down(service)

        self.add_event_handler("on_error", _failed_attempt)
        self.add_event_handler("on_connected", _connected)
        self.add_event_handler("on_disconnected", _disconnected)
        self.add_event_handler("on_connection_error", _down)
        if hasattr(self, "set_usable"):  # pipecat 1.3 has neither
            self.add_event_handler("on_usable_changed", _usable_changed)

    def request_finalize(self) -> None:
        if self._websocket is not self._asked_on:
            # What the old connection still owed cannot come over this one.
            self._asked_on = self._websocket
            self._answers_due = 0
        self._answers_due += 1
        self._last_words.clear()
        self._asked = True
        super().request_finalize()

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        if not isinstance(frame, VADUserStoppedSpeakingFrame):
            await super().process_frame(frame, direction)
            return
        self._asked = False
        await super().process_frame(frame, direction)
        # Not in request_finalize: pipecat calls that before the send, which can take
        # seconds. A send that failed raised: its connection is gone, and no answer
        # can come.
        if self._asked:
            self._last_words_due = asyncio.get_running_loop().time() + LAST_WORDS_SEC

    def confirm_finalize(self) -> None:
        self._answers_due = max(0, self._answers_due - 1)
        super().confirm_finalize()

    async def _on_message(self, message: dict) -> None:
        await super()._on_message(message)
        # Not before its words are pushed: a Stop that waits here ends this task.
        if not self._answers_due:
            self._last_words.set()

    async def stop(self, frame: EndFrame) -> None:
        try:
            async with asyncio.timeout_at(self._last_words_due):
                await self._last_words.wait()
        except TimeoutError:
            pass  # no speech lately, or an answer is missing
        await super().stop(frame)

    async def _report_error(self, error, force_treat_as_permanent: bool = False):
        # The flag means "out of attempts". An error that is permanent in itself
        # still makes the service unusable, through its category. pipecat's retry
        # loop reports here after the attempt has already reported the cause.
        self._retry_summary = error
        await super()._report_error(error)

    async def _receive_task_handler(self, report_error):
        while True:
            await super()._receive_task_handler(report_error)
            if self._disconnecting or not self.is_usable:
                return
            logger.warning(
                f"{self}: still disconnected, trying again in {RETRY_PAUSE_SEC:g}s"
            )
            await asyncio.sleep(RETRY_PAUSE_SEC)
            self._quick_failure_tracker.reset()
            # No connection: the loop above starts with a reconnect.
            self._websocket = None


class _CheckDeepgramSTTService(DeepgramSTTService):
    """Opens one connection outside a pipeline and keeps the error."""

    failure: Exception | None = None

    async def push_error(self, error_msg, exception=None, **_kwargs):
        self.failure = exception


async def refused_at_start(
    *, api_key: str, settings: dict, sample_rate: int
) -> int | None:
    """The HTTP status if Deepgram refuses this key or request for good, else None.

    It opens the live stream, so it does not test the pre-recorded requests of the
    diarized them side. None also covers everything that can clear up by itself (no
    network, no answer in time, no credit, a busy server) and an HTTP proxy that
    refuses, which is not Deepgram's answer: the recording starts, and its own
    retries and warning take over.
    """
    if not pipecat_connects_to_deepgram():
        return None
    from pipecat.utils.errors import (
        classify_http_exception,
        extract_http_status_code,
    )

    probe = None
    try:
        probe = _CheckDeepgramSTTService(
            api_key=api_key, settings=DeepgramSTTService.Settings(**settings)
        )
        # A pipeline sets this when it starts.
        probe._sample_rate = sample_rate
        async with asyncio.timeout(CHECK_TIMEOUT_SEC):
            await probe._connect_websocket()
            if probe._websocket is not None:
                await probe._websocket.close()
            elif probe.failure is None:  # the base class's method, which does nothing
                raise AttributeError("_connect_websocket")
        if isinstance(probe.failure, (AttributeError, TypeError)):
            raise probe.failure  # pipecat caught it: a renamed name, no answer
    except TimeoutError:
        return None
    except Exception as exc:
        # A pipecat that renamed a private name used here is no refusal: the
        # recording starts, and its own retries and warning take over. The type
        # only, since the text can quote the request.
        logger.warning(
            f"Deepgram: the check at Start could not run ({type(exc).__name__}); "
            "starting the recording anyway"
        )
        return None
    finally:
        # A close that was cut short (out of time, a Stop) leaves the connection open.
        transport = getattr(getattr(probe, "_websocket", None), "transport", None)
        if transport is not None:
            transport.abort()
    if (
        probe.failure is None
        or isinstance(probe.failure, _PROXY_ERROR)
        or not classify_http_exception(probe.failure).is_permanent
    ):
        return None
    return extract_http_status_code(probe.failure)
