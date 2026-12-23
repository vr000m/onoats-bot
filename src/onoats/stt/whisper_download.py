"""Make sure at Start that the Whisper model is on this computer.

MLX Whisper downloads its model on the first spoken line. Without this check, a
model that was never downloaded, on a Mac that is offline, lost every line of a
recording. Loading the model is left to the service: a large one can take 20 s to
read, and audio spoken meanwhile is captured and waits.

The download runs in a child process because nothing can stop one in a thread:
Stop would wait for it, or end in a forced exit that reads as a failure.

A leaf: no ``onoats`` imports. The Whisper packages are imported only when called.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from collections.abc import Callable

_DOWNLOAD_MLX = (
    "import sys; from huggingface_hub import snapshot_download; "
    "snapshot_download(repo_id=sys.argv[1])"
)
_DOWNLOAD_CPU = (
    "import sys; from faster_whisper import download_model; download_model(sys.argv[1])"
)

# Deny by default: the child needs the Hugging Face cache, token, proxy and
# certificate settings, and no other secret this process holds.
_ENV_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "USERPROFILE",
        "SYSTEMROOT",
        "TMPDIR",
        "TEMP",
        "LANG",
        "XDG_CACHE_HOME",
        "HUGGING_FACE_HUB_TOKEN",
        "HUGGINGFACE_HUB_CACHE",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
    }
)


class WhisperModelError(RuntimeError):
    """The model could not be downloaded; the cause is ``str(self)``."""


def _download_env() -> dict[str, str]:
    env = {
        name: value
        for name, value in os.environ.items()
        if name.upper() in _ENV_NAMES or name.startswith(("HF_", "LC_"))
    }
    env["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
    return env


def _is_downloaded(model: str, mlx: bool) -> bool:
    if os.path.isdir(model):
        return True
    if mlx:
        from huggingface_hub import try_to_load_from_cache

        def cached(name: str) -> bool:
            return isinstance(try_to_load_from_cache(model, name), str)

        # What mlx_whisper.load_models reads.
        return cached("config.json") and (
            cached("weights.safetensors") or cached("weights.npz")
        )
    from faster_whisper import download_model

    try:
        path = download_model(model, local_files_only=True)
    except ValueError:
        raise  # not a model name: a download cannot fix it
    except Exception:
        return False
    return os.path.isfile(os.path.join(path, "model.bin"))


async def _download(model: str, mlx: bool) -> None:
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        _DOWNLOAD_MLX if mlx else _DOWNLOAD_CPU,
        model,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        env=_download_env(),
        # Ctrl+C reaches the recorder only, which then stops the child itself.
        start_new_session=True,
    )
    try:
        _, err = await child.communicate()
    finally:
        if child.returncode is None:
            # The leader is not reaped yet, so its group id is still its own.
            if hasattr(os, "killpg"):
                os.killpg(child.pid, signal.SIGKILL)
            else:
                child.kill()
            await child.wait()
    if child.returncode:
        lines = err.decode(errors="replace").strip().splitlines()
        raise WhisperModelError(
            lines[-1] if lines else f"download exited with {child.returncode}"
        )


async def ensure_whisper_model(
    model: str, *, mlx: bool, on_download: Callable[[], None]
) -> None:
    """Download ``model`` if it is missing; raise :class:`WhisperModelError` if it can't.

    ``on_download`` is called before a download, which can take minutes.
    """
    try:
        if not await asyncio.to_thread(_is_downloaded, model, mlx):
            on_download()
            await _download(model, mlx)
    except WhisperModelError:
        raise
    except Exception as exc:
        raise WhisperModelError(f"{type(exc).__name__}: {exc}") from exc
