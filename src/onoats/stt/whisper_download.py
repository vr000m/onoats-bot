"""Make sure at Start that the Whisper model is on this computer.

MLX Whisper downloads its model on the first spoken line. Without this check, a
model that was never downloaded, on a Mac that is offline, lost every line of a
recording. Loading the model is left to the service: a large one can take 20 s to
read, and audio spoken meanwhile is captured and waits.

The download runs in a child process because nothing can stop one in a thread:
Stop would wait for it, or end in a forced exit that reads as a failure.

No error text of the download is shown or logged, only the type of the error: with a
malformed proxy or endpoint URL the text can hold part of a password.

The Whisper packages are imported only when called.
"""

from __future__ import annotations

import asyncio
import contextlib
import glob
import os
import re
import signal
import sys
from collections.abc import Callable

from onoats._event_loop import run_in_own_thread

# The child has its own session, so a signal that ends this process before its
# cleanup can run (SIGTERM or SIGHUP before a recorder installs its handlers,
# SIGKILL) never reaches it. It ends itself once its parent is gone. argv[2] is
# the parent's pid. Of an error it reports only the type (see above).
_ERROR_MARK = "onoats-download-error "
_CHILD_SETUP = (
    "import os, sys, threading, time\n"
    "def _watch_parent(parent=int(sys.argv[2])):\n"
    "    while os.getppid() == parent:\n"
    "        time.sleep(0.5)\n"
    "    os._exit(1)\n"
    "threading.Thread(target=_watch_parent, daemon=True).start()\n"
    "sys.excepthook = lambda kind, *_: print("
    f"'\\n{_ERROR_MARK}' + kind.__name__, file=sys.stderr)\n"
)

# How long an exited child may take to be reaped.
_REAP_SEC = 5.0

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


_CHECK_NAME = "Check STT_MODEL and [stt.whisper].model."

# What the user can do about an error of the download, by its type. First
# huggingface_hub's names, then those its HTTP library (httpx, before 1.0 requests)
# has for a malformed address (ValueError: an unknown scheme) or for a SOCKS proxy
# without the package it needs (ImportError).
_NOT_A_MODEL = frozenset(
    {
        "GatedRepoError",
        "HFValidationError",
        "RepositoryNotFoundError",
        "RevisionNotFoundError",
    }
)
_BAD_ADDRESS = frozenset(
    {
        "ImportError",
        "InvalidProxyURL",
        "InvalidSchema",
        "InvalidURL",
        "MissingSchema",
        "UnsupportedProtocol",
        "ValueError",
    }
)


class WhisperModelError(RuntimeError):
    """The model cannot be used; ``str(self)`` says why and what to do."""


def _download_env() -> dict[str, str]:
    env = {
        name: value
        for name, value in os.environ.items()
        if name.upper() in _ENV_NAMES or name.startswith(("HF_", "LC_"))
    }
    env["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
    return env


def _has_model_files(folder: str, mlx: bool) -> bool:
    """Whether ``folder`` has the files without which the model cannot load."""

    def has(name: str) -> bool:
        return os.path.isfile(os.path.join(folder, name))

    if mlx:
        return has("config.json") and (has("weights.safetensors") or has("weights.npz"))
    vocabulary = glob.glob(os.path.join(glob.escape(folder), "vocabulary.*"))
    return has("model.bin") and any(map(os.path.isfile, vocabulary))


def model_folder(model: str, *, mlx: bool) -> str | None:
    """The folder on this computer that holds all of ``model``, or None.

    A download that was stopped leaves a folder with some of the files. A recorder
    loads the model from this folder: given a name, the Whisper packages contact
    Hugging Face at every load, even for a model that is here.

    Raises :class:`WhisperModelError` if a download cannot help.
    """
    if os.path.isdir(model):
        if not _has_model_files(model, mlx):
            raise WhisperModelError(
                "The configured Whisper model folder does not hold a complete "
                f"model. {_CHECK_NAME}"
            )
        return model
    if mlx:
        from huggingface_hub import try_to_load_from_cache

        config = try_to_load_from_cache(model, "config.json")
        folder = os.path.dirname(config) if isinstance(config, str) else None
    else:
        from faster_whisper import download_model

        try:
            folder = download_model(model, local_files_only=True)
        except FileNotFoundError:
            # Not in the cache. Before huggingface_hub 1.0 this error is also a
            # ValueError, so it must be caught first.
            return None
        except ValueError:
            # Not the name: it can be a secret pasted into the wrong setting.
            raise WhisperModelError(
                f"There is no Whisper model with the configured name. {_CHECK_NAME}"
            ) from None
    if folder is None or not _has_model_files(folder, mlx):
        return None
    return folder


async def _download(model: str, mlx: bool) -> None:
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        _CHILD_SETUP + (_DOWNLOAD_MLX if mlx else _DOWNLOAD_CPU),
        model,
        str(os.getpid()),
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
            await _kill(child)
    if child.returncode:
        names = re.findall(rf"^{_ERROR_MARK}(\w+)$", err.decode(errors="replace"), re.M)
        raise WhisperModelError(
            _download_failure(
                model, names[-1] if names else f"exit code {child.returncode}"
            )
        )


async def _kill(child: asyncio.subprocess.Process) -> None:
    """End the child and its helpers, and wait until it is reaped.

    The loop can learn late that the child has exited, and then there is nothing
    left to signal. That must not replace the cancellation that led here.
    """
    try:
        if hasattr(os, "killpg"):
            os.killpg(child.pid, signal.SIGKILL)
        else:
            child.kill()
    except ProcessLookupError:
        pass
    except PermissionError:
        # macOS says this of an exited child that is not reaped yet, which is about
        # to be. A child that stays is alive, and that is an error.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(child.wait(), _REAP_SEC)
            return
        raise
    await child.wait()


def _download_failure(model: str, kind: str) -> str:
    if kind in _NOT_A_MODEL:
        return (
            f"Hugging Face has no model with the configured name, or it needs a "
            f"token (HF_TOKEN). {_CHECK_NAME}"
        )
    if kind in _BAD_ADDRESS:
        return (
            f"The Whisper model {model} could not be downloaded, because the proxy "
            "or Hugging Face address cannot be used. Check HTTPS_PROXY, "
            "HTTP_PROXY, ALL_PROXY and HF_ENDPOINT."
        )
    return (
        f"The Whisper model {model} is not on this computer and could not be "
        f"downloaded ({kind}). Check the internet connection and the free disk space, "
        "and start again."
    )


async def ensure_whisper_model(
    model: str, *, mlx: bool, on_download: Callable[[], None]
) -> None:
    """Download ``model`` if it is missing; raise :class:`WhisperModelError` if it can't.

    ``on_download`` is called before a download, which can take minutes.
    """
    try:
        if await run_in_own_thread(model_folder, model, mlx=mlx):
            return
        on_download()
        await _download(model, mlx)
        # Offline, huggingface_hub returns an incomplete folder without an error.
        if await run_in_own_thread(model_folder, model, mlx=mlx):
            return
    except WhisperModelError:
        raise
    except Exception as exc:
        kind = type(exc).__name__
        raise WhisperModelError(_download_failure(model, kind)) from None
    raise WhisperModelError(
        f"Files of the Whisper model {model} are still missing after the download. "
        "Check the internet connection and start again. If it is up, this is not a "
        f"model that Whisper can load here. {_CHECK_NAME}"
    )
