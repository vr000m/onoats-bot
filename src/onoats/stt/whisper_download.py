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
import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable

from onoats._event_loop import run_in_own_thread
from onoats.stt.hf_hub import HubUnavailableError, load_hub
from onoats.stt.whisper_model import described

# The child reports one line: "ok", or the type of its error (see above). Only the
# child itself holds the pipe, not a helper of it, so its end is always seen. It has
# its own session, so a signal that ends this process without cleanup (SIGKILL) never
# reaches it: it ends its group once its parent is gone. argv[2] is the parent's pid.
_CHILD_SETUP = """\
import os, sys, threading, time
_pipe = os.dup(1)
os.dup2(2, 1)
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=lambda: os.close(_pipe))
def _report(line):
    os.write(_pipe, line.encode() + b"\\n")
def _watch_parent(parent=int(sys.argv[2])):
    while os.getppid() == parent:
        time.sleep(0.5)
    if hasattr(os, "killpg"):
        os.killpg(os.getpid(), 9)
    os._exit(1)
threading.Thread(target=_watch_parent, daemon=True).start()
sys.excepthook = lambda kind, *_: _report(kind.__name__)
"""
_CHILD_END = "\n_report('ok')\n"

# For all of a model. One that makes no progress would hold the Start for ever.
DOWNLOAD_LIMIT_SEC = 3600.0
# How long a killed child may take to be reaped.
_REAP_SEC = 5.0

_DOWNLOAD_MLX = (
    "import sys; from huggingface_hub import snapshot_download; "
    "snapshot_download(repo_id=sys.argv[1])"
)
_DOWNLOAD_CPU = (
    "import sys; from faster_whisper import download_model; download_model(sys.argv[1])"
)
_DOWNLOAD_TOKENIZER = (
    "import sys; from huggingface_hub import hf_hub_download; "
    "hf_hub_download(sys.argv[1], 'tokenizer.json')"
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
    # hf_xet rejects a custom root certificate and stalls (seen by the app's spike).
    env.setdefault("HF_HUB_DISABLE_XET", "1")
    return env


def _has_model_files(folder: str, mlx: bool) -> bool:
    """Whether ``folder`` has the files without which the model cannot load."""

    def has(name: str) -> bool:
        return os.path.isfile(os.path.join(folder, name))

    if mlx:
        return has("config.json") and (has("weights.safetensors") or has("weights.npz"))
    vocabulary = glob.glob(os.path.join(glob.escape(folder), "vocabulary.*"))
    return has("model.bin") and any(map(os.path.isfile, vocabulary))


def english_only(folder: str) -> bool:
    """Whether the CPU model in ``folder`` knows no other language.

    CTranslate2's own rule: only the multilingual vocabulary has an empty token.
    """
    try:
        path = os.path.join(folder, "vocabulary.json")
        if os.path.isfile(path):  # it goes before vocabulary.txt
            with open(path, encoding="utf-8") as file:
                return "" not in json.load(file)
        with open(os.path.join(folder, "vocabulary.txt"), encoding="utf-8") as file:
            return "\n" not in file
    except (OSError, ValueError, TypeError):
        return False  # the load will say what is wrong with it


def _missing_tokenizer(folder: str) -> str | None:
    """The repository of the tokenizer that the CPU model in ``folder`` lacks, if any.

    faster-whisper takes tokenizer.json from the folder, or else that of the smallest
    Whisper model of the same kind from the Hugging Face cache. Without either it asks
    Hugging Face at every load.
    """
    if os.path.isfile(os.path.join(folder, "tokenizer.json")):
        return None
    load_hub()
    from huggingface_hub import try_to_load_from_cache

    repo = "openai/whisper-tiny" + (".en" if english_only(folder) else "")
    cached = isinstance(try_to_load_from_cache(repo, "tokenizer.json"), str)
    return None if cached else repo


def _tokenizer_to_download(model: str) -> str | None:
    """:func:`_missing_tokenizer` of a CPU model whose files are here."""
    if os.path.isdir(model):
        return _missing_tokenizer(model)
    from faster_whisper import download_model

    return _missing_tokenizer(download_model(model, local_files_only=True))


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
        return model if mlx or _missing_tokenizer(model) is None else None
    load_hub()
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
    return folder if mlx or _missing_tokenizer(folder) is None else None


async def _download(model: str, mlx: bool) -> None:
    said = "ok"
    try:
        async with asyncio.timeout(DOWNLOAD_LIMIT_SEC):
            if not await run_in_own_thread(os.path.isdir, model):
                said = await _run_child(_DOWNLOAD_MLX if mlx else _DOWNLOAD_CPU, model)
            # Which tokenizer a model needs can only be read from its files.
            if said == "ok" and not mlx:
                repo = await run_in_own_thread(_tokenizer_to_download, model)
                if repo is not None:
                    said = await _run_child(_DOWNLOAD_TOKENIZER, repo)
    except TimeoutError:
        raise WhisperModelError(
            f"The download of {described(model)} took longer than an hour and "
            "was stopped. Check the internet connection and start again, or choose a "
            "smaller model with STT_MODEL or [stt.whisper].model."
        ) from None
    if said != "ok":
        raise WhisperModelError(
            _download_failure(model, said or "it ended unexpectedly")
        )


async def _run_child(script: str, repo: str) -> str:
    """Run one download in a child process; returns the line it reports."""
    # Not asyncio's subprocess: that one waits for the child by itself, and _end must
    # come first.
    child = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-c",
            _CHILD_SETUP + script + _CHILD_END,
            repo,
            str(os.getpid()),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=_download_env(),
        # Ctrl+C reaches the recorder only, which then stops the child itself.
        start_new_session=True,
    )
    try:
        return await run_in_own_thread(_first_line, child.stdout)
    finally:
        await _end(child)


def _first_line(stream) -> str:
    with stream:
        return stream.readline().decode(errors="replace").strip()


async def _end(child: subprocess.Popen) -> None:
    """Kill the child and its helpers, then reap the child, in this order.

    A process keeps its id until it is waited for, even after it has exited, and the
    group has the child's id. So the signal reaches every helper that is left, and can
    never reach a stranger's group.
    """
    if hasattr(os, "killpg"):
        # Nothing left to kill; macOS says so with EPERM while the child is not reaped.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(child.pid, signal.SIGKILL)
    else:
        child.kill()
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(_REAP_SEC):
            await run_in_own_thread(child.wait)


def _download_failure(model: str, kind: str) -> str:
    if kind in _NOT_A_MODEL:
        return (
            f"Hugging Face has no model with the configured name, or it needs a "
            f"token (HF_TOKEN). {_CHECK_NAME}"
        )
    if kind in _BAD_ADDRESS:
        return (
            f"T{described(model)[1:]} could not be downloaded, because the proxy "
            "or Hugging Face address cannot be used. Check HTTPS_PROXY, "
            "HTTP_PROXY, ALL_PROXY and HF_ENDPOINT."
        )
    return (
        f"T{described(model)[1:]} is not complete on this computer and could not be "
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
    except HubUnavailableError as exc:
        raise WhisperModelError(f"{exc}.") from None
    except Exception as exc:
        kind = type(exc).__name__
        raise WhisperModelError(_download_failure(model, kind)) from None
    raise WhisperModelError(
        f"Files of {described(model)} are still missing after the download. "
        "Check the internet connection and start again. If it is up, this is not a "
        f"model that Whisper can load here. {_CHECK_NAME}"
    )
