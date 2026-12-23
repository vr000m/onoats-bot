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


class SttConnectionReason(enum.StrEnum):
    """Why a service is down, where the display says more than the state does."""

    NO_CREDIT = "no_credit"  # refused until the account has credit


@dataclass(frozen=True)
class SttConnectionEvent:
    """``detail`` is display text only; code decides on ``state`` and ``reason``."""

    state: SttConnectionState
    detail: str | None = None
    reason: SttConnectionReason | None = None
