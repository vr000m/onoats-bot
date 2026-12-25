"""Which pipecat the Deepgram tests run on, shared by two test files.

A test that skips by looking for a private pipecat name also skips when a new
pipecat renames it, and hides that the recorder's overrides are no longer called.
So the tests skip by version, and from 1.19 on a missing name fails them.
"""

from __future__ import annotations

from importlib.metadata import version

import pytest

# pipecat 1.19 opens Deepgram's websocket itself; older ones go through its SDK.
OWN_WEBSOCKET = tuple(int(n) for n in version("pipecat-ai").split(".")[:2]) >= (1, 19)

# What RecorderDeepgramSTTService overrides, reads or sets, then what the tests use.
_PRIVATE_NAMES = (
    "_report_error",
    "_receive_task_handler",
    "_connect_max_failures",
    "_disconnecting",
    "_quick_failure_tracker",
    "_websocket",
    "_on_message",
    "is_usable",
    "set_usable",
    "_websocket_connect",
    "_connect_websocket",
    "_connect_max_retry_after",
    "_reconnect_backoff_min_wait",
    "_reconnect_backoff_max_wait",
    "_url",
    "_query_params",
    "_sample_rate",
)


def require_own_websocket() -> None:
    """Skip before pipecat 1.19; from there on, fail if a name we use is gone."""
    if not OWN_WEBSOCKET:
        pytest.skip("pipecat before 1.19 connects through the Deepgram SDK")
    from pipecat.services.deepgram.stt import DeepgramSTTService

    # The parent class: the subclass would supply the names it overrides.
    service = DeepgramSTTService(api_key="k" * 40)
    missing = [name for name in _PRIVATE_NAMES if not hasattr(service, name)]
    assert not missing, (
        f"pipecat no longer has {missing}; adapt onoats.stt.deepgram_service"
    )
