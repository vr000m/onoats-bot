"""``onoats deepgram-key set | status | remove``: the Deepgram key without a hand edit.

The menu-bar app runs this command so that a key typed in Settings reaches
``secrets.env`` without touching argv, the environment or a log. It imports neither
pipecat nor ``onoats.runtime``, and takes its proxy rule from the leaf
``onoats.stt.deepgram_proxy``, so a key is never sent to a proxy the live stream
would refuse.

Exit codes (the app maps each to a screen state):

* ``0`` saved (``set``), or ``status`` / ``remove`` done;
* ``1`` a failure, with a one-line message that never holds the key;
* ``2`` bad usage (argparse), which an older CLI without this command also gives;
* ``3`` Deepgram answered HTTP 401, the only answer that counts as a rejection;
* ``4`` the key could not be checked (any other answer, a timeout, a proxy that
  cannot be used or that failed). Nothing is written; ``set --skip-check`` saves
  the key unchecked.

The check is a read-only ``GET /v1/projects``. Seen against Deepgram on 2026-12-25: 401
for a made-up key and 2xx for a valid one. A key with limited scope was not tried, so
only 401 counts as a rejection and any other answer (403 included) is exit 4; exit 3
may widen only after a real response says so.
"""

from __future__ import annotations

import argparse
import getpass
import http.client
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import TextIO
from urllib.parse import urlsplit

from onoats.stt.deepgram_proxy import API_URL, InvalidProxy, OnlySocksProxy, env_proxy

KEY_NAME = "DEEPGRAM_API_KEY"
CHECK_URL = f"{API_URL}/v1/projects"
CHECK_TIMEOUT_SEC = 10.0
#: A Deepgram key is about 40 characters; the bound only keeps a runaway pipe small.
MAX_KEY_CHARS = 512

EXIT_FAILED = 1
EXIT_REJECTED = 3
EXIT_UNCHECKED = 4


@dataclass(frozen=True)
class Check:
    """What the check found. ``detail`` is fixed text and never holds the key."""

    outcome: str  # "accepted" | "rejected" | "unchecked"
    detail: str = ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would send the key on to whatever host it names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def check_key(
    key: str, *, url: str | None = None, timeout: float | None = None
) -> Check:
    """Ask Deepgram whether ``key`` is accepted. Never raises, never echoes the key.

    ``url`` and ``timeout`` default to the module's constants, read at call time so
    that tests can point the check at a stub.
    """
    url = CHECK_URL if url is None else url
    timeout = CHECK_TIMEOUT_SEC if timeout is None else timeout
    try:
        proxy = env_proxy(url)
    except OnlySocksProxy:
        return Check(
            "unchecked",
            "the key was not sent, because the only proxy set is a SOCKS proxy, "
            "which this check does not support",
        )
    except InvalidProxy:
        return Check(
            "unchecked",
            "the key was not sent, because the proxy that is set is not an http:// "
            "or https:// address with a host name",
        )
    except (OSError, ValueError) as exc:
        return Check(
            "unchecked", f"the proxy settings could not be read ({_name(exc)})"
        )
    # urllib speaks plain HTTP to its proxy whatever the proxy URL's scheme says,
    # so an https:// proxy would get its CONNECT and any Proxy-Authorization in
    # the clear. Refuse it rather than leak the proxy's credentials; the key
    # itself travels inside the TLS tunnel to Deepgram either way.
    if proxy and urlsplit(proxy).scheme.lower() != "http":
        return Check(
            "unchecked",
            "the key was not sent, because this check cannot reach Deepgram "
            "through an https:// proxy",
        )
    # An explicit handler list: no netrc, no environment proxy beyond env_proxy's.
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"https": proxy, "http": proxy} if proxy else {}),
        _NoRedirect,
    )
    request = urllib.request.Request(url, headers={"Authorization": f"Token {key}"})
    try:
        with opener.open(request, timeout=timeout) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
        exc.close()
    except (OSError, http.client.HTTPException, ValueError) as exc:
        # Type only: the text of these errors can quote the proxy's address.
        return Check("unchecked", f"Deepgram could not be reached ({_name(exc)})")
    if 200 <= status < 300:
        return Check("accepted")
    if status == 401:
        return Check("rejected", "Deepgram rejected the key (HTTP 401)")
    return Check("unchecked", f"Deepgram answered HTTP {status}")


def _name(exc: BaseException) -> str:
    return type(exc).__name__


def _read_key(stdin: TextIO) -> str:
    """The key from standard input, or from a hidden prompt at a terminal."""
    if stdin.isatty():
        return getpass.getpass("Deepgram API key: ").strip()
    return stdin.read(MAX_KEY_CHARS + 2).strip()


def _set(args: argparse.Namespace, stdin: TextIO) -> int:
    from onoats.config import looks_like_bearer_token, secrets_env_path
    from onoats.init import _write_secrets_env

    key = _read_key(stdin)
    if not key:
        print("deepgram-key: no key on standard input", file=sys.stderr)
        return EXIT_FAILED
    if len(key) > MAX_KEY_CHARS or not looks_like_bearer_token(key):
        print(
            "deepgram-key: that is not a Deepgram key (too short, too long or "
            "holding characters a key does not have). Nothing was saved.",
            file=sys.stderr,
        )
        return EXIT_FAILED
    if not args.skip_check:
        found = check_key(key)
        if found.outcome == "rejected":
            print(f"deepgram-key: {found.detail}. Nothing was saved.", file=sys.stderr)
            return EXIT_REJECTED
        if found.outcome == "unchecked":
            print(
                f"deepgram-key: {found.detail}, so the key could not be checked. "
                "Nothing was saved; use --skip-check to save it unchecked.",
                file=sys.stderr,
            )
            return EXIT_UNCHECKED
    try:
        _write_secrets_env(secrets_env_path(), {KEY_NAME: key}, merge_existing=True)
    except (OSError, UnicodeError, RuntimeError) as exc:
        print(
            f"deepgram-key: could not write secrets.env ({_name(exc)})",
            file=sys.stderr,
        )
        return EXIT_FAILED
    print("saved (not checked)" if args.skip_check else "saved")
    return 0


def _status_or_remove(args: argparse.Namespace, _stdin: TextIO) -> int:
    from onoats.config import _read_secrets, secrets_env_path

    path = secrets_env_path()
    try:
        saved = bool(_read_secrets(path).get(KEY_NAME))
    except (OSError, UnicodeError) as exc:
        print(
            f"deepgram-key: could not read secrets.env ({_name(exc)})",
            file=sys.stderr,
        )
        return EXIT_FAILED
    if not saved:
        print("none")
        return 0
    if args.action == "status":
        print("saved")
        return 0

    from onoats.init import _write_secrets_env

    try:
        _write_secrets_env(path, {}, merge_existing=True, remove=[KEY_NAME])
    except (OSError, UnicodeError, RuntimeError) as exc:
        print(
            f"deepgram-key: could not write secrets.env ({_name(exc)})",
            file=sys.stderr,
        )
        return EXIT_FAILED
    print("removed")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="onoats deepgram-key",
        description=(
            "Save, check or remove the Deepgram API key in secrets.env. "
            "The key is read from standard input, never from an argument."
        ),
    )
    sub = parser.add_subparsers(dest="action", required=True, metavar="<action>")
    set_p = sub.add_parser(
        "set",
        help="Read a key from standard input, check it with Deepgram and save it.",
    )
    set_p.add_argument(
        "--skip-check",
        action="store_true",
        help="Save the key without asking Deepgram (after exit 4).",
    )
    set_p.set_defaults(run=_set)
    sub.add_parser(
        "status", help="Print 'saved' or 'none'; never the key."
    ).set_defaults(run=_status_or_remove)
    sub.add_parser(
        "remove", help="Delete the saved key; other entries stay."
    ).set_defaults(run=_status_or_remove)
    return parser


def main(argv: list[str], stdin: TextIO | None = None) -> int:
    args = _parser().parse_args(argv)
    return args.run(args, sys.stdin if stdin is None else stdin)
