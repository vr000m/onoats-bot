"""``onoats diarizer status [--json] | download``: the speaker-labels model.

Shaped like ``onoats model``. ``status`` is a non-downloading probe of the model's
file set and imports neither ``mlx`` nor ``onoats.runtime``; ``download`` fetches it
into the Hugging Face cache. A failure is one line with at most the type of the error
(``stt/hf_hub.py``). A cancelled or failed download reads as not cached, so the app
writes ``[stt].diarization = true`` only after ``status`` says cached.
Both read a checkout's ``src/.env`` first, as the recorder does, because it can name
another cache (``HF_HOME``). Ctrl+C is one line and exit 130, also during a download,
which it leaves running: the process ends through ``_event_loop.exit_code_of``.
``status --json`` also says whether the ``diarization`` extra (``mlx_audio``) is
installed, so the app does not download a model that this install cannot use.
"""

from __future__ import annotations

import argparse
import json
import sys

from onoats._event_loop import run_command_coroutine, run_in_own_thread
from onoats.config import load_dev_env_for_command
from onoats.stt import diarization_model
from onoats.stt.hf_hub import failure_text, quiet_hub, remove_old_partials

SCHEMA = 1


def _status(args: argparse.Namespace) -> int:
    try:
        with quiet_hub():
            cached = diarization_model.weights_cached()
    except Exception as exc:  # noqa: BLE001 - every failure is one line
        print(f"diarizer: status failed ({failure_text(exc)})", file=sys.stderr)
        return 1
    if args.json:
        print(
            json.dumps(
                {
                    "schema": SCHEMA,
                    "repo_id": diarization_model.REPO_ID,
                    "cached": cached,
                    "extra_installed": diarization_model.extra_installed(),
                },
                separators=(",", ":"),
            )
        )
    else:
        print("cached" if cached else "not cached")
    return 0


def _download(_args: argparse.Namespace) -> int:
    try:
        with quiet_hub():
            remove_old_partials(diarization_model.REPO_ID)
            # huggingface_hub fetches in threads that Python waits for, at Ctrl+C too:
            # called directly, the command would go on until the file is complete.
            run_command_coroutine(lambda: run_in_own_thread(diarization_model.download))
            cached = diarization_model.weights_cached()
    except Exception as exc:  # noqa: BLE001 - every failure is one line
        print(f"diarizer: download failed ({failure_text(exc)})", file=sys.stderr)
        return 1
    if not cached:
        print(
            "diarizer: the download finished but the model is still not complete",
            file=sys.stderr,
        )
        return 1
    print("cached")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="onoats diarizer",
        description="Check or download the speaker-labels (diarization) model.",
    )
    sub = parser.add_subparsers(dest="action", required=True, metavar="<action>")
    status = sub.add_parser(
        "status", help="Say whether the model is in the local cache (no network)."
    )
    status.add_argument("--json", action="store_true", help="One JSON line.")
    status.set_defaults(run=_status)
    sub.add_parser("download", help="Download the model.").set_defaults(run=_download)
    return parser


def main(argv: list[str]) -> int:
    args = _parser().parse_args(argv)
    stderr = sys.stderr  # quiet_hub can still hold it back after Ctrl+C
    try:
        return _run(args)
    except KeyboardInterrupt:
        print(f"diarizer: {args.action} stopped", file=stderr, flush=True)
        return 130


def _run(args: argparse.Namespace) -> int:
    try:
        # Before huggingface_hub is imported: it reads HF_HOME and the rest only then.
        load_dev_env_for_command()
    except ValueError as exc:
        print(f"diarizer: {exc}", file=sys.stderr)
        return 1
    return args.run(args)
