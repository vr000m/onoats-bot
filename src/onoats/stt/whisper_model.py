"""Which Whisper model the recorder loads: the name-to-repo table and the default.

A leaf with no pipecat, Hugging Face or ``onoats`` import at import time, so the
recorder (``runtime``) and the commands that report or fetch the model
(``onoats model``) agree on one table and one fallback without the command importing
the recorder. The cache probe and the download stay in ``whisper_download``.

``MLX_REPO_IDS`` repeats the values of pipecat's ``MLXModel`` enum, because reading
them from pipecat would import it; ``tests/test_whisper_model_command.py`` pins each
literal to the enum.
"""

from __future__ import annotations

import importlib.util
import platform
import sys

DEFAULT_MODEL = "large-v3-turbo"

MLX_REPO_IDS: dict[str, str] = {
    "tiny": "mlx-community/whisper-tiny",
    "medium": "mlx-community/whisper-medium-mlx",
    "large-v3": "mlx-community/whisper-large-v3-mlx",
    "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",
    "large-v3-turbo-q4": "mlx-community/whisper-large-v3-turbo-q4",
    "distil-large-v3": "mlx-community/distil-whisper-large-v3",
}


# faster-whisper's size names and the repo each downloads, for the CPU path. Repeated
# from ``faster_whisper.utils._MODELS`` because reading it imports faster-whisper
# (and ctranslate2); ``tests/test_whisper_model_command.py`` pins each literal to it.
CPU_DEFAULT_MODEL = "base"

CPU_REPO_IDS: dict[str, str] = {
    "tiny.en": "Systran/faster-whisper-tiny.en",
    "tiny": "Systran/faster-whisper-tiny",
    "base.en": "Systran/faster-whisper-base.en",
    "base": "Systran/faster-whisper-base",
    "small.en": "Systran/faster-whisper-small.en",
    "small": "Systran/faster-whisper-small",
    "medium.en": "Systran/faster-whisper-medium.en",
    "medium": "Systran/faster-whisper-medium",
    "large-v1": "Systran/faster-whisper-large-v1",
    "large-v2": "Systran/faster-whisper-large-v2",
    "large-v3": "Systran/faster-whisper-large-v3",
    "large": "Systran/faster-whisper-large-v3",
    "distil-large-v2": "Systran/faster-distil-whisper-large-v2",
    "distil-medium.en": "Systran/faster-distil-whisper-medium.en",
    "distil-small.en": "Systran/faster-distil-whisper-small.en",
    "distil-large-v3": "Systran/faster-distil-whisper-large-v3",
    "distil-large-v3.5": "distil-whisper/distil-large-v3.5-ct2",
    "large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
    "turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
}


def published_or(name: str, otherwise: str) -> str:
    """``name`` if it is a published Whisper name or its repo id, else ``otherwise``.

    For text that is shown: any other name can be a secret in the wrong setting. The
    match is exact, as the loaders' (``resolve_mlx_repo``, ``resolve_cpu_repo``) is. It
    says that the name is published, not that the recorder loads it here: MLX does not
    know ``turbo``, a name of the CPU path. ``config.stt_model_owner`` ignores case on
    purpose (the language menu, and its Swift mirror, must not hand a miscased Whisper
    name to Deepgram).
    """
    tables = (MLX_REPO_IDS, CPU_REPO_IDS)
    return name if any(name in (*t, *t.values()) for t in tables) else otherwise


def described(name: str) -> str:
    """The model ``name`` as a phrase in a sentence, by :func:`published_or`'s rule."""
    known = published_or(name, "")
    return f"the Whisper model {known}" if known else "the configured Whisper model"


def resolve_cpu_repo(name: str | None) -> str | None:
    """The repo id faster-whisper downloads for ``name``, or None if it is not a size name.

    Nothing (or an empty name) is :data:`CPU_DEFAULT_MODEL`. A path, a repo id of
    someone else's or any other text is not a size name, and the caller must not echo
    it: it can be a secret pasted into the wrong setting.
    """
    if not name:
        return CPU_REPO_IDS[CPU_DEFAULT_MODEL]
    return CPU_REPO_IDS.get(name)


def resolve_mlx_repo(name: str | None) -> tuple[str, bool]:
    """The repo id the MLX service loads for ``name``, and whether the name is known.

    Nothing (or an empty name) is the default model. An unknown name falls back to
    the default too, with ``known`` False so the caller can say so.
    """
    if not name:
        return MLX_REPO_IDS[DEFAULT_MODEL], True
    repo = MLX_REPO_IDS.get(name)
    if repo is None:
        return MLX_REPO_IDS[DEFAULT_MODEL], False
    return repo, True


def mlx_installed() -> bool:
    """Whether :func:`mlx_available` would say yes, without importing ``mlx_whisper``.

    For the commands that must stay clear of MLX: Apple Silicon, and the package
    can be found. A broken install still reads as installed.
    """
    if platform.machine() != "arm64":
        return False
    return importlib.util.find_spec("mlx_whisper") is not None


def mlx_required() -> bool:
    """Whether the recorder can run Whisper here only on MLX.

    On an Apple Silicon Mac pipecat's Whisper module needs ``mlx_whisper`` to import,
    so without it a Start is refused and no faster-whisper model is ever loaded.
    """
    return sys.platform == "darwin" and platform.machine() == "arm64"


def mlx_available() -> bool:
    """Return True if MLX Whisper can run on this machine (Apple Silicon)."""
    if platform.machine() != "arm64":
        return False
    try:
        import mlx_whisper  # noqa: F401

        return True
    except ImportError:
        return False
