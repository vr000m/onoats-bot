"""One rule for what a command shows of huggingface_hub: nothing it prints or raises.

Its text can hold the value of any ``HF_`` setting, and a token can be pasted into the
wrong one. It prints on stdout when a part of it fails to import, quotes an unknown
``HF_HUB_VERBOSITY`` on stderr, and logs the address of each request that it repeats.

Shared by ``onoats model`` and ``onoats diarizer``. Not for the recorder: what is held
back here is held back for the whole process. A leaf: its one ``onoats`` import is the
leaf ``_redact``.
"""

from __future__ import annotations

import contextlib
import io
from collections.abc import Iterator

from onoats._redact import one_line_error


class HubUnavailableError(RuntimeError):
    """huggingface_hub is missing, or fails to import. The text is fixed but for a type."""


@contextlib.contextmanager
def quiet_hub() -> Iterator[None]:
    """Load huggingface_hub and run the block, with stdout and stderr held back.

    The command prints its own answer after the block. The import is part of it because
    the library's log handler keeps the stderr that it finds then.

    Raises :class:`HubUnavailableError` before the block runs.
    """
    with (
        contextlib.redirect_stdout(io.StringIO()),
        contextlib.redirect_stderr(io.StringIO()),
    ):
        try:
            # By name: the package itself imports these parts only when asked.
            from huggingface_hub import (  # noqa: F401
                hf_hub_download,
                snapshot_download,
                try_to_load_from_cache,
            )
        except Exception as exc:
            raise HubUnavailableError(
                f"huggingface_hub cannot be loaded: {type(exc).__name__}; check the "
                "HF_ settings in the environment"
            ) from None
        yield


def failure_text(exc: Exception, *own: type[Exception]) -> str:
    """Why the command failed: the text of ``own`` errors, which onoats wrote.

    Of any other error only the type.
    """
    if isinstance(exc, HubUnavailableError):
        return str(exc)
    return one_line_error(exc) if isinstance(exc, own) else type(exc).__name__
