"""The one rule for which proxy a request to Deepgram goes through.

A leaf module: stdlib and ``yarl`` only, no ``onoats`` imports, no pipecat and no
aiohttp. Three callers share it so that one rule decides what may be sent to a
proxy: the diarized Deepgram requests (``deepgram_stamped``), the start-up refusal
in ``runtime._preflight_diarization`` and the key check of ``onoats deepgram-key``,
which must not import pipecat. Do not add a second proxy check beside
:func:`env_proxy`.
"""

from __future__ import annotations

import re
import urllib.request
from urllib.parse import urlsplit

from yarl import URL

API_URL = "https://api.deepgram.com"


class OnlySocksProxy(ConnectionError):
    """No proxy but a SOCKS one is set, so the request must not be sent."""


class InvalidProxy(ConnectionError):
    """The proxy that is set has no usable address, so the request must not be sent."""


def env_proxy(url: str) -> str | None:
    """The proxy the environment, or macOS, sets for ``url``, or None.

    The order is that of the live stream's lookup (``websockets``' ``get_proxy``),
    with two differences. aiohttp cannot use a SOCKS proxy, so an HTTP one goes
    before it. ``all_proxy`` comes last, because these requests must never bypass a
    proxy that is set for them. ``http_proxy`` is not: it is for ``http://`` addresses.

    The one rule for a usable proxy, for the check before recording and for every
    request: ``http://`` or ``https://`` with a host name. aiohttp has no such rule.
    It takes ``http://`` for no proxy, and sends the password unencrypted to a proxy
    whose scheme it does not know. Raises :class:`InvalidProxy` if the first proxy
    that is not SOCKS breaks the rule, without a look at the next one, and
    :class:`OnlySocksProxy` if only SOCKS is set.
    """
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    # Both forms: an entry in no_proxy can name a port, and the exceptions set in
    # macOS are compared with the whole string.
    hosts = (f"{parts.hostname}", f"{parts.hostname}:{port}")
    if any(urllib.request.proxy_bypass(host) for host in hosts):
        return None
    proxies = urllib.request.getproxies()
    socks = False
    for key in ("wss", "socks", parts.scheme, "all"):
        if key not in proxies:
            continue
        proxy = proxies[key]
        # macOS gives its SOCKS proxy as an http:// address.
        if key == "socks" or re.match(r"socks\w*://", proxy, re.I):
            socks = True
            continue
        try:
            # aiohttp's parser: urlsplit reads some addresses differently.
            parsed = URL(proxy)
            usable = parsed.scheme in ("http", "https") and bool(parsed.host)
        except ValueError:
            usable = False
        if usable:
            return proxy
        # Not in the except: yarl's error can quote a part of the password.
        raise InvalidProxy(
            "the audio was not sent, because the proxy that is set is not an http:// "
            "or https:// address with a host name"
        )
    if socks:
        raise OnlySocksProxy(
            "the audio was not sent, because the only proxy set is a SOCKS proxy, "
            "which diarization with Deepgram does not support"
        )
    return None
