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

DEFAULT_MODEL = "large-v3-turbo"

MLX_REPO_IDS: dict[str, str] = {
    "tiny": "mlx-community/whisper-tiny",
    "medium": "mlx-community/whisper-medium-mlx",
    "large-v3": "mlx-community/whisper-large-v3-mlx",
    "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",
    "large-v3-turbo-q4": "mlx-community/whisper-large-v3-turbo-q4",
    "distil-large-v3": "mlx-community/distil-whisper-large-v3",
}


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


def mlx_available() -> bool:
    """Return True if MLX Whisper can run on this machine (Apple Silicon)."""
    if platform.machine() != "arm64":
        return False
    try:
        import mlx_whisper  # noqa: F401

        return True
    except ImportError:
        return False
