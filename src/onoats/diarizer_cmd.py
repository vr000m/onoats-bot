"""``onoats diarizer status [--json] | download``: the speaker-labels model.

Shaped like ``onoats model``. ``status`` is a non-downloading probe of the model's
file set and imports neither ``mlx`` nor ``onoats.runtime``; ``download`` fetches it
into the Hugging Face cache and fails with a redacted one-line error. A cancelled or
failed download reads as not cached, so the app writes ``[stt].diarization = true``
only after ``status`` says cached. ``status --json`` also says whether the
``diarization`` extra (``mlx_audio``) is installed, so the app does not download
a model that this install cannot use.
"""

from __future__ import annotations

import argparse
import json
import sys

from onoats._redact import one_line_error
from onoats.stt import diarization_model

SCHEMA = 1


def _status(args: argparse.Namespace) -> int:
    cached = diarization_model.weights_cached()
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
        diarization_model.download()
    except Exception as exc:  # noqa: BLE001 - every failure is one redacted line
        print(f"diarizer: download failed ({one_line_error(exc)})", file=sys.stderr)
        return 1
    if not diarization_model.weights_cached():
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
    return args.run(args)
