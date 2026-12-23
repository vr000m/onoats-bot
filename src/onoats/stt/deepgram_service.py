"""Deepgram for a recorder: keep reconnecting, and say when it is down.

pipecat 1.19 gives up on a connection after three or four failed attempts (an
outage of about ten seconds), marks the service unusable and ends its receive
loop. A bot can then switch service; a recorder would go on with no transcript
for the rest of the session. Here only an error pipecat classes as permanent
(a rejected key, model or request) ends the retries.

Before 1.19 pipecat ran Deepgram through its SDK in one connection task, and the
overrides below are never called: that version keeps its own retry limit, and
only its giving up is reported.

A leaf: no ``onoats`` imports. It imports pipecat's Deepgram service, so import
it only when Deepgram is the chosen service.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from enum import Enum

from loguru import logger
from pipecat.services.deepgram.stt import DeepgramSTTService

# Pause between rounds of pipecat's own attempts, which back off by 4-10 s each.
# It also paces a server that accepts each connection and drops it at once.
RETRY_PAUSE_SEC = 5.0


class DeepgramState(Enum):
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"
    REJECTED = "rejected"


class RecorderDeepgramSTTService(DeepgramSTTService):
    """``DeepgramSTTService`` that retries for as long as the session runs.

    ``on_state`` gets a :class:`DeepgramState` for each connection, drop, failed
    attempt and permanent rejection. A state repeats: every failed attempt reports.
    """

    def __init__(
        self, *, on_state: Callable[[DeepgramState], None] | None = None, **kwargs
    ):
        super().__init__(**kwargs)
        if on_state is None:
            return

        def _down(service, *_args) -> None:
            # Read when the handler runs: pipecat settles usability first, then
            # reports the same failure through on_connection_error.
            usable = getattr(service, "is_usable", True)
            on_state(DeepgramState.RECONNECTING if usable else DeepgramState.REJECTED)

        def _disconnected(service, *_args) -> None:
            # pipecat fires this before each reconnect attempt, which can hang for
            # 10 s on a dead network, and also when the session ends.
            if not getattr(service, "_disconnecting", False):
                _down(service)

        def _connected(*_args) -> None:
            on_state(DeepgramState.CONNECTED)

        def _usable_changed(service, usable: bool) -> None:
            if not usable:
                _down(service)

        self.add_event_handler("on_connected", _connected)
        self.add_event_handler("on_disconnected", _disconnected)
        self.add_event_handler("on_connection_error", _down)
        if hasattr(self, "set_usable"):  # pipecat 1.3 has neither
            self.add_event_handler("on_usable_changed", _usable_changed)

    async def _report_error(self, error, force_treat_as_permanent: bool = False):
        # The flag means "out of attempts". An error that is permanent in itself
        # still makes the service unusable, through its category.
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
