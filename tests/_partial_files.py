"""A Hugging Face cache with old and new partial downloads, for the download commands."""

from __future__ import annotations

import os
import time
from pathlib import Path


class PartialFiles:
    """``check`` says which files must be gone: the old partial ones of ``repo`` only."""

    def __init__(self, hub: Path, repo: str) -> None:
        old = time.time() - 3700
        mine = hub / ("models--" + repo.replace("/", "--"))
        other = hub / "models--someone--else"
        self.gone = [
            mine / "blobs" / "abc.0123abcd.incomplete",
            mine / "blobs" / "abc.incomplete",  # an older huggingface_hub
        ]
        elsewhere = hub / "elsewhere"
        linked = mine / "blobs" / "linked.incomplete"
        folder = mine / "blobs" / "folder.incomplete"
        self.kept = [
            mine / "blobs" / "abc",
            mine / "blobs" / "new.0123abcd.incomplete",
            mine / "abc.0123abcd.incomplete",
            other / "blobs" / "abc.0123abcd.incomplete",
            elsewhere,
            linked,
            folder,
        ]
        for path in [*self.gone, *self.kept]:
            if path in (linked, folder):
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
            if not path.name.startswith("new."):
                os.utime(path, (old, old))
        linked.symlink_to(elsewhere)
        os.utime(linked, (old, old), follow_symlinks=False)
        folder.mkdir()
        os.utime(folder, (old, old))

    def check(self, *, deleted: bool = True) -> None:
        assert [path for path in self.gone if path.exists()] == (
            [] if deleted else self.gone
        )
        assert [path for path in self.kept if not os.path.lexists(path)] == []
