"""The managed runtime's package sets are ``[dependency-groups]`` of pyproject.toml.

The app installs hashed requirements files exported from these groups (release plan
requirement 12), so a drift between a group and the package, or a package that needs
something no group carries, would only show on a user's Mac. Everything here reads
``pyproject.toml`` and ``uv.lock``; nothing is installed.
"""

from __future__ import annotations

import ast
import tomllib
from collections import defaultdict
from pathlib import Path

import pytest
from _uvlock import REPO_ROOT, closure, group_seeds, load_lock
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

GROUPS = ("runtime-base", "runtime-diarization", "runtime-whisper")
DEFAULT_SET = ("runtime-base", "runtime-diarization")

# The default set is the base plus the diarizer; Whisper is the one add-on.
_NOT_IN_THE_DEFAULT_SET = [
    "pyaudio",
    "torch",
    "mlx-whisper",
    "faster-whisper",
    "ctranslate2",
    "opencv-python-headless",
    "grpcio",
    "deepgram-sdk",
]

# The pipecat extras of [project].dependencies that no group carries. `deepgram`
# lists no packages in pipecat 1.19 (docs/decisions/20261223-deepgram-needs-no-
# runtime-add-on.md); the others bring packages nothing in src/onoats imports at
# module level. `whisper` is in runtime-whisper. A new extra in [project] or a new
# group entry fails the comparison below, so the list is changed on purpose.
_DROPPED_PIPECAT_EXTRAS = {"deepgram", "google", "runner", "soundfile", "webrtc"}

# What each dropped extra installs, as module names. An unconditional import of one
# at the top of a module would fail the whole managed runtime, not one feature.
_DROPPED_MODULES = {
    "deepgram": ("deepgram",),
    "google": ("google", "pipecat.services.google"),
    "runner": ("fastapi", "uvicorn", "pipecat.runner"),
    "soundfile": ("soundfile",),
    "webrtc": ("aiortc", "cv2", "av", "pipecat.transports.smallwebrtc"),
}


def _pyproject() -> dict:
    with (REPO_ROOT / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)


def _requirements(specs) -> list[Requirement]:
    assert all(isinstance(spec, str) for spec in specs), (
        "a group entry that is not a plain requirement (an include-group?) needs "
        "this test to follow it"
    )
    return [Requirement(spec) for spec in specs]


def _group(name: str) -> list[Requirement]:
    groups = _pyproject()["dependency-groups"]
    assert name in groups, f"[dependency-groups] has no {name!r}"
    return _requirements(groups[name])


def _project_requirements() -> list[Requirement]:
    project = _pyproject()["project"]
    specs = list(project["dependencies"])
    for extra in project["optional-dependencies"].values():
        specs += extra
    return _requirements(specs)


def _names(requirements) -> set[str]:
    return {canonicalize_name(r.name) for r in requirements}


def _closure_of(group: str) -> set[str]:
    lock = load_lock()
    return closure(lock, group_seeds(lock, group))


def test_the_three_groups_exist():
    groups = _pyproject()["dependency-groups"]
    assert set(GROUPS) <= set(groups)
    assert "dev" in groups  # the test tooling stays where it was


def test_the_groups_are_not_in_the_wheel_metadata():
    project = _pyproject()["project"]
    assert not set(GROUPS) & set(project.get("optional-dependencies", {}))


def test_every_name_shared_with_the_package_has_its_specifier():
    reference: dict[str, set[str]] = defaultdict(set)
    for requirement in _project_requirements():
        reference[canonicalize_name(requirement.name)].add(str(requirement.specifier))
    shared: set[str] = set()
    for group in GROUPS:
        for requirement in _group(group):
            name = canonicalize_name(requirement.name)
            if name in reference:
                shared.add(name)
                assert str(requirement.specifier) in reference[name], (
                    f"{group}: {requirement} drifted from the package's "
                    f"{sorted(reference[name])}"
                )
    expected = {
        "pipecat-ai",
        "pipecat-local-stt-server",
        "websockets",
        "numpy",
        "python-dotenv",
        "loguru",
        "aiohttp",
        "mlx-audio",
        "mlx-whisper",
    }
    assert expected <= shared, f"no group carries {sorted(expected - shared)}"


@pytest.mark.parametrize("group", DEFAULT_SET)
def test_the_default_set_closure_holds_nothing_of_the_whisper_add_on(group):
    names = _closure_of(group)
    leaked = [name for name in _NOT_IN_THE_DEFAULT_SET if name in names]
    assert not leaked, f"{group} pulls in {leaked}"


def test_the_whisper_closure_holds_both_whisper_backends():
    names = _closure_of("runtime-whisper")
    # pipecat's Whisper module imports faster-whisper at module top, even for MLX.
    assert {"mlx-whisper", "faster-whisper"} <= names
    assert "pyaudio" not in names


def test_the_base_closure_holds_aiohttp():
    """The diarized Deepgram path posts with it, and pipecat brings it in."""
    assert "aiohttp" in _closure_of("runtime-base")


def test_the_diarization_closure_holds_what_the_model_load_needs():
    names = _closure_of("runtime-diarization")
    # Without transformers the import succeeds and the model load fails.
    assert {"mlx-audio", "mlx", "huggingface-hub", "transformers"} <= names


def test_every_package_dependency_is_in_the_default_set():
    in_default = _names(r for group in DEFAULT_SET for r in _group(group))
    project = _requirements(_pyproject()["project"]["dependencies"])
    missing = sorted(_names(project) - in_default)
    assert not missing, (
        f"{missing} are dependencies of the package but in no default-set group, "
        "so the managed runtime would lack them"
    )


def test_the_pipecat_extras_left_out_are_exactly_the_listed_ones():
    project_extras: set[str] = set()
    for requirement in _requirements(_pyproject()["project"]["dependencies"]):
        if canonicalize_name(requirement.name) == "pipecat-ai":
            project_extras |= requirement.extras
    in_groups: set[str] = set()
    for group in GROUPS:
        for requirement in _group(group):
            if canonicalize_name(requirement.name) == "pipecat-ai":
                in_groups |= requirement.extras
    assert project_extras - in_groups == _DROPPED_PIPECAT_EXTRAS
    assert in_groups <= project_extras, (
        f"a group names pipecat extras the package does not: "
        f"{sorted(in_groups - project_extras)}"
    )


def _top_level_imports(path: Path) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Import):
            found += [(node.lineno, alias.name) for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.append((node.lineno, node.module))
    return found


def test_no_module_imports_a_dropped_extra_at_the_top():
    banned = [module for modules in _DROPPED_MODULES.values() for module in modules]
    offenders = []
    for path in sorted((REPO_ROOT / "src").rglob("*.py")):
        for line, name in _top_level_imports(path):
            for module in banned:
                if name == module or name.startswith(module + "."):
                    offenders.append(f"{path.relative_to(REPO_ROOT)}:{line} {name}")
    assert not offenders, (
        "imported at module level, but the managed runtime installs no such extra: "
        f"{offenders}"
    )


def test_the_macos_extra_refuses_a_numba_without_wheels_for_our_pythons():
    """uv goes back to a numba with no numpy cap when numpy is newer than the cap of
    the current one, and 0.53.1 does not build on Python 3.12."""
    extra = _pyproject()["project"]["optional-dependencies"]["macos"]
    numba = [r for r in _requirements(extra) if canonicalize_name(r.name) == "numba"]
    assert len(numba) == 1, "the macos extra must give numba a floor"
    for too_old in ("0.53.1", "0.60.0"):  # 0.60 has no wheel for Python 3.13
        assert not numba[0].specifier.contains(too_old)
    assert numba[0].specifier.contains("0.61.0")
