"""One rule for what a command shows of huggingface_hub: nothing it prints or raises.

Its text can hold the value of any ``HF_`` setting, and a token can be pasted into the
wrong one. It prints on stdout when a part of it fails to import, quotes an unknown
``HF_HUB_VERBOSITY`` on stderr, and logs the address of each request that it repeats.

``onoats model`` and ``onoats diarizer`` run their whole call in :func:`quiet_hub`. The
recorder's own checks call :func:`load_hub` before the library is first used: they hold
back only what the import prints, because the recorder's own output must not be held back
with it. A leaf: its ``onoats`` imports are the leaves ``_event_loop`` and ``_redact``.
"""

from __future__ import annotations

import contextlib
import io
import os
import stat
import sys
import threading
import time
from collections.abc import Iterable, Iterator
from types import ModuleType

from onoats._event_loop import own_calls
from onoats._redact import one_line_error


# A partial file that did not change for this long belongs to no download that runs.
_PARTIAL_AGE_SEC = 3600.0

# The module that load_hub() imported, not a flag: another one can take its place.
_loaded: ModuleType | None = None


class HubUnavailableError(RuntimeError):
    """huggingface_hub is missing, or fails to import. The text is fixed but for a type.

    ``kind`` is the type of the error. ``by_setting`` is False for an ``ImportError``:
    the package is missing or broken, and no ``HF_`` setting is to blame.
    """

    def __init__(self, cause: Exception):
        self.kind = type(cause).__name__
        self.by_setting = not isinstance(cause, ImportError)
        text = f"huggingface_hub cannot be loaded: {self.kind}"
        if self.by_setting:
            text += "; check the HF_ settings in the environment"
        super().__init__(text)


@contextlib.contextmanager
def _held_back() -> Iterator[None]:
    with (
        contextlib.redirect_stdout(io.StringIO()),
        contextlib.redirect_stderr(io.StringIO()),
    ):
        yield


def load_hub() -> None:
    """Import huggingface_hub with stdout and stderr held back.

    The library's log handler keeps the stderr that it finds then, so what it logs later
    is not shown either. Once it is imported, a call leaves the streams alone: they
    belong to the whole process, and another thread can be printing.

    Raises :class:`HubUnavailableError`.
    """
    global _loaded
    if _loaded is not None and sys.modules.get("huggingface_hub") is _loaded:
        return
    with _held_back():
        try:
            # By name: the package itself imports these parts only when asked.
            from huggingface_hub import (  # noqa: F401
                hf_hub_download,
                snapshot_download,
                try_to_load_from_cache,
            )
        except Exception as exc:
            raise HubUnavailableError(exc) from None
    _loaded = sys.modules.get("huggingface_hub")


@contextlib.contextmanager
def quiet_hub() -> Iterator[None]:
    """:func:`load_hub`, then the block, with stdout and stderr held back for it too.

    The command prints its own answer after the block. But Ctrl+C can leave a call of
    ``run_in_own_thread`` running: then the streams stay held back until it returns, and
    the command says that it stopped on the stderr that it had before the block.
    """
    load_hub()
    before = own_calls()
    with contextlib.ExitStack() as held:
        held.enter_context(_held_back())
        try:
            yield
        except KeyboardInterrupt:
            if left := own_calls() - before:
                # pop_all: the end of this block no longer gives the streams back.
                threading.Thread(
                    target=_release_after, args=(left, held.pop_all()), daemon=True
                ).start()
            raise


def remove_old_partials(repo_id: str) -> None:
    """Delete what killed downloads of the model ``repo_id`` left in the cache.

    huggingface_hub writes each file to a new ``<etag>.<random>.incomplete`` and never
    reads an old one, so a killed download leaves up to the whole model behind. Only in
    this model's folder, and only regular files that did not change for an hour, because
    another program can be downloading the same model. A file that cannot be deleted
    stays: it must not stop the download.
    """
    load_hub()
    newest = time.time() - _PARTIAL_AGE_SEC
    try:
        from huggingface_hub import constants
        from huggingface_hub.file_download import repo_folder_name

        folder = repo_folder_name(repo_id=repo_id, repo_type="model")
        blobs = os.path.join(constants.HF_HUB_CACHE, folder, "blobs")
        names = os.listdir(blobs)
    except Exception:  # noqa: BLE001 - no folder yet, or another huggingface_hub
        return
    for name in names:
        if not name.endswith(".incomplete"):
            continue
        path = os.path.join(blobs, name)
        with contextlib.suppress(OSError):
            found = os.lstat(path)
            if stat.S_ISREG(found.st_mode) and found.st_mtime <= newest:
                os.unlink(path)


def _release_after(
    calls: Iterable[threading.Thread], held: contextlib.ExitStack
) -> None:
    with held:
        for call in calls:
            call.join()


def failure_text(exc: Exception, *own: type[Exception]) -> str:
    """Why the command failed: the text of ``own`` errors, which onoats wrote.

    Of any other error only the type.
    """
    if isinstance(exc, HubUnavailableError):
        return str(exc)
    return one_line_error(exc) if isinstance(exc, own) else type(exc).__name__
