"""What the app embeds to install its runtime: the pinned ``uv``, the hashed
requirements files, the sdist exceptions and the build constraint (release plan,
requirements 5 and 12). A drift here would only show on a user's Mac.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tarfile
from hashlib import sha256
from pathlib import Path

import pytest
from _uvlock import REPO_ROOT, load_lock
from packaging.requirements import Requirement
from packaging.tags import compatible_tags, cpython_tags, mac_platforms
from packaging.utils import canonicalize_name, parse_wheel_filename

NATIVE = REPO_ROOT / "native"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
EXPORTS = {
    "requirements-runtime.txt": ("runtime-base", "runtime-diarization"),
    "requirements-whisper.txt": ("runtime-whisper",),
}
SKIP_VARIABLE = "ONOATS_SKIP_LOCK_EQUALITY"
REQUIRE_DARWIN = os.environ.get("ONOATS_REQUIRE_DARWIN_UPLOAD_TESTS") == "1"

# The oldest Mac the app supports, with the interpreter it installs.
MACOS = (14, 4)
PYTHON = (3, 12)
MARKERS = {
    "implementation_name": "cpython",
    "os_name": "posix",
    "platform_machine": "arm64",
    "platform_python_implementation": "CPython",
    "platform_system": "Darwin",
    "python_full_version": "3.12.0",
    "python_version": "3.12",
    "sys_platform": "darwin",
    "extra": "",
}


def _pin() -> tuple[str, str]:
    text = (NATIVE / "uv-pin.txt").read_text(encoding="utf-8")
    match = re.fullmatch(r"(\d+\.\d+\.\d+) ([0-9a-f]{64})\n", text)
    assert match, "native/uv-pin.txt must be one line: <version> <sha256>"
    return match[1], match[2]


def _entries(text: str) -> list[str]:
    """One string per requirement: its line and its hash lines, no comments."""
    lines = [ln for ln in text.splitlines() if ln.strip() and "#" != ln.strip()[0]]
    return "\n".join(lines).replace("\\\n", " ").splitlines()


def _requirement(entry: str) -> Requirement:
    return Requirement(entry.split(" --hash=")[0].strip())


def _packages(name: str) -> list[Requirement]:
    return [_requirement(e) for e in _entries((NATIVE / name).read_text("utf-8"))]


def _skip_when_the_lock_was_rewritten() -> None:
    if os.environ.get(SKIP_VARIABLE) == "1":
        pytest.skip(f"{SKIP_VARIABLE}=1: this run rewrote uv.lock")


def _pinned_uv() -> str:
    """The pinned uv, or a skip. In CI, where setup-uv installs it, a failure."""
    version, _ = _pin()
    found = []
    for candidate in (NATIVE / f"build/uv-{version}/uv", shutil.which("uv")):
        if candidate is None or not Path(candidate).exists():
            continue
        out = subprocess.run(
            [str(candidate), "--version"], capture_output=True, text=True, timeout=60
        ).stdout.split()
        if out[1:2] == [version]:
            return str(candidate)
        found.append(" ".join(out[:2]))
    message = f"uv {version} is needed (found {found}); run make -C native fetch-uv"
    if os.environ.get("CI") == "true":
        pytest.fail(message)
    pytest.skip(message)


def test_the_uv_pin_is_a_version_and_a_checksum():
    _pin()


def test_the_uv_download_is_not_tracked():
    result = subprocess.run(
        ["git", "check-ignore", "-q", "native/build/uv-x"], cwd=REPO_ROOT, timeout=30
    )
    assert result.returncode == 0


@pytest.mark.parametrize("name", EXPORTS)
def test_every_requirement_is_pinned_and_hashed(name):
    entries = _entries((NATIVE / name).read_text(encoding="utf-8"))
    assert entries
    for entry in entries:
        specs = list(_requirement(entry).specifier)
        assert [s.operator for s in specs] == ["=="], entry
        assert re.search(r" --hash=sha256:[0-9a-f]{64}(\s|$)", entry), entry
    names = {canonicalize_name(r.name) for r in _packages(name)}
    assert not names & {"onoats", "pytest", "ruff"}


@pytest.mark.parametrize(("name", "groups"), EXPORTS.items())
def test_the_requirements_file_equals_a_fresh_export(name, groups):
    _skip_when_the_lock_was_rewritten()
    result = subprocess.run(
        [
            _pinned_uv(),
            "export",
            "--frozen",
            *(arg for group in groups for arg in ("--only-group", group)),
            "--no-dev",
            "--no-emit-project",
            "--hashes",
            "--format",
            "requirements-txt",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    # Not the header, which names the uv command.
    assert _entries((NATIVE / name).read_text("utf-8")) == _entries(result.stdout), (
        f"native/{name} is stale: regenerate it (native/README.md)"
    )


def _supported_tags() -> set:
    platforms = list(mac_platforms(MACOS, "arm64"))
    return {
        *cpython_tags(PYTHON, platforms=platforms),
        *compatible_tags(PYTHON, interpreter="cp312", platforms=platforms),
    }


def _without_a_wheel(requirements: list[Requirement], lock: dict) -> set[str]:
    """The packages this Mac installs that have no wheel it can use."""
    tags = _supported_tags()
    names = set()
    for requirement in requirements:
        if requirement.marker and not requirement.marker.evaluate(MARKERS):
            continue
        name = canonicalize_name(requirement.name)
        (package,) = [
            p for p in lock[name] if requirement.specifier.contains(p["version"])
        ]
        files = [w["url"].rsplit("/", 1)[1] for w in package.get("wheels", ())]
        if not any(tags & parse_wheel_filename(file)[3] for file in files):
            names.add(name)
    return names


def test_the_sdist_list_is_the_packages_without_a_usable_wheel():
    _skip_when_the_lock_was_rewritten()
    requirements = [r for name in EXPORTS for r in _packages(name)]
    listed = (NATIVE / "runtime-sdist-allow.txt").read_text("utf-8").splitlines()
    assert listed == sorted(_without_a_wheel(requirements, load_lock()))


def test_the_sdist_rule_reads_markers_and_wheel_tags():
    def package(*wheels):
        urls = [{"url": f"https://x/p-1-{tag}.whl"} for tag in wheels]
        return [{"version": "1", "wheels": urls}]

    lock = {
        "pure": package("py3-none-any"),
        "mac": package("cp312-cp312-macosx_11_0_arm64"),
        "stable-abi": package("cp39-abi3-macosx_14_0_arm64"),
        "sdist-only": [{"version": "1"}],
        "linux-wheel": package("cp312-cp312-manylinux_2_28_aarch64"),
        "too-new-mac": package("cp312-cp312-macosx_15_0_arm64"),
        "other-python": package("cp313-cp313-macosx_11_0_arm64"),
        "linux-only": [{"version": "1"}],
    }
    requirements = [
        Requirement(f"{n}==1" + ("; sys_platform == 'linux'" * (n == "linux-only")))
        for n in lock
    ]
    assert _without_a_wheel(requirements, lock) == {
        "sdist-only",
        "linux-wheel",
        "too-new-mac",
        "other-python",
    }


def test_the_build_constraint_is_one_hashed_setuptools():
    text = (NATIVE / "runtime-build-constraints.txt").read_text(encoding="utf-8")
    assert re.fullmatch(
        r"setuptools==\d+(\.\d+)+ --hash=sha256:[0-9a-f]{64}\n", text
    ), text


def test_only_the_drift_workflow_skips_the_lock_comparisons():
    using = {p.name for p in WORKFLOWS.glob("*.yml") if SKIP_VARIABLE in p.read_text()}
    assert using == {"pipecat-drift.yml"}


def test_the_skip_variable_skips_exactly_the_three_comparisons():
    if os.environ.get(SKIP_VARIABLE) == "1":
        pytest.skip("this is the inner run")
    env = {**os.environ, SKIP_VARIABLE: "1"}
    env.pop("CI", None)
    env.pop("ONOATS_REQUIRE_DARWIN_UPLOAD_TESTS", None)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rs", "-k", "not make", __file__],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout
    skips = re.findall(rf"SKIPPED \[(\d+)\] .*{SKIP_VARIABLE}=1", result.stdout)
    assert sum(map(int, skips)) == 3, result.stdout


# --- the Makefile, in a copy of native/ ------------------------------------


def _need(what: str, ok: bool) -> None:
    if not ok:
        if REQUIRE_DARWIN:
            pytest.fail(f"{what}: ONOATS_REQUIRE_DARWIN_UPLOAD_TESTS=1")
        pytest.skip(what)


def _native_copy(tmp_path: Path, tarball: Path, checksum: str) -> tuple[Path, list]:
    """native/ with stand-ins for the two compiled binaries, so nothing compiles."""
    _need("needs macOS", sys.platform == "darwin")
    native = tmp_path / "native"
    shutil.copytree(
        NATIVE, native, ignore=shutil.ignore_patterns("build", "Onoats.app")
    )
    version, _ = _pin()
    (native / "uv-pin.txt").write_text(f"{version} {checksum}\n", encoding="utf-8")
    (native / "build").mkdir()
    for name in ("Onoats", "onoats-capturer"):
        (native / "build" / name).write_bytes(b"binary")
    return native, ["make", f"UV_TARBALL_URL=file://{tarball}"]


def _fake_tarball(tmp_path: Path) -> tuple[Path, str]:
    version, _ = _pin()
    binary = tmp_path / "uv"
    binary.write_text(f"#!/bin/sh\necho 'uv {version} (fake)'\n", encoding="utf-8")
    tarball = tmp_path / "uv.tar.gz"
    with tarfile.open(tarball, "w:gz") as tar:
        tar.add(binary, "uv-aarch64-apple-darwin/uv")
    return tarball, sha256(tarball.read_bytes()).hexdigest()


def _make(native: Path, argv: list, *targets: str, **env: str):
    return subprocess.run(
        [*argv, *targets],
        cwd=native,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_make_app_embeds_the_pinned_uv_and_each_install_file(tmp_path):
    tarball, checksum = _fake_tarball(tmp_path)
    native, make = _native_copy(tmp_path, tarball, checksum)
    result = _make(native, make, "app", "verify-resources")
    assert result.returncode == 0, result.stdout + result.stderr
    contents = native / "Onoats.app" / "Contents"
    version = subprocess.run(
        [str(contents / "Helpers/uv"), "--version"], capture_output=True, text=True
    )
    assert version.stdout.split()[1] == _pin()[0]
    sources = {*NATIVE.glob("requirements-*.txt"), *NATIVE.glob("runtime-*.txt")}
    # The host lists are pinned to Swift literals and are not shipped.
    sources = {p for p in sources if not p.name.endswith("-hosts.txt")}
    assert len(sources) == 4
    for source in sources:
        embedded = contents / "Resources" / source.name
        assert embedded.read_bytes() == source.read_bytes()


@pytest.mark.parametrize("cached", [False, True])
def test_make_refuses_a_uv_with_another_checksum(tmp_path, cached):
    """Also a cached download that was changed after it was checked."""
    tarball, checksum = _fake_tarball(tmp_path)
    native, make = _native_copy(tmp_path, tarball, checksum)
    if cached:
        assert _make(native, make, "app").returncode == 0
        (native / f"build/uv-{_pin()[0]}/uv.tar.gz").write_bytes(b"changed")
    tarball.write_bytes(tarball.read_bytes() + b"x")
    result = _make(native, make, "fetch-uv")
    assert result.returncode != 0
    assert "does not match the checksum" in result.stderr
    assert not any((native / f"build/uv-{_pin()[0]}").iterdir())
    if not cached:
        assert _make(native, make, "app").returncode != 0
        assert not (native / "Onoats.app/Contents/Helpers").exists()


def test_make_reuses_the_checked_download(tmp_path):
    tarball, checksum = _fake_tarball(tmp_path)
    native, make = _native_copy(tmp_path, tarball, checksum)
    assert _make(native, make, "fetch-uv").returncode == 0
    tarball.unlink()
    assert _make(native, make, "fetch-uv").returncode == 0


def test_the_real_uv_download_is_the_pinned_version():
    version, checksum = _pin()
    folder = NATIVE / f"build/uv-{version}"
    _need("run make -C native fetch-uv first", (folder / "uv").exists())
    assert sha256((folder / "uv.tar.gz").read_bytes()).hexdigest() == checksum
    out = subprocess.run([str(folder / "uv"), "--version"], capture_output=True)
    assert out.stdout.decode().split()[1] == version


@pytest.mark.parametrize(
    ("argument", "environment", "seam"),
    [
        (None, None, False),
        ("1", None, True),
        ("0", None, False),
        (None, "1", False),
    ],
)
def test_make_builds_the_installer_seam_only_from_the_command_line(
    tmp_path, argument, environment, seam
):
    tarball, checksum = _fake_tarball(tmp_path)
    native, make = _native_copy(tmp_path, tarball, checksum)
    (native / "build/Onoats").unlink()
    targets = ["-n", "app"] + ([f"DEBUG_INSTALLER={argument}"] if argument else [])
    env = {"DEBUG_INSTALLER": environment} if environment else {}
    result = _make(native, make, *targets, **env)
    assert result.returncode == 0, result.stderr
    assert ("-D DEBUG_INSTALLER" in result.stdout) is seam
    assert ('cp "build/Onoats-debug-installer"' in result.stdout) is seam
