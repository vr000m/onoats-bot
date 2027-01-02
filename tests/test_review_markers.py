"""Contract checks for legacy and current Skein review markers."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CHECKER = Path(__file__).resolve().parents[1] / "scripts" / "check_review_markers.py"
PREFIX = (
    b"# Plan\r\n"
    b"```md\r\n"
    b"**Status**: fenced\r\n"
    b"```\r\n"
    b"**Status**: Not Started\r\n"
    b"**Completed**: YYYY-MM-DD\r\n"
    b"**Status**: duplicate\r\n"
    b"## Requirements\r\n"
    b"**Completed**: part of the contract\r\n"
    b"Implement the feature.\r\n\r\n"
)
MASKED_PREFIX = PREFIX.replace(b": Not Started\r\n", b":\r\n").replace(
    b": YYYY-MM-DD\r\n", b":\r\n"
)


class TestReviewMarkers(unittest.TestCase):
    def test_legacy_and_masked_markers(self):
        cases = [
            (PREFIX, b"workspace", b"new workspace", 0),
            (PREFIX, b"Not Started", b"In Progress", 1),
            (MASKED_PREFIX, b"Not Started", b"In Progress", 0),
            (MASKED_PREFIX, b"YYYY-MM-DD", b"2026-12-30", 0),
            (MASKED_PREFIX, b"fenced", b"altered", 1),
            (MASKED_PREFIX, b"duplicate", b"altered", 1),
            (MASKED_PREFIX, b"part of the contract", b"altered", 1),
            (MASKED_PREFIX, b"Implement the feature", b"Change the feature", 1),
        ]
        with tempfile.TemporaryDirectory() as directory:
            plan = Path(directory) / "plan.md"
            for signed, old, new, expected in cases:
                with self.subTest(field=old, masked=signed == MASKED_PREFIX):
                    digest = subprocess.run(
                        ["git", "hash-object", "--stdin"],
                        input=signed,
                        capture_output=True,
                        check=True,
                    ).stdout.strip()
                    marker = b"<!-- reviewed: 2026-12-30 @ " + digest + b" -->\r\n"
                    original = PREFIX + marker + b"\r\nworkspace\r\n"
                    plan.write_bytes(original.replace(old, new))
                    result = subprocess.run(
                        [sys.executable, str(CHECKER), str(plan)],
                        check=False,
                        capture_output=True,
                    )
                    self.assertEqual(
                        result.returncode, expected, result.stderr.decode()
                    )
