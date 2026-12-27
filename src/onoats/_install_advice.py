"""How to install onoats again with an extra: the only place that holds a command for it.

Leaf module (standard library only). Every message that sends the user to install
something uses this text whole and adds no command of its own, because each needs the
same rules:

- PyPI has PyAudio wheels for Windows only. Elsewhere ``portaudio`` is built from
  source, which fails without the system PortAudio.
- ``uv tool install``, ``uv sync`` and the Makefile remove the extras they do not name,
  so two messages that each name only their own would undo each other.
- A tool installed from a checkout has its own command: the plain one replaces it with
  the PyPI release, which no longer matches the checkout or its app.

``tests/test_portaudio_extra.py`` fails on an install command anywhere else.
"""

from __future__ import annotations

import sys


def install_advice(*extras: str, repair: bool = False) -> str:
    """Whole sentences that say how to install onoats with ``extras``, on one line.

    ``repair`` is for a package that may be there but does not load: the Makefile's
    command and a plain ``uv sync`` leave such a package as it is.
    """
    mac = sys.platform == "darwin"
    run = "Run"
    if "portaudio" in extras and sys.platform != "win32":
        portaudio = (
            "`brew install portaudio`"
            if mac
            else "`sudo apt-get install -y portaudio19-dev` on Debian or Ubuntu"
        )
        run = f"Install PortAudio first ({portaudio}). Then run"
    listed = ",".join(extras)
    package = f"'onoats[{listed}]'" if extras else "onoats"
    checkout = f"'.[{listed}]'" if extras else "."
    made = ", as `make -C native` does" if mac else ""
    make = (
        f" or `make -C native install-cli EXTRAS={listed}`"
        if mac and extras and not repair
        else ""
    )
    sync = " ".join(
        [
            "uv sync",
            *(["--reinstall"] if repair else []),
            *(f"--extra {extra}" for extra in extras),
        ]
    )
    other = "macos" if "portaudio" in extras else "portaudio"
    return (
        f"{run} `uv tool install --reinstall {package}`. If you installed onoats from a "
        f"checkout{made}, run `uv tool install --reinstall --editable {checkout}`{make} "
        f"there instead; `{sync}` is for the checkout's own environment. Name every "
        f"extra you already use too, such as {other}: each of these commands removes "
        "the others."
    )
