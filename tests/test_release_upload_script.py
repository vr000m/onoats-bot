"""native/release_upload.sh uploads the signed app to a draft release. Every refusal
must happen before anything is uploaded, and an upload is reachable only when all
gates pass.

Every `gh` call here goes through the recording `fake-gh` fixture in a
credential-free harness; no test contacts GitHub. The other tools are stubbed
through the `--selftest` overrides and each stub records its argv and the
environment values the cases assert.
"""

from __future__ import annotations

import hashlib
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "native" / "release_upload.sh"
DMG_BUILDER = ROOT / "native" / "build_release_dmg.sh"
DMG_LAYOUT = ROOT / "native" / "dmg" / "DS_Store"
README = ROOT / "native" / "README.md"
REQUIREMENT = ROOT / "native" / "release-requirement.txt"
NATIVE_GITIGNORE = ROOT / "native" / ".gitignore"

SLUG = "github.com/vr000m/onoats-bot"
TAG = "v1.9.0"
ZIP = "Onoats-1.9.0.zip"
SUM = "Onoats-1.9.0.zip.sha256"
REQ_LINE = 'designated => identifier "net.varunsingh.onoats" and certificate leaf = H"0123456789abcdef0123456789abcdef01234567"'
CDHASH = "0123456789abcdef0123456789abcdef01234567"
OTHER_CDHASH = "fedcba9876543210fedcba9876543210fedcba98"
DITTO_C_FLAGS = ["-c", "-k", "--keepParent", "--norsrc", "--noextattr", "--noqtn"]

DARWIN = sys.platform == "darwin"
REQUIRE_DARWIN = os.environ.get("ONOATS_REQUIRE_DARWIN_UPLOAD_TESTS") == "1"
GIT = shutil.which("git") or "/usr/bin/git"
JQ = shutil.which("jq")

pytestmark = pytest.mark.skipif(not SCRIPT.exists(), reason="native tree not present")

SCRUBBED = [
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GH_HOST",
    "GH_REPO",
]
TOOL_VARS = [
    "ONOATS_UPLOAD_CODESIGN",
    "ONOATS_UPLOAD_DITTO",
    "ONOATS_UPLOAD_SHASUM",
    "ONOATS_UPLOAD_GIT",
    "ONOATS_UPLOAD_PLISTBUDDY",
    "ONOATS_UPLOAD_ZIPINFO",
]
REQUIRED_VARS = [*TOOL_VARS, "ONOATS_UPLOAD_APP", "ONOATS_UPLOAD_OUT"]
HOSTILE_NAMES = [
    "codesign",
    "ditto",
    "git",
    "shasum",
    "zipinfo",
    "gh",
    "mktemp",
    "readlink",
    "rm",
    "jq",
]

US = "\x1f"
# What the app cannot install or record without.
APP_PARTS = [
    "MacOS/Onoats",
    "MacOS/onoats-capturer",
    "Helpers/uv",
    "Resources/requirements-runtime.txt",
    "Resources/requirements-whisper.txt",
    "Resources/runtime-sdist-allow.txt",
    "Resources/runtime-build-constraints.txt",
]
UV_STUB = "#!/bin/sh\necho 'uv 0.14.0 (5fa93ac02 2026-12-17 aarch64-apple-darwin)'\n"
LISTING_OK = "Onoats.app/\nOnoats.app/Contents/\nOnoats.app/Contents/Info.plist\n"

_PREAMBLE = r"""#!/bin/bash
t='@T@'; ctl="$t/ctl"; log="$t/log"; name='@NAME@'
printf '%s\037' "$@" >> "$log/$name.calls"; printf '\n' >> "$log/$name.calls"
for v in GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_INDEX_FILE GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE GH_HOST GH_REPO GH_TOKEN GITHUB_TOKEN GH_ENTERPRISE_TOKEN PATH; do
  eval "val=\${$v-<unset>}"
  printf '%s=%s\037' "$v" "$val"
done >> "$log/$name.env"
printf '\n' >> "$log/$name.env"
hold() {
  if [ -e "$ctl/hold.$1" ]; then
    : > "$ctl/ready.$1"
    n=0
    while [ ! -e "$ctl/release.$1" ]; do
      sleep 0.05; n=$((n + 1)); [ "$n" -gt 600 ] && exit 3
    done
  fi
}
"""

_CODESIGN = r"""
last="${@: -1}"
case "$last" in "@APP@"*) who=src ;; *) who=copy ;; esac
if [ "$1" = "--verify" ]; then
  [ "$who" = copy ] && hold codesign-copy
  if [ -e "$ctl/fail.verify_$who" ]; then echo "invalid signature ($who)" >&2; exit 1; fi
  exit 0
fi
if [ "$1" = "-dr" ]; then
  if [ -e "$ctl/dr.out" ]; then cat "$ctl/dr.out"; else printf '%s\n' '@REQ@'; fi
  exit 0
fi
if [ "$1" = "-dvvv" ]; then
  if [ -e "$ctl/dvvv.$who.raw" ]; then cat "$ctl/dvvv.$who.raw" >&2; exit 0; fi
  h='@CDHASH@'; [ -e "$ctl/cdhash.$who" ] && h=$(cat "$ctl/cdhash.$who")
  printf 'Executable=%s\nIdentifier=net.varunsingh.onoats\nCDHash=%s\n' "$last" "$h" >&2
  exit 0
fi
exit 0
"""

_DITTO = r"""
if [ "$1" = "-c" ]; then
  hold ditto-c
  [ -e "$ctl/fail.ditto_c" ] && { echo "ditto: cannot create" >&2; exit 1; }
  printf 'PK-fake-zip-bytes' > "${@: -1}"
  exit 0
fi
if [ "$1" = "-x" ]; then
  hold ditto-x
  [ -e "$ctl/fail.ditto_x" ] && { echo "ditto: cannot extract" >&2; exit 1; }
  mkdir -p "${@: -1}/Onoats.app/Contents"
  exit 0
fi
exit 0
"""

_ZIPINFO = r"""
if [ -e "$ctl/zip.listing" ]; then cat "$ctl/zip.listing"; else printf '%s' '@LISTING@'; fi
exit 0
"""

_SHASUM = r"""
if [ -e "$ctl/fail.shasum_check" ]; then
  for a in "$@"; do [ "$a" = "-c" ] && { echo "FAILED" >&2; exit 1; }; done
fi
if [ -x /usr/bin/shasum ]; then exec /usr/bin/shasum "$@"; fi
if [ "$1" = "-a" ]; then shift 2; fi
exec sha256sum "$@"
"""

_GIT = r"""
exec '@GIT@' "$@"
"""

_GH = r"""
case "$1 $2" in
  "auth status")
    [ -e "$ctl/auth.fail" ] && { echo "You are not logged in" >&2; exit 1; }
    exit 0 ;;
  "release view")
    n=$(( $(cat "$ctl/.nview" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$ctl/.nview"
    [ "$n" = 1 ] && hold gh-view
    f="$ctl/view.$n"
    [ -e "$f.out" ] || [ -e "$f.err" ] || [ -e "$f.rc" ] || f="$ctl/view"
    [ -e "$f.out" ] && cat "$f.out"
    [ -e "$f.err" ] && cat "$f.err" >&2
    [ -e "$f.rc" ] && exit "$(cat "$f.rc")"
    exit 0 ;;
  "release upload")
    hold gh-upload
    [ -e "$ctl/upload.rc" ] && exit "$(cat "$ctl/upload.rc")"
    exit 0 ;;
esac
exit 0
"""

_PLISTBUDDY = """#!@PY@
import plistlib, sys
t = {t!r}
a = sys.argv[1:]
with open(t + "/log/plistbuddy.calls", "a") as fh:
    fh.write("\\x1f".join(a) + "\\x1f\\n")
cmd = a[a.index("-c") + 1]
try:
    with open(a[-1], "rb") as fh:
        d = plistlib.load(fh)
except Exception:
    print("File Doesn't Exist, Will Create: " + a[-1], file=sys.stderr)
    sys.exit(1)
key = cmd.split(":", 1)[1]
if key not in d:
    print('Print: Entry, ":%s", Does Not Exist' % key, file=sys.stderr)
    sys.exit(1)
print(d[key])
"""


def _write_exec(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


def _stub(h: Harness, name: str, body: str) -> Path:
    path = h.stubs / name
    text = (_PREAMBLE + body).replace("@T@", str(h.t)).replace("@NAME@", name)
    text = (
        text.replace("@APP@", str(h.app))
        .replace("@REQ@", REQ_LINE)
        .replace("@CDHASH@", CDHASH)
        .replace("@LISTING@", LISTING_OK)
        .replace("@GIT@", GIT)
    )
    _write_exec(path, text)
    return path


class Harness:
    """A temp repo holding a copy of the script, a fixture app and recording stubs.

    The repo (`root/repo`) is separate from the test directory (`root/t`), which
    holds `out/` and `fake-gh`, so neither is seen by gate 4's `git status`.
    """

    def __init__(
        self,
        root: Path,
        *,
        tag: str = TAG,
        app_version: str | None = "1.9.0",
        req: bytes | None = (REQ_LINE + "\n").encode(),
        annotated: bool = True,
        make_tag: bool = True,
        commit: bool = True,
        app_dir: bool = True,
    ) -> None:
        self.root = root.resolve()
        self.tag = tag
        self.annotated = annotated
        self.make_tag = make_tag
        self.repo = self.root / "repo"
        self.native = self.repo / "native"
        self.app = self.native / "Onoats.app"
        self.script = self.native / "release_upload.sh"
        self.t = self.root / "t"
        self.out = self.t / "out"
        self.ctl = self.t / "ctl"
        self.log = self.t / "log"
        self.stubs = self.root / "stubs"
        self.hostile = self.root / "hostile"
        self.home = self.root / "home"
        self.tmp = self.root / "tmp"
        for d in (
            self.native,
            self.repo / "scripts",
            self.out,
            self.ctl,
            self.log,
            self.stubs,
            self.hostile,
            self.home / "gh-config",
            self.tmp,
        ):
            d.mkdir(parents=True, exist_ok=True)
        shutil.copy(SCRIPT, self.script)
        self.script.chmod(0o755)
        if NATIVE_GITIGNORE.exists():
            shutil.copy(NATIVE_GITIGNORE, self.native / ".gitignore")
        else:
            (self.native / ".gitignore").write_text("Onoats.app/\nbuild/\n")
        if req is not None:
            (self.native / "release-requirement.txt").write_bytes(req)
        _write_exec(
            self.repo / "scripts" / "release_check.sh",
            f"#!/bin/bash\necho called >> '{self.log}/release_check.called'\n",
        )
        (self.repo / "tracked.txt").write_text("tracked\n")
        (self.native / "uv-pin.txt").write_text(f"0.14.0 {'a' * 64}\n")
        if app_dir:
            self._write_app(app_version)
        self._write_stubs()
        if commit:
            self.commit()

    def _write_app(self, version: str | None) -> None:
        (self.app / "Contents" / "MacOS").mkdir(parents=True, exist_ok=True)
        info: dict[str, object] = {"CFBundleIdentifier": "net.varunsingh.onoats"}
        if version is not None:
            info["CFBundleShortVersionString"] = version
        with open(self.app / "Contents" / "Info.plist", "wb") as fh:
            plistlib.dump(info, fh)
        for part in APP_PARTS:
            (self.app / "Contents" / part).parent.mkdir(exist_ok=True)
            (self.app / "Contents" / part).write_text("binary\n")
            if part == "Helpers/uv":
                _write_exec(self.app / "Contents" / part, UV_STUB)
            if part.startswith("Resources/"):
                (self.native / Path(part).name).write_text("binary\n")

    def _write_stubs(self) -> None:
        _stub(self, "codesign", _CODESIGN)
        _stub(self, "ditto", _DITTO)
        _stub(self, "zipinfo", _ZIPINFO)
        _stub(self, "shasum", _SHASUM)
        _stub(self, "git", _GIT)
        _stub(self, "gh", _GH)
        gh = self.t / "fake-gh"
        shutil.move(self.stubs / "gh", gh)
        _write_exec(
            self.stubs / "plistbuddy",
            _PLISTBUDDY.replace("@PY@", sys.executable).format(t=str(self.t)),
        )
        for name in HOSTILE_NAMES:
            _write_exec(
                self.hostile / name,
                f"#!/bin/bash\necho ran >> '{self.log}/hostile.{name}'\nexit 99\n",
            )

    def git(self, *args: str, cwd: Path | None = None) -> str:
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(self.home),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        res = subprocess.run(
            [
                GIT,
                "-C",
                str(cwd or self.repo),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "tag.gpgsign=false",
                *args,
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        return res.stdout.strip()

    def commit(self) -> None:
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "fixture")
        if self.make_tag:
            if self.annotated:
                self.git("tag", "-a", self.tag, "-m", "fixture")
            else:
                self.git("tag", self.tag)

    def env(self) -> dict[str, str]:
        return {
            "HOME": str(self.home),
            "GH_CONFIG_DIR": str(self.home / "gh-config"),
            "PATH": f"{self.hostile}:/usr/bin:/bin",
            "TMPDIR": str(self.tmp),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "ONOATS_UPLOAD_CODESIGN": str(self.stubs / "codesign"),
            "ONOATS_UPLOAD_DITTO": str(self.stubs / "ditto"),
            "ONOATS_UPLOAD_SHASUM": str(self.stubs / "shasum"),
            "ONOATS_UPLOAD_GIT": str(self.stubs / "git"),
            "ONOATS_UPLOAD_PLISTBUDDY": str(self.stubs / "plistbuddy"),
            "ONOATS_UPLOAD_ZIPINFO": str(self.stubs / "zipinfo"),
            "ONOATS_UPLOAD_APP": str(self.app),
            "ONOATS_UPLOAD_OUT": str(self.out),
        }

    def _full_env(self, env, omit) -> dict[str, str]:
        e = self.env()
        for k in omit:
            e.pop(k, None)
        for k, v in (env or {}).items():
            if v is None:
                e.pop(k, None)
            else:
                e[k] = v
        return e

    def run(
        self, *args: str, env=None, omit=(), script: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/bash", script or str(self.script), *args],
            env=self._full_env(env, omit),
            capture_output=True,
            text=True,
            timeout=120,
            cwd=str(self.root),
        )

    def selftest(
        self, *extra: str, tag: str | None = None, env=None, omit=(), script=None
    ):
        return self.run(
            "--selftest",
            self.tag if tag is None else tag,
            *extra,
            env=env,
            omit=omit,
            script=script,
        )

    def popen(self, *extra: str) -> subprocess.Popen[str]:
        return subprocess.Popen(
            ["/bin/bash", str(self.script), "--selftest", self.tag, *extra],
            env=self._full_env(None, ()),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=str(self.root),
        )

    def set(self, name: str, text: str = "") -> None:
        (self.ctl / name).write_text(text)

    def calls(self, name: str) -> list[list[str]]:
        path = self.log / f"{name}.calls"
        if not path.exists():
            return []
        return [
            line.split(US)[:-1] for line in path.read_text().split("\n") if line != ""
        ] or []

    def envs(self, name: str) -> list[dict[str, str]]:
        path = self.log / f"{name}.env"
        if not path.exists():
            return []
        return [
            dict(p.split("=", 1) for p in line.split(US)[:-1])
            for line in path.read_text().split("\n")
            if line
        ]

    def gh_calls(self) -> list[list[str]]:
        return self.calls("gh") if (self.log / "gh.calls").exists() else []

    def release_calls(self, sub: str) -> list[list[str]]:
        return [c for c in self.gh_calls() if c[:2] == ["release", sub]]

    def out_dirs(self) -> list[Path]:
        return sorted(self.out.iterdir())

    def hostile_ran(self) -> list[str]:
        return sorted(p.name for p in self.log.glob("hostile.*"))


@pytest.fixture
def short_tmp():
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="ru") as name:
        yield Path(name)


@pytest.fixture
def make(short_tmp):
    count = 0

    def factory(**kwargs) -> Harness:
        nonlocal count
        count += 1
        root = short_tmp / f"c{count}"
        root.mkdir()
        return Harness(root, **kwargs)

    return factory


def blob(res: subprocess.CompletedProcess[str]) -> str:
    return res.stdout + res.stderr


def flag_value(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


def gate7_filter() -> str:
    text = SCRIPT.read_text()
    pairs = [
        (m.group(1), m.group(2) or m.group(3))
        for m in re.finditer(
            r"""^\s*readonly\s+(\w+)=(?:'([^']*)'|"([^"]*)")""", text, re.MULTILINE
        )
        if "isDraft" in (m.group(2) or m.group(3) or "")
    ]
    assert len(pairs) == 1, "the gate 7 filter must live in one readonly variable"
    return pairs[0][1]


def assert_refused(h: Harness, res, *, tmp_clean: bool = True) -> None:
    assert res.returncode != 0, blob(res)
    assert "release_upload:" in res.stderr, res.stderr
    assert h.release_calls("upload") == []
    assert not any("--clobber" in c for c in h.gh_calls())
    assert h.out_dirs() == []
    if tmp_clean:
        assert list(h.tmp.iterdir()) == []
    assert h.hostile_ran() == []


def assert_no_early_work(h: Harness) -> None:
    assert h.gh_calls() == []
    assert h.calls("ditto") == []


def tree_digest(path: Path) -> str:
    digest = hashlib.sha256()
    for item in sorted(path.rglob("*")):
        digest.update(str(item.relative_to(path)).encode())
        digest.update(oct(item.stat().st_mode).encode())
        if item.is_file():
            digest.update(item.read_bytes())
    return digest.hexdigest()


def _need(what: str, ok: bool, *, require: bool) -> None:
    if ok:
        return
    if require:
        pytest.fail(f"{what} is needed and ONOATS_REQUIRE_DARWIN_UPLOAD_TESTS=1")
    pytest.skip(f"{what} is not available here")


def need_darwin(*tools: str) -> None:
    _need("macOS", DARWIN, require=REQUIRE_DARWIN)
    for tool in tools:
        _need(tool, Path(tool).exists(), require=REQUIRE_DARWIN)


# --- Static checks ---------------------------------------------------------


def _code_lines(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]


BASH4 = [
    (r"declare\s+-A", "declare -A"),
    (r"\bmapfile\b", "mapfile"),
    (r"\breadarray\b", "readarray"),
    (r"\$\{[A-Za-z_][A-Za-z_0-9]*,,", "${var,,}"),
    (r"\$\{[A-Za-z_][A-Za-z_0-9]*\^\^", "${var^^}"),
    (r"\|&", "|&"),
    (r"&>>", "&>>"),
]


def bash4_constructs(text: str) -> list[str]:
    code = "\n".join(_code_lines(text))
    return [label for pattern, label in BASH4 if re.search(pattern, code)]


def test_the_bash4_check_catches_each_forbidden_construct():
    sample = (
        "declare -A m\nmapfile -t a < f\nreadarray b\n"
        'x="${v,,}"\ny="${v^^}"\ncmd |& tee\ncmd &>> log\n'
    )
    assert len(bash4_constructs(sample)) == len(BASH4)
    assert bash4_constructs("# declare -A in a comment\necho ok\n") == []


def test_the_script_is_bash_3_2_compatible_and_parses():
    assert bash4_constructs(SCRIPT.read_text()) == []
    res = subprocess.run(
        ["/bin/bash", "-n", str(SCRIPT)], capture_output=True, text=True
    )
    assert res.returncode == 0, res.stderr


def test_the_script_follows_the_release_install_conventions():
    text = SCRIPT.read_text()
    assert text.startswith("#!/bin/bash\n")
    assert re.search(r"^set -euo pipefail$", text, re.MULTILINE)
    assert "release_upload:" in text
    assert os.access(SCRIPT, os.X_OK)
    for sig, rc in (("INT", 130), ("TERM", 143), ("HUP", 143)):
        assert sig in text and str(rc) in text


BARE = [
    "git",
    "gh",
    "codesign",
    "ditto",
    "shasum",
    "zipinfo",
    "mktemp",
    "readlink",
    "rm",
    "jq",
    "grep",
    "sed",
    "awk",
    "cat",
    "dirname",
    "basename",
    "cp",
    "mv",
    "mkdir",
    "sleep",
    "tr",
    "cut",
    "sort",
    "head",
    "tail",
    "wc",
    "date",
    "env",
    "find",
    "xargs",
    "python3",
    "uname",
    "which",
    "realpath",
    "touch",
    "chmod",
    "sync",
]


def _strip_literals(line: str) -> str:
    line = re.sub(r"'[^']*'", "''", line)

    def dq(m: re.Match[str]) -> str:
        body = m.group(0)
        return body if ("$(" in body or "`" in body) else '""'

    return re.sub(r'"(?:[^"\\]|\\.)*"', dq, line)


def bare_commands(text: str) -> list[str]:
    hits = []
    pattern = re.compile(
        r"(?:^|[;&|(]|\$\(|`|\bthen\b|\bdo\b|\belse\b|\bif\b|\bwhile\b|\buntil\b|!)\s*(?:"
        + "|".join(BARE)
        + r")(?=\s|$|\))"
    )
    for ln in _code_lines(text):
        stripped = _strip_literals(ln).strip()
        if pattern.search(stripped):
            hits.append(ln.strip())
    return hits


def test_the_bare_command_check_catches_a_bare_call():
    assert bare_commands('x=$(git -C "$r" status)\n')
    assert bare_commands("if rm -rf x; then\n")
    assert bare_commands('x=$("$git" -C "$r" status)\n') == []
    assert bare_commands('echo "git is not here" >&2\n') == []
    assert bare_commands("/bin/rm -rf x\n") == []


def test_the_script_calls_no_external_command_by_bare_name():
    text = SCRIPT.read_text()
    assert bare_commands(text) == []
    assert "command -v" not in text
    assert not re.search(r"(?m)^[^#\n]*\bwhich\b", text)
    for literal in (
        "/usr/bin/codesign",
        "/usr/bin/ditto",
        "/usr/bin/shasum",
        "/usr/bin/git",
        "/usr/bin/zipinfo",
        "/usr/libexec/PlistBuddy",
        "/usr/bin/mktemp",
        "/bin/rm",
        "/opt/homebrew/bin/gh",
        "/usr/local/bin/gh",
    ):
        assert literal in text, literal
    assert re.search(r"PATH=[\"']?/usr/bin:/bin[\"']?", text)


def test_every_override_variable_sits_after_the_selftest_branch():
    lines = _code_lines(SCRIPT.read_text())
    first_selftest = next(i for i, ln in enumerate(lines) if "--selftest" in ln)
    for i, ln in enumerate(lines):
        if "ONOATS_UPLOAD_" in ln:
            assert i > first_selftest, ln
            assert ln[:1] in (" ", "\t"), f"top-level override use: {ln}"


def test_the_requirement_file_is_one_designated_line():
    data = REQUIREMENT.read_bytes()
    assert data.endswith(b"\n")
    assert data.count(b"\n") == 1
    assert b"\r" not in data
    assert data.startswith(b"designated => ")


# --- README pin -------------------------------------------------------------


def _readme_section() -> str:
    text = README.read_text()
    m = re.search(r"^(#+) Publishing the signed build\s*$", text, re.MULTILINE)
    assert m, "native/README.md needs a 'Publishing the signed build' section"
    level = len(m.group(1))
    rest = text[m.end() :]
    end = re.search(rf"^#{{1,{level}}} ", rest, re.MULTILINE)
    return rest[: end.start()] if end else rest


def _fenced_commands(section: str) -> list[str]:
    commands: list[str] = []
    for block in re.findall(r"```[a-z]*\n(.*?)```", section, re.DOTALL):
        block = re.sub(r"\\\n\s*", " ", block)
        commands.extend(ln.strip() for ln in block.splitlines() if ln.strip())
    return commands


def test_readme_fallback_commands_match_the_script():
    section = _readme_section()
    commands = _fenced_commands(section)
    gh = [c for c in commands if c.startswith("gh release")]
    assert len(gh) >= 2
    for c in gh:
        assert f"--repo {SLUG}" in c, c
        assert "--clobber" not in c, c
    assert any(c.startswith("gh release upload") for c in gh)
    upload_at = next(
        i for i, c in enumerate(commands) if c.startswith("gh release upload")
    )
    before = commands[:upload_at]
    assert any(c.startswith("ditto -x -k") for c in before)
    assert any("codesign --verify --deep --strict" in c for c in before)
    assert sum(c.startswith("gh release view") for c in before) >= 2
    assert any(c.startswith("gh release view") for c in gh)
    ditto = [c for c in commands if "ditto -c" in c]
    assert ditto
    for c in ditto:
        assert " ".join(["ditto", *DITTO_C_FLAGS]) in c, c
    assert any("shasum -a 256" in c for c in commands)
    assert gate7_filter() in section
    assert "release-requirement.txt" in section


# --- Gate 7 filter against real jq -----------------------------------------

_ASSET = {
    "apiUrl": "https://api.github.com/repos/o/r/releases/assets/1",
    "contentType": "application/zip",
    "createdAt": "2026-12-20T10:00:00Z",
    "digest": None,
    "downloadCount": 0,
    "id": "RA_kwDO",
    "label": "",
    "size": 1234,
    "state": "uploaded",
    "updatedAt": "2026-12-20T10:00:00Z",
    "url": "https://github.com/o/r/releases/download/v1/x.zip",
}


def _assets(*names):
    return [{**_ASSET, "name": n} for n in names]


def _jq(doc: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [JQ, "-r", gate7_filter()], input=doc, capture_output=True, text=True
    )


@pytest.fixture
def need_jq():
    _need("jq", JQ is not None, require=REQUIRE_DARWIN)


def _doc(**kw) -> str:
    import json

    return json.dumps(kw)


def test_filter_prints_asset_names_of_a_valid_draft(need_jq):
    res = _jq(_doc(isDraft=True, assets=_assets("a.zip", "b.sha256")))
    assert res.returncode == 0, res.stderr
    assert res.stdout.split() == ["a.zip", "b.sha256"]


REAL_RELEASE = (
    ROOT / "tests" / "fixtures" / "release_view" / "public_release_with_assets.json"
)


def test_the_synthetic_asset_has_the_real_asset_shape():
    import json

    real = json.loads(REAL_RELEASE.read_text())
    assert real["isDraft"] is False
    assert real["assets"]
    for asset in real["assets"]:
        assert set(asset) == set(_ASSET) | {"name"}


def test_the_filter_rejects_a_real_published_release(need_jq):
    res = _jq(REAL_RELEASE.read_text())
    assert res.returncode != 0
    assert "expected a draft release with assets metadata" in res.stderr


def test_the_filter_prints_the_names_of_a_real_release_flipped_to_draft(need_jq):
    import json

    real = json.loads(REAL_RELEASE.read_text())
    res = _jq(json.dumps({**real, "isDraft": True}))
    assert res.returncode == 0, res.stderr
    assert res.stdout.split() == [a["name"] for a in real["assets"]]


def test_filter_accepts_a_valid_empty_draft(need_jq):
    res = _jq(_doc(isDraft=True, assets=[]))
    assert res.returncode == 0, res.stderr
    assert res.stdout == ""


@pytest.mark.parametrize(
    "doc",
    [
        _doc(isDraft=False, assets=_assets("a.zip")),
        _doc(assets=_assets("a.zip")),
        _doc(isDraft="true", assets=[]),
        _doc(isDraft=True),
        _doc(isDraft=True, assets=None),
        _doc(isDraft=True, assets={"name": "a.zip"}),
        _doc(isDraft=True, assets="a.zip"),
        _doc(isDraft=True, assets=[{"name": 5}]),
        _doc(isDraft=True, assets=[{"name": None}]),
        _doc(isDraft=True, assets=[{"size": 1}]),
        _doc(isDraft=True, assets=[*_assets("ok.zip"), {"name": 7}]),
    ],
    ids=[
        "published",
        "missing-isDraft",
        "string-isDraft",
        "missing-assets",
        "null-assets",
        "object-assets",
        "string-assets",
        "numeric-name",
        "null-name",
        "missing-name",
        "one-bad-name",
    ],
)
def test_filter_errors_unless_the_release_is_a_draft_with_valid_assets(need_jq, doc):
    res = _jq(doc)
    assert res.returncode != 0
    assert "expected a draft release with assets metadata" in res.stderr


# --- Darwin-require switch --------------------------------------------------


def test_require_switch_turns_a_skip_into_a_failure():
    with pytest.raises(pytest.fail.Exception):
        _need("ditto", False, require=True)
    with pytest.raises(pytest.skip.Exception):
        _need("ditto", False, require=False)
    _need("ditto", True, require=True)


@pytest.mark.skipif(DARWIN, reason="proves the switch on a host without the tools")
@pytest.mark.parametrize("require", [True, False])
def test_require_switch_fails_the_real_darwin_cases_off_darwin(require):
    env = {
        k: v for k, v in os.environ.items() if k != "ONOATS_REQUIRE_DARWIN_UPLOAD_TESTS"
    }
    if require:
        env["ONOATS_REQUIRE_DARWIN_UPLOAD_TESTS"] = "1"
    res = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            f"{__file__}::test_real_ditto_zip_keeps_the_signature_and_drops_appledouble",
            "-q",
            "-p",
            "no:cacheprovider",
        ],
        env=env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        timeout=300,
    )
    if require:
        assert res.returncode == 1, res.stdout
        assert "1 failed" in res.stdout
    else:
        assert res.returncode == 0, res.stdout
        assert "1 skipped" in res.stdout


# --- Arguments and overrides ------------------------------------------------


@pytest.mark.parametrize(
    "tag",
    ["V1.9.0", "1.9.0", "v1.9.0.1", "v1.9.0-rc1", "v1.9", "v1.9.x", "v1.9.0 ", ""],
)
def test_a_malformed_tag_is_refused_before_anything_runs(make, tag):
    h = make()
    res = h.selftest(tag=tag)
    assert_refused(h, res)
    assert_no_early_work(h)
    assert h.calls("codesign") == []
    assert h.calls("git") == []


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--selftest"],
        ["--help"],
        ["--selftest", TAG, "--bogus"],
        ["--selftest", TAG, "--dry-run", "extra"],
        [TAG, "--selftest"],
        ["--dry-run", "--selftest", TAG],
        ["--selftest", "--dry-run", TAG],
        ["--selftest", TAG, TAG],
    ],
)
def test_unknown_arguments_and_wrong_order_never_start_a_run(make, args):
    h = make()
    res = h.run(*args)
    assert_refused(h, res)
    assert re.search(r"argument|usage", res.stderr, re.IGNORECASE), res.stderr
    assert_no_early_work(h)


@pytest.mark.parametrize("variable", REQUIRED_VARS)
def test_each_missing_override_variable_is_refused_before_gate_1(make, variable):
    h = make()
    res = h.selftest(omit=(variable,))
    assert_refused(h, res)
    assert variable in res.stderr
    assert_no_early_work(h)
    assert h.calls("git") == []


def test_a_missing_variable_beats_a_bad_tag(make):
    h = make()
    res = h.selftest(tag="V1.9.0", omit=("ONOATS_UPLOAD_APP",))
    assert_refused(h, res)
    assert "ONOATS_UPLOAD_APP" in res.stderr


def test_a_missing_out_directory_is_refused_before_gate_1(make):
    h = make()
    missing = str(h.t / "no-such-dir")
    res = h.selftest(env={"ONOATS_UPLOAD_OUT": missing})
    assert res.returncode != 0
    assert "ONOATS_UPLOAD_OUT" in res.stderr
    assert_no_early_work(h)
    res = h.selftest(tag="V1.9.0", env={"ONOATS_UPLOAD_OUT": missing})
    assert res.returncode != 0
    assert "ONOATS_UPLOAD_OUT" in res.stderr


def _sentinel(path: Path, marker: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_exec(path, f"#!/bin/bash\ntouch '{marker}'\nexit 0\n")
    return path


@pytest.mark.parametrize("where", ["cellar", "fixture-itself"])
def test_a_supplied_gh_override_is_refused_and_never_runs(make, where):
    h = make()
    marker = h.root / "sentinel.ran"
    if where == "cellar":
        gh = _sentinel(h.root / "opt/homebrew/Cellar/gh/2.0/bin/gh", marker)
    else:
        gh = h.t / "fake-gh"
    res = h.selftest(env={"ONOATS_UPLOAD_GH": str(gh)})
    assert_refused(h, res)
    assert "ONOATS_UPLOAD_GH" in res.stderr
    assert not marker.exists()
    assert h.gh_calls() == []


@pytest.mark.parametrize("kind", ["missing", "not-executable", "symlink-outside"])
def test_an_absent_or_invalid_gh_fixture_is_refused_before_gate_1(make, kind):
    h = make()
    marker = h.root / "sentinel.ran"
    fixture = h.t / "fake-gh"
    fixture.unlink()
    if kind == "not-executable":
        fixture.write_text("#!/bin/bash\nexit 0\n")
        fixture.chmod(0o644)
    elif kind == "symlink-outside":
        outside = _sentinel(h.root / "elsewhere" / "gh", marker)
        fixture.symlink_to(outside)
    res = h.selftest()
    assert_refused(h, res)
    assert "fake-gh" in res.stderr or "gh" in res.stderr
    assert not marker.exists()
    assert_no_early_work(h)
    assert h.calls("git") == []


@pytest.mark.parametrize("variable", TOOL_VARS)
@pytest.mark.parametrize("kind", ["missing", "not-executable"])
def test_a_bad_tool_override_dies_at_gate_2(make, variable, kind):
    h = make()
    bad = h.root / "bad-tool"
    if kind == "not-executable":
        bad.write_text("#!/bin/bash\nexit 0\n")
        bad.chmod(0o644)
    res = h.selftest(env={variable: str(bad)})
    assert_refused(h, res)
    assert str(bad) in res.stderr
    assert_no_early_work(h)


@pytest.mark.skipif(DARWIN, reason="needs a host without /usr/bin/ditto")
def test_normal_gate_2_dies_when_the_macos_tools_are_absent(make):
    assert not Path("/usr/bin/ditto").exists()
    h = make()
    res = h.run("v0.0.0", "--dry-run")
    assert res.returncode != 0
    assert re.search(
        r"codesign|ditto|PlistBuddy|zipinfo|gh|shasum", res.stderr, re.IGNORECASE
    )
    assert h.gh_calls() == []
    assert h.hostile_ran() == []
    assert h.out_dirs() == []


# --- Gates ------------------------------------------------------------------


def test_the_full_flow_passes_every_gate_on_an_annotated_tag(make):
    h = make()
    res = h.selftest("--dry-run")
    assert res.returncode == 0, blob(res)


def test_a_lightweight_tag_at_head_passes_gate_4(make):
    h = make(annotated=False)
    res = h.selftest("--dry-run")
    assert res.returncode == 0, blob(res)


def test_gate_3_missing_app(make):
    h = make(app_dir=False)
    res = h.selftest()
    assert_refused(h, res)
    assert_no_early_work(h)
    assert h.calls("codesign") == []


def test_gate_3_empty_app_directory(make):
    h = make(app_dir=False)
    h.app.mkdir(parents=True)
    res = h.selftest()
    assert_refused(h, res)
    assert_no_early_work(h)
    assert h.calls("codesign") == []


def test_gate_3_info_plist_without_a_version(make):
    h = make(app_version=None)
    res = h.selftest()
    assert_refused(h, res)
    assert re.search(r"CFBundleShortVersionString|version", res.stderr, re.IGNORECASE)
    assert_no_early_work(h)
    assert h.calls("codesign") == []


def test_gate_3_version_mismatch(make):
    h = make(app_version="1.8.0")
    res = h.selftest()
    assert_refused(h, res)
    assert "1.8.0" in res.stderr
    assert_no_early_work(h)
    assert h.calls("codesign") == []


def test_gate_3_compares_versions_exactly_not_as_numbers(make):
    h = make(tag="v1.9.00", app_version="1.9.0")
    res = h.selftest()
    assert_refused(h, res)
    assert_no_early_work(h)
    assert h.calls("codesign") == []


def test_gate_3_refuses_the_installer_test_build(make):
    h = make()
    binary = h.app / "Contents" / "MacOS" / "Onoats"
    binary.write_bytes(b"\xcf\xfa\x00ONOATS_INSTALL_FIND_LINKS\x00")
    res = h.selftest()
    assert_refused(h, res)
    assert "DEBUG_INSTALLER" in res.stderr
    assert_no_early_work(h)
    assert h.calls("codesign") == []


@pytest.mark.parametrize("change", ["missing", "empty", "directory"])
@pytest.mark.parametrize("part", APP_PARTS)
def test_gate_3_refuses_an_app_without_a_part(make, part, change):
    h = make()
    path = h.app / "Contents" / part
    path.unlink()
    if change == "empty":
        path.touch()
    elif change == "directory":
        path.mkdir()
    res = h.selftest()
    assert_refused(h, res)
    assert "missing or empty" in res.stderr and part in res.stderr
    assert_no_early_work(h)
    assert h.calls("codesign") == []


@pytest.mark.parametrize("part", [p for p in APP_PARTS if p.startswith("Resources/")])
def test_gate_3_refuses_a_package_list_from_before_the_tag(make, part):
    h = make(commit=False)
    (h.native / Path(part).name).write_text("newer\n")
    h.commit()
    res = h.selftest()
    assert_refused(h, res)
    assert "differs from" in res.stderr and part in res.stderr
    assert_no_early_work(h)


@pytest.mark.parametrize(
    "says", ["echo 'uv 0.13.9 (x)'", "echo 'uv 0.14.01'", "echo", "exit 1"]
)
def test_gate_5_refuses_an_app_with_another_uv(make, says):
    h = make()
    _write_exec(h.app / "Contents" / "Helpers" / "uv", f"#!/bin/sh\n{says}\n")
    res = h.selftest()
    assert_refused(h, res)
    assert "gate 5: the app" in res.stderr
    assert_no_early_work(h)


def test_the_app_parts_are_what_the_makefile_puts_in():
    makefile = (ROOT / "native/Makefile").read_text()
    names = set(re.findall(r'"\$\(APP\)/Contents/(Resources/[^"]+\.txt)"', makefile))
    names |= set(re.findall(r"= \$\(APP\)/Contents/((?:MacOS|Helpers)/\S+)", makefile))
    assert names == set(APP_PARTS)


def test_the_installer_test_build_is_known_by_its_environment_name():
    installer = (
        ROOT / "native/onoats-menubar/Sources/RuntimeInstaller.swift"
    ).read_text()
    seam = installer[installer.index("#if DEBUG_INSTALLER") :]
    assert "ONOATS_INSTALL_FIND_LINKS" in seam[: seam.index("#e")]
    script = (ROOT / "native/release_upload.sh").read_text()
    assert "grep -rqF ONOATS_INSTALL_FIND_LINKS" in script


def test_gate_4_head_after_the_tag(make):
    h = make()
    (h.repo / "tracked.txt").write_text("changed\n")
    h.git("commit", "-q", "-am", "after the tag")
    res = h.selftest()
    assert_refused(h, res)
    assert h.calls("codesign") == []
    assert_no_early_work(h)


def test_gate_4_no_tag(make):
    h = make(make_tag=False)
    res = h.selftest()
    assert_refused(h, res)
    assert h.calls("codesign") == []
    assert_no_early_work(h)


def test_gate_4_modified_tracked_file(make):
    h = make()
    (h.repo / "tracked.txt").write_text("dirty\n")
    res = h.selftest()
    assert_refused(h, res)
    assert h.calls("codesign") == []
    assert_no_early_work(h)


def test_gate_4_untracked_file_even_when_git_config_hides_it(make):
    h = make()
    (h.repo / "native" / "stray.txt").write_text("stray\n")
    config = h.root / "gitconfig"
    config.write_text("[status]\n\tshowUntrackedFiles = no\n")
    res = h.selftest(env={"GIT_CONFIG_GLOBAL": str(config)})
    assert_refused(h, res)
    assert h.calls("codesign") == []
    assert_no_early_work(h)


def test_gate_4_asks_git_for_the_dereferenced_tag_and_all_untracked_files(make):
    h = make()
    res = h.selftest("--dry-run")
    assert res.returncode == 0, blob(res)
    flat = [a for c in h.calls("git") for a in c]
    assert f"{TAG}^{{commit}}" in flat
    assert "--untracked-files=all" in flat
    assert all(
        "-C" in c and c[c.index("-C") + 1] == str(h.repo) for c in h.calls("git")
    )


def test_gate_5_codesign_failure(make):
    h = make()
    h.set("fail.verify_src")
    res = h.selftest()
    assert_refused(h, res)
    assert_no_early_work(h)
    assert not any(c[:1] == ["-dr"] for c in h.calls("codesign"))


def test_gate_6_a_matching_requirement_passes(make):
    h = make()
    assert h.selftest("--dry-run").returncode == 0


def test_gate_6_a_differing_requirement_prints_both_values(make):
    h = make()
    other = 'designated => identifier "evil" and certificate leaf = H"ffff"'
    h.set("dr.out", other + "\n")
    res = h.selftest()
    assert_refused(h, res)
    assert REQ_LINE in blob(res)
    assert other in blob(res)
    assert h.gh_calls() == []
    assert h.calls("ditto") == []


@pytest.mark.parametrize(
    "req",
    [
        None,
        b"",
        (REQ_LINE + "\n" + REQ_LINE + "\n").encode(),
        REQ_LINE.encode(),
        (REQ_LINE + "\r\n").encode(),
        (REQ_LINE + "\n\n").encode(),
        (REQ_LINE + " \n").encode(),
        b"\n",
        (REQ_LINE + "\n").encode() + b"\0junk",
    ],
    ids=[
        "missing",
        "empty",
        "two-lines",
        "no-final-newline",
        "crlf",
        "trailing-blank-line",
        "extra-byte",
        "blank-only",
        "nul-then-junk",
    ],
)
def test_gate_6_a_malformed_requirement_file_dies(make, req):
    h = make(req=req)
    res = h.selftest()
    assert_refused(h, res)
    assert re.search(r"requirement|designated", res.stderr, re.IGNORECASE)
    assert h.gh_calls() == []
    assert h.calls("ditto") == []


def test_gate_6_a_missing_requirement_file_prints_the_apps_requirement(make):
    h = make(req=None)
    res = h.selftest()
    assert_refused(h, res)
    assert REQ_LINE in blob(res)


def test_gate_6_a_nul_byte_after_the_requirement_line_is_refused(make):
    h = make(req=(REQ_LINE + "\n").encode() + b"\0")
    res = h.selftest()
    assert_refused(h, res)
    assert "NUL" in res.stderr
    assert REQ_LINE in blob(res)
    assert h.gh_calls() == []


def test_a_cdpath_in_the_environment_never_redirects_the_script_root(make):
    h = make()
    decoy = h.root / "decoy"
    (decoy / "repo" / "native").mkdir(parents=True)
    res = h.selftest(
        "--dry-run",
        env={"CDPATH": str(decoy)},
        script="repo/native/release_upload.sh",
    )
    assert res.returncode == 0, blob(res)


def test_gate_6_no_designated_line_in_the_codesign_output(make):
    h = make()
    h.set("dr.out", "something else entirely\n")
    res = h.selftest()
    assert_refused(h, res)
    assert re.search(r"requirement|designated", res.stderr, re.IGNORECASE)
    assert h.gh_calls() == []


def test_gate_6_two_designated_lines_in_the_codesign_output(make):
    h = make()
    h.set("dr.out", REQ_LINE + "\n" + REQ_LINE + "\n")
    res = h.selftest()
    assert_refused(h, res)
    assert REQ_LINE in blob(res)
    assert h.gh_calls() == []


def test_gate_7_auth_failure(make):
    h = make()
    h.set("auth.fail")
    res = h.selftest()
    assert_refused(h, res)
    assert h.release_calls("view") == []
    assert h.calls("ditto") == []


def test_gate_7_auth_failure_also_stops_a_dry_run(make):
    h = make()
    h.set("auth.fail")
    res = h.selftest("--dry-run")
    assert_refused(h, res)
    assert h.calls("ditto") == []


def test_gate_7_a_view_failure_names_the_first_stderr_line(make):
    h = make()
    h.set("view.rc", "1")
    h.set("view.err", "HTTP 404: Not Found\nsecond line of detail\n")
    res = h.selftest()
    assert_refused(h, res)
    assert "could not verify the draft release" in res.stderr
    assert "HTTP 404: Not Found" in res.stderr
    assert "second line of detail" not in res.stderr
    assert h.calls("ditto") == []


def test_gate_7_a_published_release_fails_closed(make):
    h = make()
    h.set("view.rc", "1")
    h.set("view.err", "expected a draft release with assets metadata\n")
    res = h.selftest("--dry-run")
    assert_refused(h, res)
    assert h.calls("ditto") == []


@pytest.mark.parametrize(
    "names",
    [[ZIP], [SUM], [ZIP, SUM], [SUM, "other.txt", ZIP]],
    ids=["zip-only", "sha256-only", "both", "among-others"],
)
@pytest.mark.parametrize("dry", [[], ["--dry-run"]])
def test_gate_7_a_target_asset_already_present_is_refused(make, names, dry):
    h = make()
    h.set("view.out", "\n".join(names) + "\n")
    res = h.selftest(*dry)
    assert_refused(h, res)
    assert h.calls("ditto") == []


@pytest.mark.parametrize(
    "names",
    [["Onoats-1.9.00.zip"], ["prefix-" + ZIP], [ZIP + ".bak"], ["README.txt"]],
)
def test_gate_7_a_name_that_is_not_a_whole_line_match_passes(make, names):
    h = make()
    h.set("view.out", "\n".join(names) + "\n")
    res = h.selftest("--dry-run")
    assert res.returncode == 0, blob(res)


# --- Build and verify -------------------------------------------------------


def _refused_after_build(h: Harness, res) -> None:
    assert_refused(h, res)
    assert h.release_calls("upload") == []


@pytest.mark.parametrize(
    "flag", ["fail.ditto_c", "fail.ditto_x", "fail.verify_copy", "fail.shasum_check"]
)
def test_a_build_or_verify_failure_removes_the_output_and_never_uploads(make, flag):
    h = make()
    h.set(flag)
    res = h.selftest()
    _refused_after_build(h, res)


def test_a_round_trip_cdhash_mismatch_is_refused(make):
    h = make()
    h.set("cdhash.copy", OTHER_CDHASH)
    res = h.selftest()
    _refused_after_build(h, res)


@pytest.mark.parametrize("who", ["src", "copy"])
@pytest.mark.parametrize(
    "raw",
    [
        "Executable=x\nIdentifier=y\n",
        "Executable=x\nCDHash=\n",
        "Executable=x\nCDHash=abc123\n",
        "Executable=x\nCDHash=" + "z" * 40 + "\n",
        "Executable=x\nCDHash=" + "a" * 64 + "\n",
    ],
    ids=["no-line", "empty-value", "short", "not-hex", "too-long"],
)
def test_a_bad_cdhash_line_dies_instead_of_comparing_two_empties(make, who, raw):
    h = make()
    h.set(f"dvvv.{who}.raw", raw)
    if who == "src":
        h.set("dvvv.copy.raw", raw)
    res = h.selftest()
    _refused_after_build(h, res)
    assert re.search(r"cdhash", res.stderr, re.IGNORECASE)


@pytest.mark.parametrize(
    "listing",
    [
        "Onoats.app/\nOnoats.app/Contents/._Info.plist\n",
        "._Onoats.app\nOnoats.app/\n",
        "__MACOSX/\nOnoats.app/\n",
        "Onoats.app/\n__MACOSX/Onoats.app/x\n",
    ],
    ids=["appledouble-nested", "appledouble-top", "macosx-dir", "macosx-entry"],
)
def test_a_zip_with_appledouble_or_macosx_entries_is_refused(make, listing):
    h = make()
    h.set("zip.listing", listing)
    res = h.selftest()
    _refused_after_build(h, res)
    assert re.search(r"\._|__MACOSX|AppleDouble", res.stderr)


@pytest.mark.parametrize(
    "listing",
    [
        "Onoats.app/\nextra.txt\n",
        "Onoats.app/\nOther.app/Contents/Info.plist\n",
        "Onoats.app.bak/x\nOnoats.app/\n",
    ],
    ids=["top-level-file", "second-bundle", "prefix-lookalike"],
)
def test_a_zip_with_entries_outside_the_bundle_is_refused(make, listing):
    h = make()
    h.set("zip.listing", listing)
    res = h.selftest()
    _refused_after_build(h, res)
    assert "outside Onoats.app" in res.stderr


# --- Full run ---------------------------------------------------------------


def _full(h: Harness, *extra: str):
    before = tree_digest(h.app)
    res = h.selftest(*extra)
    assert res.returncode == 0, blob(res)
    assert tree_digest(h.app) == before
    return res


def test_a_full_run_uploads_once_with_exact_argv(make):
    h = make()
    res = _full(h)
    [out_dir] = h.out_dirs()
    zip_path, sum_path = out_dir / ZIP, out_dir / SUM
    assert sorted(p.name for p in out_dir.iterdir()) == sorted([ZIP, SUM])

    uploads = h.release_calls("upload")
    assert len(uploads) == 1
    up = uploads[0]
    assert sorted(up) == sorted(
        ["release", "upload", TAG, str(zip_path), str(sum_path), "--repo", SLUG]
    )
    assert flag_value(up, "--repo") == SLUG

    assert h.gh_calls()[0] == ["auth", "status", "--hostname", "github.com"]
    views = h.release_calls("view")
    assert len(views) == 2
    for v in views:
        assert v[:3] == ["release", "view", TAG]
        assert flag_value(v, "--repo") == SLUG
        assert flag_value(v, "--json") == "isDraft,assets"
        assert flag_value(v, "--jq") == gate7_filter()
    for c in h.gh_calls():
        if c[0] == "release":
            assert flag_value(c, "--repo") == SLUG
            assert c[1] in ("view", "upload")
        assert "--clobber" not in c

    text = blob(res)
    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    assert str(zip_path) in text
    assert digest in text
    assert CDHASH in text
    assert REQ_LINE in text


def test_the_tools_are_called_with_the_pinned_arguments(make):
    h = make()
    _full(h)
    [out_dir] = h.out_dirs()

    verifies = [c for c in h.calls("codesign") if c[:1] == ["--verify"]]
    assert len(verifies) == 2
    for c in verifies:
        assert {"--deep", "--strict"} <= set(c)
    assert verifies[0][-1] == str(h.app)
    assert verifies[1][-1] != str(h.app)
    assert any(
        c[:2] == ["-dr", "-"] and c[-1] == str(h.app) for c in h.calls("codesign")
    )
    assert any(c[:1] == ["-dvvv"] and c[-1] == str(h.app) for c in h.calls("codesign"))

    ditto_c = [c for c in h.calls("ditto") if c[:1] == ["-c"]]
    assert len(ditto_c) == 1
    assert ditto_c[0][:6] == DITTO_C_FLAGS
    assert ditto_c[0][6] == str(h.app)
    assert ditto_c[0][7] == str(out_dir / ZIP)
    ditto_x = [c for c in h.calls("ditto") if c[:1] == ["-x"]]
    assert len(ditto_x) == 1
    assert ditto_x[0][:2] == ["-x", "-k"]
    assert ditto_x[0][2] == str(out_dir / ZIP)

    assert [c[:1] for c in h.calls("zipinfo")] == [["-1"]]
    assert h.calls("zipinfo")[0][-1] == str(out_dir / ZIP)
    assert any(c[:2] == ["-a", "256"] for c in h.calls("shasum"))
    assert any("-c" in c for c in h.calls("shasum"))


def test_the_sha256_file_is_exact_and_verifies_after_being_moved(make, short_tmp):
    h = make()
    _full(h)
    [out_dir] = h.out_dirs()
    digest = hashlib.sha256((out_dir / ZIP).read_bytes()).hexdigest()
    assert (out_dir / SUM).read_text() == f"{digest}  {ZIP}\n"
    elsewhere = short_tmp / "elsewhere"
    elsewhere.mkdir()
    shutil.copy(out_dir / ZIP, elsewhere)
    shutil.copy(out_dir / SUM, elsewhere)
    shutil.rmtree(out_dir)
    check = subprocess.run(
        ["shasum", "-a", "256", "-c", SUM]
        if shutil.which("shasum")
        else ["sha256sum", "-c", SUM],
        cwd=elsewhere,
        capture_output=True,
        text=True,
    )
    assert check.returncode == 0, check.stderr


def test_a_full_run_keeps_only_the_output_directory(make):
    h = make()
    res = _full(h)
    [out_dir] = h.out_dirs()
    assert str(out_dir) in blob(res)
    assert list(h.tmp.iterdir()) == []
    assert not (h.log / "release_check.called").exists()
    assert h.hostile_ran() == []


def test_a_dry_run_builds_lists_twice_and_uploads_nothing(make):
    h = make()
    res = _full(h, "--dry-run")
    [out_dir] = h.out_dirs()
    assert h.release_calls("upload") == []
    assert len(h.release_calls("view")) == 2
    assert str(out_dir) in blob(res)
    assert list(h.tmp.iterdir()) == []
    check = subprocess.run(
        [str(h.stubs / "shasum"), "-a", "256", "-c", SUM],
        cwd=out_dir,
        capture_output=True,
        text=True,
    )
    assert check.returncode == 0, check.stderr


def test_every_child_sees_the_script_set_path_and_no_credentials(make):
    h = make()
    _full(h)
    for name in ("codesign", "ditto", "git", "shasum", "zipinfo", "gh"):
        recorded = h.envs(name)
        assert recorded, name
        for env in recorded:
            assert env["PATH"] == "/usr/bin:/bin", (name, env["PATH"])
            assert str(h.hostile) not in env["PATH"]
            assert env["GH_TOKEN"] == "<unset>"
            assert env["GITHUB_TOKEN"] == "<unset>"
            assert env["GH_ENTERPRISE_TOKEN"] == "<unset>"
    assert h.hostile_ran() == []


@pytest.mark.parametrize("variable", SCRUBBED)
def test_planted_git_and_gh_variables_never_reach_a_child(make, variable):
    h = make()
    other = h.root / "other"
    other.mkdir()
    h.git("init", "-q", cwd=other)
    planted = {
        "GIT_DIR": str(other / ".git"),
        "GIT_WORK_TREE": str(other),
        "GIT_COMMON_DIR": str(other / ".git"),
        "GIT_INDEX_FILE": str(h.root / "missing" / "index"),
        "GIT_OBJECT_DIRECTORY": str(h.root / "missing" / "objects"),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(h.root / "missing"),
        "GIT_NAMESPACE": "planted",
        "GH_HOST": "ghe.example.invalid",
        "GH_REPO": "other/repo",
    }[variable]
    res = h.selftest("--dry-run", env={variable: planted})
    assert res.returncode == 0, blob(res)
    for name in ("git", "gh", "codesign", "ditto"):
        for env in h.envs(name):
            assert env[variable] == "<unset>", (name, variable)
    for c in h.release_calls("view"):
        assert flag_value(c, "--repo") == SLUG


# --- Pre-upload recheck and failed uploads ----------------------------------


def test_the_recheck_failing_means_no_upload(make):
    h = make()
    h.set("view.2.rc", "1")
    h.set("view.2.err", "HTTP 500: boom\n")
    res = h.selftest()
    assert res.returncode != 0
    assert h.release_calls("upload") == []
    assert len(h.release_calls("view")) == 2


@pytest.mark.parametrize("name", [ZIP, SUM])
def test_an_asset_appearing_before_upload_means_no_upload(make, name):
    h = make()
    h.set("view.2.out", name + "\n")
    res = h.selftest()
    assert res.returncode != 0
    assert h.release_calls("upload") == []


def test_the_release_going_public_before_upload_means_no_upload(make):
    h = make()
    h.set("view.2.rc", "1")
    h.set("view.2.err", "expected a draft release with assets metadata\n")
    res = h.selftest()
    assert res.returncode != 0
    assert h.release_calls("upload") == []


@pytest.mark.parametrize(
    "observed",
    [[], [ZIP], [SUM], [ZIP, SUM]],
    ids=["neither", "zip-only", "sha256-only", "both"],
)
def test_a_failed_upload_reports_the_draft_and_keeps_the_output(make, observed):
    h = make()
    h.set("upload.rc", "1")
    h.set("view.3.out", "".join(n + "\n" for n in observed))
    res = h.selftest()
    assert res.returncode == 1, blob(res)
    assert "success" not in blob(res).lower()
    assert len(h.release_calls("view")) == 3
    assert h.release_calls("upload") != []
    [out_dir] = h.out_dirs()
    assert sorted(p.name for p in out_dir.iterdir()) == sorted([ZIP, SUM])
    assert str(out_dir) in blob(res)
    for name in observed:
        assert name in blob(res)
    assert {c[1] for c in h.gh_calls() if c[0] == "release"} <= {"view", "upload"}
    assert not any("--clobber" in c for c in h.gh_calls())
    assert list(h.tmp.iterdir()) == []


def test_a_failed_upload_with_a_failed_listing_asks_to_inspect_the_draft(make):
    h = make()
    h.set("upload.rc", "1")
    h.set("view.3.rc", "1")
    h.set("view.3.err", "HTTP 502\n")
    res = h.selftest()
    assert res.returncode == 1, blob(res)
    assert "inspect" in blob(res).lower()
    assert "success" not in blob(res).lower()
    [out_dir] = h.out_dirs()
    assert str(out_dir) in blob(res)


# --- Signals ----------------------------------------------------------------

SIGNALS = [(signal.SIGINT, 130), (signal.SIGTERM, 143), (signal.SIGHUP, 143)]


def _signal_at(h: Harness, hold: str, sig: signal.Signals) -> tuple[int, str, str]:
    h.set(f"hold.{hold}")
    proc = h.popen()
    ready = h.ctl / f"ready.{hold}"
    try:
        deadline = time.time() + 30
        while not ready.exists():
            if proc.poll() is not None or time.time() > deadline:
                break
            time.sleep(0.02)
        assert ready.exists(), f"{hold} never reached; stderr: " + (
            proc.stderr.read() if proc.poll() is not None and proc.stderr else ""
        )
        proc.send_signal(sig)
        time.sleep(0.1)
        h.set(f"release.{hold}")
        out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    return proc.returncode, out, err


@pytest.mark.parametrize("sig,rc", SIGNALS)
@pytest.mark.parametrize("hold", ["ditto-c", "ditto-x", "codesign-copy", "gh-view"])
def test_a_signal_before_upload_exits_and_removes_everything(make, hold, sig, rc):
    h = make()
    got, out, err = _signal_at(h, hold, sig)
    assert got == rc, err
    assert h.out_dirs() == []
    assert list(h.tmp.iterdir()) == []
    assert h.release_calls("upload") == []
    assert h.hostile_ran() == []


@pytest.mark.parametrize("sig,rc", SIGNALS)
def test_a_signal_during_upload_keeps_the_output_and_asks_to_inspect(make, sig, rc):
    h = make()
    got, out, err = _signal_at(h, "gh-upload", sig)
    assert got == rc, err
    [out_dir] = h.out_dirs()
    assert sorted(p.name for p in out_dir.iterdir()) == sorted([ZIP, SUM])
    assert str(out_dir) in out + err
    assert "inspect" in (out + err).lower()
    assert len(h.release_calls("view")) == 2
    assert list(h.tmp.iterdir()) == []


# --- Gate order -------------------------------------------------------------


def test_order_override_check_before_gate_1(make):
    h = make()
    res = h.selftest(tag="V1.9.0", omit=("ONOATS_UPLOAD_ZIPINFO",))
    assert_refused(h, res)
    assert "ONOATS_UPLOAD_ZIPINFO" in res.stderr


def test_order_gate_1_before_gate_2(make):
    h = make()
    res = h.selftest(tag="V1.9.0", env={"ONOATS_UPLOAD_CODESIGN": str(h.root / "nope")})
    assert_refused(h, res)
    assert "ONOATS_UPLOAD_CODESIGN" not in res.stderr
    assert "tag" in res.stderr.lower()


def test_order_gate_2_before_gate_3(make):
    h = make(app_dir=False)
    res = h.selftest(env={"ONOATS_UPLOAD_CODESIGN": str(h.root / "nope")})
    assert_refused(h, res)
    assert str(h.root / "nope") in res.stderr
    assert h.calls("plistbuddy") == []


def test_order_gate_3_before_gate_4(make):
    h = make(app_version="1.8.0", make_tag=False)
    res = h.selftest()
    assert_refused(h, res)
    assert "1.8.0" in res.stderr
    assert h.calls("git") == []


def test_order_gate_4_before_gate_5(make):
    h = make(make_tag=False)
    h.set("fail.verify_src")
    res = h.selftest()
    assert_refused(h, res)
    assert h.calls("codesign") == []


def test_order_gate_5_before_gate_6(make):
    h = make()
    h.set("fail.verify_src")
    h.set("dr.out", "different\n")
    res = h.selftest()
    assert_refused(h, res)
    assert not any(c[:1] == ["-dr"] for c in h.calls("codesign"))


def test_order_gate_6_before_gate_7(make):
    h = make()
    h.set("dr.out", "different\n")
    h.set("auth.fail")
    res = h.selftest()
    assert_refused(h, res)
    assert h.gh_calls() == []


def test_order_gate_7_before_the_build(make):
    h = make()
    h.set("auth.fail")
    h.set("fail.ditto_c")
    res = h.selftest()
    assert_refused(h, res)
    assert h.calls("ditto") == []


# --- Darwin-only cases with the real tools ----------------------------------

CODESIGN = "/usr/bin/codesign"
DITTO = "/usr/bin/ditto"
ZIPINFO = "/usr/bin/zipinfo"
PLISTBUDDY = "/usr/libexec/PlistBuddy"
XATTR = "/usr/bin/xattr"
HDIUTIL = "/usr/bin/hdiutil"
GH_PATHS = ["/opt/homebrew/bin/gh", "/usr/local/bin/gh"]


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120, **kw)


def _cdhash(app: Path) -> str:
    res = _run([CODESIGN, "-dvvv", str(app)])
    m = re.search(r"^CDHash=([0-9a-f]{40})$", res.stderr, re.MULTILINE)
    assert m, res.stderr
    return m.group(1)


def build_signed_app(app: Path, version: str) -> None:
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Resources").mkdir()
    with open(app / "Contents" / "Info.plist", "wb") as fh:
        plistlib.dump(
            {
                "CFBundleExecutable": "Onoats",
                "CFBundleIdentifier": "net.varunsingh.onoats.fixture",
                "CFBundleName": "Onoats",
                "CFBundlePackageType": "APPL",
                "CFBundleShortVersionString": version,
                "CFBundleVersion": "1",
            },
            fh,
        )
    for part in APP_PARTS:
        path = app / "Contents" / part
        path.parent.mkdir(exist_ok=True)
        if path.suffix:
            path.write_text("binary\n")
        elif path.name == "uv":
            # A program, because a script's signature is in attributes that the zip drops.
            source = 'int puts(const char *); int main(void) { puts("uv 0.14.0"); }'
            built = subprocess.run(
                ["/usr/bin/cc", "-x", "c", "-", "-o", str(path)],
                input=source,
                capture_output=True,
                text=True,
            )
            assert built.returncode == 0, built.stderr
        else:
            shutil.copy("/usr/bin/true", path)
    data = app / "Contents" / "Resources" / "data.txt"
    data.write_text("resource\n")
    assert (
        _run([XATTR, "-w", "com.example.fixture", "value", str(data)]).returncode == 0
    )
    signed = _run([CODESIGN, "--force", "-s", "-", str(app)])
    assert signed.returncode == 0, signed.stderr


def test_real_dmg_preserves_finder_layout_and_signed_app(short_tmp):
    need_darwin(DITTO, CODESIGN, HDIUTIL, XATTR)
    app = short_tmp / "Source App.app"
    build_signed_app(app, TAG.removeprefix("v"))
    output = short_tmp / "Onoats fixture.dmg"
    built = _run([str(DMG_BUILDER), str(app), str(output)])
    assert built.returncode == 0, blob(built)
    assert built.stdout.strip() == str(output.resolve())

    mount = short_tmp / "verify"
    mount.mkdir()
    attached = _run(
        [
            HDIUTIL,
            "attach",
            "-readonly",
            "-nobrowse",
            "-noautoopen",
            "-mountpoint",
            str(mount),
            str(output),
        ]
    )
    assert attached.returncode == 0, blob(attached)
    try:
        assert os.statvfs(mount).f_flag & os.ST_RDONLY
        assert {entry.name for entry in mount.iterdir()} == {
            "Onoats.app",
            "Applications",
            ".DS_Store",
        }
        assert (mount / "Applications").readlink() == Path("/Applications")
        assert (mount / ".DS_Store").read_bytes() == DMG_LAYOUT.read_bytes()
        copy = mount / "Onoats.app"
        verify = _run([CODESIGN, "--verify", "--deep", "--strict", str(copy)])
        assert verify.returncode == 0, blob(verify)
        assert _cdhash(copy) == _cdhash(app)
        source_resource = app / "Contents/Resources/data.txt"
        assert (
            _run([XATTR, "-p", "com.example.fixture", str(source_resource)]).stdout
            == "value\n"
        )
        assert (
            _run(
                [
                    XATTR,
                    "-p",
                    "com.example.fixture",
                    str(copy / "Contents/Resources/data.txt"),
                ]
            ).returncode
            != 0
        )
    finally:
        detached = _run([HDIUTIL, "detach", str(mount)])
        assert detached.returncode == 0, blob(detached)


_DMG_TEST_HDIUTIL = r"""#!/bin/bash
set -eu
verb=$1; shift
echo "$verb" >> "$DMG_TEST_TRACE"
case "$verb" in
  create)
    while [ "$#" -gt 1 ]; do
      if [ "$1" = "-srcfolder" ]; then shift; stage=$1; fi
      shift
    done
    /bin/cp -RP "$stage" "$1.contents"
    echo "fixture image" > "$1"
    ;;
  attach)
    [ "$DMG_TEST_CASE" != "attach-before-mount" ] || exit 1
    while [ "$#" -gt 1 ]; do
      if [ "$1" = "-mountpoint" ]; then shift; mount=$1; fi
      shift
    done
    /bin/cp -RP "$1.contents/." "$mount"
    /usr/bin/touch "$mount.mounted"
    case "$DMG_TEST_CASE" in
      extra) /usr/bin/touch "$mount/.unexpected" ;;
      link) /bin/rm "$mount/Applications"; /bin/ln -s /tmp "$mount/Applications" ;;
      layout) echo "changed" >> "$mount/.DS_Store" ;;
      appledouble) /usr/bin/touch "$mount/Onoats.app/._unexpected" ;;
      attach-after-mount) exit 1 ;;
      signal) kill -TERM "$PPID" ;;
      output-race) /bin/mkdir "$DMG_TEST_OUTPUT" ;;
    esac
    ;;
  detach)
    [ "$DMG_TEST_CASE" != "detach" ] || exit 1
    /bin/rm -- "$1.mounted"
    ;;
  *) exit 2 ;;
esac
"""

_DMG_TEST_CODESIGN = r"""#!/bin/bash
set -eu
case "$1:${!#}" in
  -dvvv:*/mount/*)
    if [ "$DMG_TEST_CASE" = "cdhash" ]; then
      echo "CDHash=abcdef0123456789abcdef0123456789abcdef01" >&2
      exit 0
    fi
    ;;
  --verify:*/mount/*) [ "$DMG_TEST_CASE" != "signature" ] || exit 1 ;;
esac
if [ "$1" = "-dvvv" ]; then
  echo "CDHash=0123456789abcdef0123456789abcdef01234567" >&2
fi
"""


@pytest.mark.parametrize(
    ("case", "message", "detach_count"),
    [
        ("extra", "unexpected image entry: .unexpected", 1),
        ("link", "Applications link must point to /Applications", 1),
        ("layout", "image Finder layout differs", 1),
        ("appledouble", "image contains an AppleDouble entry", 1),
        ("signature", "mounted app signature verification failed", 1),
        ("cdhash", "mounted app CDHash differs from source app", 1),
        ("attach-before-mount", "image attach failed", 0),
        ("attach-after-mount", "image attach failed", 1),
        ("signal", "", 1),
        ("detach", "cannot confirm detach; kept workspace", 2),
        ("output-race", "cannot publish output", 1),
    ],
)
def test_dmg_refusal_safely_retires_mount(short_tmp, case, message, detach_count):
    app = short_tmp / "Fixture.app"
    app.mkdir()
    output = short_tmp / "Onoats.dmg"
    trace = short_tmp / "hdiutil.calls"
    env = {
        "PATH": "/usr/bin:/bin",
        "DMG_TEST_CASE": case,
        "DMG_TEST_TRACE": str(trace),
        "DMG_TEST_OUTPUT": str(output),
    }
    stubs = {
        "HDIUTIL": _DMG_TEST_HDIUTIL,
        "CODESIGN": _DMG_TEST_CODESIGN,
        "DITTO": '#!/bin/bash\nexec /bin/cp -RP "$4" "$5"\n',
        "STAT": '#!/bin/bash\nif [ -e "$3.mounted" ]; then echo 2; else echo 1; fi\n',
        "XATTR": "#!/bin/bash\nexit 0\n",
    }
    for name, script in stubs.items():
        path = short_tmp / name.lower()
        _write_exec(path, script)
        env[f"ONOATS_DMG_{name}"] = str(path)

    built = _run([str(DMG_BUILDER), "--selftest", str(app), str(output)], env=env)
    assert built.returncode == (143 if case == "signal" else 1), blob(built)
    assert message in built.stderr
    assert trace.read_text().splitlines() == [
        "create",
        "attach",
        *(["detach"] * detach_count),
    ]
    if case == "output-race":
        assert output.is_dir()
        assert list(output.iterdir()) == []
    else:
        assert not output.exists()
    workspaces = list(short_tmp.glob(".onoats-dmg.*"))
    if case == "detach":
        [workspace] = workspaces
        assert (workspace / "mount/Onoats.app").is_dir()
        assert str(workspace.resolve()) in built.stderr
    else:
        assert not workspaces


def _listing(zip_path: Path) -> list[str]:
    return _run([ZIPINFO, "-1", str(zip_path)]).stdout.splitlines()


def test_real_ditto_zip_keeps_the_signature_and_drops_appledouble(short_tmp):
    need_darwin(DITTO, CODESIGN, ZIPINFO, XATTR)
    app = short_tmp / "Onoats.app"
    build_signed_app(app, "1.9.0")
    assert _run([CODESIGN, "--verify", "--deep", "--strict", str(app)]).returncode == 0

    good = short_tmp / "good.zip"
    assert _run([DITTO, *DITTO_C_FLAGS, str(app), str(good)]).returncode == 0
    names = _listing(good)
    assert not any(n.startswith("._") or "/._" in n or "__MACOSX" in n for n in names)
    assert {n.split("/")[0] for n in names} == {"Onoats.app"}

    unpacked = short_tmp / "unpacked"
    unpacked.mkdir()
    assert _run([DITTO, "-x", "-k", str(good), str(unpacked)]).returncode == 0
    copy = unpacked / "Onoats.app"
    verify = _run([CODESIGN, "--verify", "--deep", "--strict", str(copy)])
    assert verify.returncode == 0, verify.stderr
    assert _cdhash(copy) == _cdhash(app)

    plain = short_tmp / "plain.zip"
    assert (
        _run([DITTO, "-c", "-k", "--keepParent", str(app), str(plain)]).returncode == 0
    )
    assert any("/._" in n or n.startswith("._") for n in _listing(plain))


def _signed_harness(make) -> Harness:
    h = make(commit=False)
    shutil.rmtree(h.app)
    build_signed_app(h.app, "1.9.0")
    return h


def _real_tool_env(h: Harness, codesign: Path | str) -> dict[str, str]:
    return {
        "ONOATS_UPLOAD_CODESIGN": str(codesign),
        "ONOATS_UPLOAD_DITTO": DITTO,
        "ONOATS_UPLOAD_ZIPINFO": ZIPINFO,
        "ONOATS_UPLOAD_PLISTBUDDY": PLISTBUDDY,
        "ONOATS_UPLOAD_SHASUM": "/usr/bin/shasum",
    }


def test_the_script_runs_with_the_real_tools_against_an_adhoc_fixture(make):
    need_darwin(DITTO, CODESIGN, ZIPINFO, PLISTBUDDY, XATTR, "/usr/bin/shasum")
    h = _signed_harness(make)
    wrapper = h.root / "codesign-wrapper"
    _write_exec(
        wrapper,
        "#!/bin/bash\n"
        'if [ "$1" = "-dr" ]; then\n'
        f"  {CODESIGN} \"$@\" | /usr/bin/sed 's/^# //'\n"
        "  exit ${PIPESTATUS[0]}\n"
        "fi\n"
        f'exec {CODESIGN} "$@"\n',
    )
    line = _run([str(wrapper), "-dr", "-", str(h.app)]).stdout
    assert line.startswith("designated => "), line
    assert line.count("\n") == 1
    (h.native / "release-requirement.txt").write_text(line)
    h.commit()
    res = h.selftest("--dry-run", env=_real_tool_env(h, wrapper))
    assert res.returncode == 0, blob(res)
    assert _cdhash(h.app) in blob(res)
    [out_dir] = h.out_dirs()
    names = _listing(out_dir / ZIP)
    assert not any("/._" in n or n.startswith("._") or "__MACOSX" in n for n in names)
    assert h.release_calls("upload") == []


def test_gate_6_refuses_the_unmodified_adhoc_requirement(make):
    need_darwin(DITTO, CODESIGN, ZIPINFO, PLISTBUDDY, XATTR, "/usr/bin/shasum")
    h = _signed_harness(make)
    raw = _run([CODESIGN, "-dr", "-", str(h.app)]).stdout
    assert raw.startswith("# designated => "), raw
    (h.native / "release-requirement.txt").write_text(raw)
    h.commit()
    res = h.selftest("--dry-run", env=_real_tool_env(h, CODESIGN))
    assert_refused(h, res)
    assert re.search(r"requirement|designated", res.stderr, re.IGNORECASE)
    assert h.gh_calls() == []


def test_a_normal_run_ignores_the_overrides_and_a_hostile_path(make):
    need_darwin(DITTO, CODESIGN, ZIPINFO, PLISTBUDDY)
    if not any(Path(p).exists() for p in GH_PATHS):
        _need("a real gh", False, require=REQUIRE_DARWIN)
    h = make(tag="v0.0.0", app_version="0.0.0")
    res = h.run(
        "v0.0.0",
        "--dry-run",
        env={
            "ONOATS_UPLOAD_APP": str(h.app),
            "ONOATS_UPLOAD_GH": str(h.t / "fake-gh"),
        },
    )
    assert res.returncode != 0, blob(res)
    assert re.search(r"codesign|verify|signature|signed", res.stderr, re.IGNORECASE), (
        res.stderr
    )
    assert h.hostile_ran() == []
    assert h.gh_calls() == []
    for name in ("codesign", "ditto", "git", "shasum", "zipinfo", "plistbuddy"):
        assert h.calls(name) == [], name


def test_a_normal_run_with_an_override_app_still_reports_the_missing_app(make):
    need_darwin(DITTO, CODESIGN, ZIPINFO, PLISTBUDDY)
    if not any(Path(p).exists() for p in GH_PATHS):
        _need("a real gh", False, require=REQUIRE_DARWIN)
    h = make(tag="v0.0.0", app_version="0.0.0")
    fixture_app = h.root / "elsewhere" / "Onoats.app"
    shutil.copytree(h.app, fixture_app)
    shutil.rmtree(h.app)
    res = h.run("v0.0.0", "--dry-run", env={"ONOATS_UPLOAD_APP": str(fixture_app)})
    assert res.returncode != 0, blob(res)
    assert "Onoats.app" in res.stderr
    assert h.gh_calls() == []
    assert h.hostile_ran() == []


# --- Docs pins ---------------------------------------------------------------

AGENTS = ROOT / "AGENTS.md"
INSTALL = ROOT / "docs" / "installation.md"
TOP_README = ROOT / "README.md"
ASSET_PATTERN = "Onoats-X.Y.Z.zip"
INSTALL_ANCHOR = "downloaded-app-installs-its-own-recorder"


def _install_section() -> str:
    text = INSTALL.read_text()
    m = re.search(r"^## Downloaded app \(installs its own recorder\)\s*$", text, re.M)
    assert m, "docs/installation.md needs a 'Downloaded app' section"
    rest = text[m.end() :]
    end = re.search(r"^## ", rest, re.M)
    return rest[: end.start()] if end else rest


def test_the_script_builds_the_asset_name_the_docs_use():
    assert 'zip_name="Onoats-$version.zip"' in SCRIPT.read_text()
    assert 'sum_name="$zip_name.sha256"' in SCRIPT.read_text()
    for path in (AGENTS, README, INSTALL):
        text = path.read_text()
        assert ASSET_PATTERN in text, path
        assert f"{ASSET_PATTERN}.sha256" in text, path


def test_agents_names_the_release_sequence_and_its_gates():
    text = AGENTS.read_text()
    assert "native/release_upload.sh" in text
    assert "native/release-requirement.txt" in text
    assert "--dry-run" in text
    assert "--draft" in text
    assert "clean-machine smoke" in text
    assert "never convert a published release back to a" in text
    # the skill's create path publishes at once: the paragraph must say to stop first
    assert "Stop before its create" in text
    assert "so don't hand-type" not in text


def test_native_readme_points_at_the_install_section():
    text = README.read_text()
    assert "release-requirement.txt" in text
    assert "docs/installation.md" in _readme_section()
    assert "--draft=false" in _readme_section()


def test_install_section_names_the_fallback_and_the_app_view_constants():
    from onoats import app_view

    sec = _install_section()
    assert "uv tool install --python 3.12 'onoats[macos]==" in sec
    assert f"defaults write {app_view.APP_BUNDLE_ID} {app_view.CLI_PATH_KEY}" in sec
    assert f"defaults delete {app_view.APP_BUNDLE_ID} {app_view.CLI_PATH_KEY}" in sec
    assert "~/" + app_view.MANAGED_ROOT_RELATIVE in sec
    assert "~/" + app_view.DEFAULT_CLI_RELATIVE in sec


def test_install_section_names_only_extras_that_exist():
    import tomllib

    extras = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"][
        "optional-dependencies"
    ]
    named = set()
    for group in re.findall(r"onoats\[([a-z,]+)\]", _install_section()):
        named.update(group.split(","))
    assert named, "the section names no extra"
    assert named <= set(extras), named - set(extras)


def test_install_section_names_every_host_the_app_contacts():
    sec = _install_section()
    for name in ("runtime-hosts.txt", "model-hosts.txt"):
        hosts = (ROOT / "native" / name).read_text().split()
        assert hosts, name
        for host in hosts:
            assert host in sec, (name, host)
    assert "Whisper" in sec and "speaker labels" in sec


def test_readme_links_to_the_install_row():
    assert INSTALL_ANCHOR in TOP_README.read_text()
    assert f"#{INSTALL_ANCHOR}" in INSTALL.read_text()
