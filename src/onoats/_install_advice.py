"""How to install onoats again with an extra, for the messages that advise it.

Leaf module: imports nothing. Shared by the PyAudio, Whisper and diarization messages,
because each must hold the same two rules. ``uv tool install`` and ``uv sync`` remove
the extras they do not name, so two messages that each name only their own would undo
each other. And a tool installed from a checkout has its own command: the plain one
replaces it with the PyPI release, which no longer matches the checkout or its app.
"""

from __future__ import annotations


def install_advice(*extras: str) -> str:
    """The commands that install onoats with ``extras``, to follow "Install it with "."""
    names = f"[{','.join(extras)}]" if extras else ""
    package = f"'onoats{names}'" if extras else "onoats"
    checkout = f"'.{names}'" if extras else "."
    sync = " ".join(["uv sync", *(f"--extra {extra}" for extra in extras)])
    other = "macos" if "portaudio" in extras else "portaudio"
    return (
        f"`uv tool install --reinstall {package}`. If you installed onoats from a "
        "checkout, as `make -C native` does, run `uv tool install --reinstall "
        f"--editable {checkout}` there instead; `{sync}` is for the checkout's own "
        f"environment. Name every extra you already use too, such as {other}: these "
        "commands remove the others."
    )
