#!/usr/bin/env python3
"""Print the pytest arguments of one CI shard (stdlib only).

``ci.yml`` runs the suite as ``COUNT`` parallel jobs; each calls::

    uv run pytest -q $(python3 scripts/ci_shard.py <shard>)

Shards 1 and 2 run the files listed below, the slowest ones. The last shard runs
everything else, as ``--ignore`` arguments, so a new test file is run by default and no
file can be left out. The sizes in the comments are the ``Tests`` step on CI (PR #84,
2026-12-29); the setup before it varies by minutes with the apt mirror, so judge a
shard by that step, not by the job time.
``tests/test_ci_shards.py`` pins that every file runs in exactly one shard.

To rebalance, move a file between the tuples; keep the two release-script files
together (they send signals and are the most timing-sensitive).
"""

from __future__ import annotations

import sys

COUNT = 3

SHARDS: dict[int, tuple[str, ...]] = {
    # CI: 108 s before whisper_model_command and hf_hub_output moved in
    1: (
        "test_release_upload_script.py",
        "test_release_install_script.py",
        "test_release_meta.py",
        "test_start_record.py",
        "test_whisper_model_command.py",
        "test_hf_hub_output.py",
    ),
    # CI: 241 s
    # The last shard (every other file) was 328 s on CI before those two moved out.
    2: (
        "test_deepgram_stamping.py",
        "test_speech_open_at_stop.py",
        "test_socket_supervisor.py",
        "test_deepgram_reconnect.py",
    ),
}


def listed() -> tuple[str, ...]:
    return tuple(name for names in SHARDS.values() for name in names)


def pytest_args(shard: int) -> list[str]:
    """The files of ``shard``, or for the last shard an ignore for every listed file."""
    if not 1 <= shard <= COUNT:
        raise ValueError(f"shard must be 1 to {COUNT}, not {shard}")
    if shard in SHARDS:
        return [f"tests/{name}" for name in SHARDS[shard]]
    return [f"--ignore=tests/{name}" for name in listed()]


def main(argv: list[str]) -> int:
    try:
        (number,) = argv
        print("\n".join(pytest_args(int(number))))
    except ValueError as exc:
        print(f"ci_shard.py: {exc}; usage: ci_shard.py <1-{COUNT}>", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
