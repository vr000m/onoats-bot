"""The Deepgram proxy rule is a leaf: stdlib and yarl, no pipecat, no aiohttp.

``onoats deepgram-key`` shares it with the diarized requests so that one rule decides
what may go to a proxy. The behaviour of the rule itself is pinned in
``tests/test_deepgram_stamping.py`` (macOS settings, ``no_proxy``, SOCKS, bad
addresses); this file pins where it lives.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from onoats.stt import deepgram_proxy as dp


def test_leaf_imports_neither_pipecat_nor_aiohttp():
    code = (
        "import sys, onoats.stt.deepgram_proxy; "
        "bad = [m for m in sys.modules if m.split('.')[0] in "
        "('pipecat', 'aiohttp', 'loguru', 'onoats_runtime')] ; "
        "assert not bad, bad; "
        "assert 'onoats.runtime' not in sys.modules"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_the_stamped_service_uses_the_leaf_and_keeps_no_copy():
    from onoats.stt import deepgram_stamped

    assert deepgram_stamped.env_proxy is dp.env_proxy
    assert deepgram_stamped.API_URL == dp.API_URL
    for name in ("_env_proxy", "_OnlySocksProxy", "_InvalidProxy"):
        assert not hasattr(deepgram_stamped, name), name


@pytest.mark.parametrize(
    ("proxy", "exc"),
    [
        ("socks5://proxy.example:1080", dp.OnlySocksProxy),
        ("proxy.example:8080", dp.InvalidProxy),
        ("http://:8080", dp.InvalidProxy),
    ],
)
def test_an_unusable_proxy_is_refused_with_text_that_never_holds_it(
    monkeypatch, proxy, exc
):
    for key in list(__import__("os").environ):
        if key.lower().endswith("_proxy"):
            monkeypatch.delenv(key)
    monkeypatch.setattr(dp.urllib.request, "proxy_bypass", lambda host: False)
    monkeypatch.setattr(dp.urllib.request, "getproxies", lambda: {"https": proxy})
    with pytest.raises(exc) as info:
        dp.env_proxy(dp.API_URL)
    assert proxy not in str(info.value)
