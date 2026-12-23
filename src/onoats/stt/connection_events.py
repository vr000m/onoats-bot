"""Connection state of a speech-to-text service, free of any UI or framework.

The websocket and Deepgram services report it, and ``onoats.runtime`` turns it
into the panel's STT row. A leaf module (stdlib only), so that the Deepgram path
does not import the websocket service and its ``stt_server`` dependency.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass


class SttConnectionState(enum.StrEnum):
    """Framework-neutral connection lifecycle states."""

    STARTING = "starting"
    READY = "ready"
    RECOVERING = "recovering"
    FAILED = "failed"


@dataclass(frozen=True)
class SttConnectionEvent:
    state: SttConnectionState
    detail: str | None = None
