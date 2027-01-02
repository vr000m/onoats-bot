"""MLX must be a release whose Metal kernel cache is safe with several threads.

With speaker labels on, a Whisper decode and the diarizer use MLX at the same time.
Up to mlx 0.32.0, two threads that used a new kernel together changed one hash map
under a shared lock, and the process could hang or crash (ml-explore/mlx#4043).
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.version import Version

REPO_ROOT = Path(__file__).resolve().parent.parent
FIRST_FIXED = Version("0.32.1")

# Eight threads ask for the same 200 kernels in the same order, so they keep
# reaching the cache together. On mlx 0.31.2 one process failed in about 7 of 10
# runs, hence several processes.
PROCESSES = 5
TIME_LIMIT_SEC = 180  # a hang never ends; a busy Mac took over 60 s
FIRST_USE = """
import threading
import mlx.core as mx

def kernel(n):
    call = mx.fast.metal_kernel(
        name=f"onoats_test_{n}", input_names=["x"], output_names=["y"],
        source=f"uint i = thread_position_in_grid.x; y[i] = x[i] + {n}.0f;",
    )
    return lambda x: call(
        inputs=[x], grid=(1, 1, 1), threadgroup=(1, 1, 1),
        output_shapes=[(1,)], output_dtypes=[mx.float32],
    )[0]

kernels = [kernel(n) for n in range(200)]
right = []
barrier = threading.Barrier(8)

def work():
    x = mx.zeros((1,))
    mx.eval(x)
    barrier.wait()
    right.append(all(k(x).item() == n for n, k in enumerate(kernels)))

threads = [threading.Thread(target=work, daemon=True) for _ in range(8)]
for t in threads:
    t.start()
for t in threads:
    t.join()
assert right == [True] * 8, right
"""


@pytest.mark.skipif(
    sys.platform != "darwin" or importlib.util.find_spec("mlx") is None,
    reason="needs mlx on Apple Silicon (the macos or diarization extra)",
)
def test_threads_can_use_new_kernels_together():
    for n in range(PROCESSES):
        try:
            done = subprocess.run(
                [sys.executable, "-c", FIRST_USE],
                capture_output=True,
                text=True,
                timeout=TIME_LIMIT_SEC,
            )
        except subprocess.TimeoutExpired:
            pytest.fail(f"process {n + 1} hung: MLX's kernel cache is not thread-safe")
        assert done.returncode == 0, (n + 1, done.returncode, done.stderr[-2000:])


@pytest.mark.parametrize("extra", ["macos", "diarization"])
def test_extras_need_an_mlx_with_a_thread_safe_kernel_cache(extra):
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]
    requirements = [Requirement(r) for r in project["optional-dependencies"][extra]]
    (mlx,) = [r for r in requirements if r.name == "mlx"]
    assert mlx.marker is None
    # Neither may be let in: 0.32.0 still has the bug.
    assert not any(mlx.specifier.contains(v) for v in ("0.31.2", "0.32.0"))
    assert mlx.specifier.contains(str(FIRST_FIXED))


def test_locked_mlx_has_a_thread_safe_kernel_cache():
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text())
    locked = {
        p["name"]: Version(p["version"])
        for p in lock["package"]
        if p["name"] in ("mlx", "mlx-metal")
    }
    assert locked.keys() == {"mlx", "mlx-metal"}
    assert len(set(locked.values())) == 1, locked
    assert min(locked.values()) >= FIRST_FIXED
