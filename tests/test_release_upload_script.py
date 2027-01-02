"""native/release_upload.sh uploads the signed app to a draft release. Every refusal
must happen before anything is uploaded, and an upload is reachable only when all
gates pass.

Every `gh` call here goes through the recording `fake-gh` fixture in a
credential-free harness; no test contacts GitHub. The other tools are stubbed
through the `--selftest` overrides and each stub records its argv and the
environment values the cases assert.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "native" / "release_upload.sh"
DMG_BUILDER = ROOT / "native" / "build_release_dmg.sh"
APPCAST_SCRIPT = ROOT / "native" / "make_appcast.py"
DMG_LAYOUT = ROOT / "native" / "dmg" / "DS_Store"
README = ROOT / "native" / "README.md"
REQUIREMENT = ROOT / "native" / "release-requirement.txt"
NATIVE_GITIGNORE = ROOT / "native" / ".gitignore"

SLUG = "github.com/vr000m/onoats-bot"
TAG = "v1.9.0"
DMG = "Onoats-1.9.0.dmg"
SUM = f"{DMG}.sha256"
FEED = "appcast.xml"
ASSETS = [DMG, SUM, FEED]
DRAFT_ID = 101
PUBLIC_KEY = base64.b64encode(bytes(range(32))).decode()
SIGNATURE = base64.b64encode(bytes(range(64))).decode()
FEED_URL = "https://onoats.dev/appcast.xml"
SPARKLE_VERSION = "2.11.2"
RELEASE_EVIDENCE = "native/first-dmg-release-merges.txt"
SPARKLE_POLICIES = {
    "SUAllowsAutomaticUpdates": False,
    "SUAllowsPackageUpdates": False,
    "SUShowReleaseNotes": False,
    "SUEnableSystemProfiling": False,
    "SUEnableAutomaticChecks": True,
    "SUScheduledCheckInterval": 86400,
}
REQ_LINE = 'designated => identifier "net.varunsingh.onoats" and certificate leaf = H"0123456789abcdef0123456789abcdef01234567"'
CDHASH = "0123456789abcdef0123456789abcdef01234567"
OTHER_CDHASH = "fedcba9876543210fedcba9876543210fedcba98"

DARWIN = sys.platform == "darwin"
REQUIRE_DARWIN = os.environ.get("ONOATS_REQUIRE_DARWIN_UPLOAD_TESTS") == "1"
GIT = shutil.which("git") or "/usr/bin/git"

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
    "ONOATS_UPLOAD_BUILDER",
    "ONOATS_UPLOAD_HDIUTIL",
    "ONOATS_UPLOAD_STAT",
    "ONOATS_UPLOAD_GENERATE_KEYS",
    "ONOATS_UPLOAD_SIGN_UPDATE",
    "ONOATS_UPLOAD_SHASUM",
    "ONOATS_UPLOAD_GIT",
    "ONOATS_UPLOAD_PLISTBUDDY",
]
REQUIRED_VARS = [*TOOL_VARS, "ONOATS_UPLOAD_APP", "ONOATS_UPLOAD_OUT"]
HOSTILE_NAMES = [
    "codesign",
    "ditto",
    "git",
    "shasum",
    "hdiutil",
    "generate_keys",
    "sign_update",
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
    "Resources/Sparkle-LICENSE.txt",
]
TAGGED_RESOURCES = [
    part
    for part in APP_PARTS
    if part.startswith("Resources/") and "LICENSE" not in part
]
UV_STUB = "#!/bin/sh\necho 'uv 0.14.0 (5fa93ac02 2026-12-17 aarch64-apple-darwin)'\n"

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
  if [ -e "$ctl/dr.$who.out" ]; then cat "$ctl/dr.$who.out"
  elif [ -e "$ctl/dr.out" ]; then cat "$ctl/dr.out"
  else printf '%s\n' '@REQ@'; fi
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

_BUILDER = r"""
hold builder
[ "$#" = 2 ] || exit 8
[ ! -e "$ctl/fail.builder" ] || exit 1
if [ -e "$ctl/builder.detach_failed" ]; then
  /bin/mkdir "${2%/*}/.onoats-dmg.fixture"
  echo "build_release_dmg: cannot confirm detach" >&2
  exit 1
fi
printf 'fixture-dmg-image-bytes' > "$2"
"""

_HDIUTIL = r"""
case "$1" in
  attach)
    hold attach
    [ ! -e "$ctl/fail.attach" ] || exit 1
    shift
    while [ "$#" -gt 1 ]; do
      if [ "$1" = "-mountpoint" ]; then shift; mount=$1; fi
      shift
    done
    [ -s "$1" ] || exit 8
    /bin/cp -RP '@APP@' "$mount/Onoats.app"
    /bin/ln -s /Applications "$mount/Applications"
    /bin/cp '@LAYOUT@' "$mount/.DS_Store"
    : > "$mount.mounted"
    if [ -e "$ctl/mount.extra" ]; then : > "$mount/.unexpected"; fi
    if [ -e "$ctl/mount.appledouble" ]; then
      : > "$mount/Onoats.app/Contents/._Info.plist"
    fi
    if [ -e "$ctl/mount.link" ]; then
      /bin/rm "$mount/Applications"
      /bin/ln -s /tmp "$mount/Applications"
    fi
    if [ -e "$ctl/mount.layout" ]; then echo changed >> "$mount/.DS_Store"; fi
    if [ -e "$ctl/mount.info.plist" ]; then
      /bin/cp "$ctl/mount.info.plist" "$mount/Onoats.app/Contents/Info.plist"
    fi
    if [ -e "$ctl/mount.sparkle.plist" ]; then
      /bin/cp "$ctl/mount.sparkle.plist" "$mount/Onoats.app/Contents/Frameworks/Sparkle.framework/Versions/B/Resources/Info.plist"
    fi
    ;;
  detach)
    if [ -e "$ctl/change_retained_appcast" ]; then
      printf 'changed after verification' > "$(cat "$ctl/change_retained_appcast")"
    fi
    /bin/rm -- "${@: -1}.mounted"
    ;;
  *) exit 9 ;;
esac
"""

_STAT = r"""
if [ -e "${@: -1}.mounted" ]; then echo 2; else echo 1; fi
"""

_GENERATE_KEYS = r"""
[ "$*" = "--account onoats -p" ] || exit 9
[ ! -e "$ctl/fail.generate_keys" ] || exit 1
if [ -e "$ctl/key.out" ]; then cat "$ctl/key.out"; else echo '@PUBLIC_KEY@'; fi
"""

_SIGN_UPDATE = r"""
[ "$1 $2" = "--account onoats" ] || exit 9
shift 2
case "$1" in
  -p)
    hold sign-update
    [ ! -e "$ctl/fail.sign_update" ] || exit 1
    [ "$#" = 2 ] && [ -s "$2" ] || exit 9
    if [ -e "$ctl/sign.out" ]; then cat "$ctl/sign.out"; else echo '@SIGNATURE@'; fi
    ;;
  --verify)
    [ ! -e "$ctl/fail.verify_update" ] || exit 1
    [ "$#" = 3 ] && [ -s "$2" ] && [ "$3" = '@SIGNATURE@' ] || exit 9
    ;;
  *) exit 9 ;;
esac
"""

_SHASUM = r"""
if [ -e "$ctl/bad.checksum" ]; then printf '%064d  %s\n' 0 "${@: -1}"; exit 0; fi
if [ -x /usr/bin/shasum ]; then exec /usr/bin/shasum "$@"; fi
if [ "$1" = "-a" ]; then shift 2; fi
exec sha256sum "$@"
"""

_GIT = r"""
[ "$GIT_NO_REPLACE_OBJECTS" = 1 ] || exit 98
if [ "$3" = ls-remote ]; then
  [ "$PWD" = "$2" ] && [ "$HOME" = "$2" ] && [ "$XDG_CONFIG_HOME" = "$2" ] || exit 98
  [ "$GIT_CEILING_DIRECTORIES" = "${2%/*}" ] && [ "$2" != "@T@/../repo" ] || exit 98
  [ "$GIT_CONFIG_NOSYSTEM" = 1 ] && [ "$GIT_CONFIG_COUNT" = 0 ] || exit 98
  [ "$GIT_CONFIG_GLOBAL" = /dev/null ] && [ "$GIT_CONFIG_SYSTEM" = /dev/null ] || exit 98
  [ -z "${GIT_CONFIG_PARAMETERS+x}" ] && [ -z "${GIT_DIR+x}" ] && [ -z "${GIT_WORK_TREE+x}" ] || exit 98
  [ ! -e "$ctl/remote.rc" ] || exit "$(cat "$ctl/remote.rc")"
  [ -e "$ctl/remote.out" ] && cat "$ctl/remote.out"
  exit 0
fi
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
    if [ -e "$f.out" ]; then cat "$f.out"; else cat "$ctl/view.default"; fi
    [ -e "$f.err" ] && cat "$f.err" >&2
    [ -e "$f.rc" ] && exit "$(cat "$f.rc")"
    exit 0 ;;
esac
if [ "$1" = api ]; then
  case "$2" in https://uploads.github.com/*) hold gh-upload ;; esac
  exec '@PY@' "$t/gh_api.py" "$ctl" "$@"
fi
exit 99
"""

_GH_API = r"""
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ctl = Path(sys.argv[1])
args = sys.argv[2:]
endpoint = args[1]
method = args[args.index("--method") + 1] if "--method" in args else "GET"
release_file = ctl / "view.default"
release = json.loads(release_file.read_text())
draft_id = release["databaseId"]
if method == "GET" and endpoint.startswith("repos/vr000m/onoats-bot/releases/assets/"):
    asset_id = endpoint.rsplit('/', 1)[1]
    asset = ctl / f"remote.asset.{asset_id}"
    if not asset.exists():
        sys.exit(5)
    sys.stdout.buffer.write(asset.read_bytes())
    replace = ctl / "replace_after_first_get"
    if replace.exists():
        replace.unlink()
        for metadata in release["assets"]:
            if metadata["apiUrl"].endswith(f"/{asset_id}"):
                metadata["apiUrl"] = metadata["apiUrl"].removesuffix(asset_id) + "9000"
                metadata["id"] = "RA_9000"
                asset.rename(ctl / "remote.asset.9000")
                release_file.write_text(json.dumps(release))
                break
elif method == "PATCH" and endpoint == f"repos/vr000m/onoats-bot/releases/{draft_id}":
    if (ctl / "publish.rc").exists():
        sys.exit(int((ctl / "publish.rc").read_text()))
    print(json.dumps({"id": draft_id, "tag_name": release["tagName"], "draft": False}))
elif method == "POST" and endpoint.startswith(
    f"https://uploads.github.com/repos/vr000m/onoats-bot/releases/{draft_id}/assets?name="
):
    if (ctl / "upload.rc").exists():
        if (ctl / "upload.report").exists():
            release_file.write_bytes((ctl / "upload.report").read_bytes())
        if (ctl / "upload.view_rc").exists():
            (ctl / "view.rc").write_bytes((ctl / "upload.view_rc").read_bytes())
        sys.exit(int((ctl / "upload.rc").read_text()))
    name = parse_qs(urlsplit(endpoint).query)["name"][0]
    assert not any(asset["name"] == name for asset in release["assets"])
    asset_id = 1000 + len(release["assets"])
    data = Path(args[args.index("--input") + 1]).read_bytes()
    served = ctl / "upload.serve"
    (ctl / f"remote.asset.{asset_id}").write_bytes(served.read_bytes() if served.exists() else data)
    asset = {
        "id": f"RA_{asset_id}",
        "name": name,
        "apiUrl": f"https://api.github.com/repos/vr000m/onoats-bot/releases/assets/{asset_id}",
        "size": len(data),
        "state": "uploaded",
    }
    release["assets"].append(asset)
    release_file.write_text(json.dumps(release))
    print(json.dumps({**asset, "id": asset_id}))
else:
    print(f"unexpected fake gh API call: {args}", file=sys.stderr)
    sys.exit(99)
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
        .replace("@LAYOUT@", str(h.native / "dmg/DS_Store"))
        .replace("@PUBLIC_KEY@", PUBLIC_KEY)
        .replace("@SIGNATURE@", SIGNATURE)
        .replace("@PY@", sys.executable)
        .replace("@GIT@", GIT)
    )
    _write_exec(path, text)
    return path


def seed_release_evidence(git, repo):
    """Model two separately merged PRs in a fixture's Git object graph."""
    base = git("rev-parse", "HEAD")
    previous = base
    merges = []
    anchors = {}
    for label, subjects in (
        ("updater", ("Embed Sparkle",)),
        ("onoats-start", ("Request Start from the CLI", "Serve Start in the app")),
    ):
        side = base
        features = []
        for subject in subjects:
            side = git("commit-tree", "HEAD^{tree}", "-p", side, "-m", subject)
            features.append(side)
        anchors[label] = tuple(features)
        previous = git(
            "commit-tree",
            "HEAD^{tree}",
            "-p",
            previous,
            "-p",
            side,
            "-m",
            f"merge {label}",
        )
        merges.append(previous)
    helper = repo / "native/make_appcast.py"
    text = helper.read_text()
    marker = "RELEASE_MERGE_ANCHORS = "
    start = text.index(marker)
    end = text.index("\n\n", start)
    helper.write_text(text[:start] + f"{marker}{anchors!r}" + text[end:])
    git("update-ref", "HEAD", previous)
    (repo / RELEASE_EVIDENCE).write_text(
        f"updater {merges[0]}\nonoats-start {merges[1]}\n"
    )
    git("add", "--", RELEASE_EVIDENCE, "native/make_appcast.py")
    git("commit", "-qm", "record release evidence")
    return merges


def app_info(version):
    info = {
        "CFBundleIdentifier": "net.varunsingh.onoats",
        "CFBundleVersion": "4",
        "LSMinimumSystemVersion": "14.4",
        "SUFeedURL": FEED_URL,
        "SUPublicEDKey": PUBLIC_KEY,
        **SPARKLE_POLICIES,
    }
    if version is not None:
        info["CFBundleShortVersionString"] = version
    return info


def write_sparkle_fixture(app, *, signed=False):
    framework = app / "Contents/Frameworks/Sparkle.framework"
    current = framework / "Versions/B"
    (current / "Resources").mkdir(parents=True)
    (current / "Resources/Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleShortVersionString": SPARKLE_VERSION,
                "CFBundleIdentifier": "org.sparkle-project.Sparkle.fixture",
                "CFBundleExecutable": "Sparkle",
                "CFBundlePackageType": "FMWK",
            }
        )
    )
    for entry in ("Autoupdate", "Sparkle", "Updater.app"):
        path = current / entry
        if signed:
            if entry == "Updater.app":
                (path / "Contents/MacOS").mkdir(parents=True)
                (path / "Contents/Info.plist").write_bytes(
                    plistlib.dumps(
                        {
                            "CFBundleIdentifier": "org.sparkle-project.Updater.fixture",
                            "CFBundleExecutable": "Updater",
                            "CFBundlePackageType": "APPL",
                        }
                    )
                )
                shutil.copy("/usr/bin/true", path / "Contents/MacOS/Updater")
            else:
                shutil.copy("/usr/bin/true", path)
            signed_child = _run([CODESIGN, "--force", "-s", "-", str(path)])
            assert signed_child.returncode == 0, blob(signed_child)
        else:
            path.write_text("fixture\n")
    if not signed:
        (current / "_CodeSignature").mkdir()
    (framework / "Versions/Current").symlink_to("B")
    for entry in ("Autoupdate", "Resources", "Sparkle", "Updater.app"):
        (framework / entry).symlink_to(f"Versions/Current/{entry}")
    if signed:
        result = _run([CODESIGN, "--force", "-s", "-", str(framework)])
        assert result.returncode == 0, blob(result)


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
        (self.native / "dmg").mkdir()
        shutil.copyfile(DMG_LAYOUT, self.native / "dmg/DS_Store")
        if APPCAST_SCRIPT.is_file():
            shutil.copy(APPCAST_SCRIPT, self.native / APPCAST_SCRIPT.name)
        (self.native / "sparkle-pin.txt").write_text(f"{SPARKLE_VERSION} {'b' * 64}\n")
        self.source_info = self.native / "onoats-menubar/Info.plist"
        self.source_info.parent.mkdir()
        self.source_info.write_bytes(plistlib.dumps(app_info(tag.removeprefix("v"))))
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
        info = app_info(version)
        with open(self.app / "Contents" / "Info.plist", "wb") as fh:
            plistlib.dump(info, fh)
        write_sparkle_fixture(self.app)
        for part in APP_PARTS:
            (self.app / "Contents" / part).parent.mkdir(exist_ok=True)
            (self.app / "Contents" / part).write_text("binary\n")
            if part == "Helpers/uv":
                _write_exec(self.app / "Contents" / part, UV_STUB)
            if part in TAGGED_RESOURCES:
                (self.native / Path(part).name).write_text("binary\n")

    def _write_stubs(self) -> None:
        _stub(self, "codesign", _CODESIGN)
        _stub(self, "build_release_dmg.sh", _BUILDER)
        _stub(self, "hdiutil", _HDIUTIL)
        _stub(self, "stat", _STAT)
        _stub(self, "generate_keys", _GENERATE_KEYS)
        _stub(self, "sign_update", _SIGN_UPDATE)
        (self.t / "gh_api.py").write_text(_GH_API)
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
        self.git("add", "--", "native", "scripts", "tracked.txt")
        self.git("commit", "-q", "-m", "fixture")
        self.merges = seed_release_evidence(self.git, self.repo)
        if self.make_tag:
            if self.annotated:
                self.git("tag", "-a", self.tag, "-m", "fixture")
            else:
                self.git("tag", self.tag)
        target = self.git("rev-parse", "HEAD")
        tag_object = (
            self.git("rev-parse", f"refs/tags/{self.tag}") if self.make_tag else None
        )
        self.remote(target, tag_object=tag_object)
        self.set("view.default", json.dumps(self.draft()))

    def remote(self, main, *, tag_sha=None, tag_object=None):
        target = self.git("rev-parse", "HEAD")
        refs = [f"{main}\trefs/heads/main"]
        if tag_object:
            refs.extend(
                [
                    f"{tag_object}\trefs/tags/{self.tag}",
                    f"{tag_sha or target}\trefs/tags/{self.tag}^{{}}",
                ]
                if self.annotated
                else [f"{tag_sha or target}\trefs/tags/{self.tag}"]
            )
        self.set("remote.out", "\n".join(refs) + "\n")

    def draft(self, *assets, **fields):
        return {
            "databaseId": DRAFT_ID,
            "isDraft": True,
            "isPrerelease": False,
            "tagName": self.tag,
            "targetCommitish": "main",
            "assets": list(assets),
            **fields,
        }

    def view(self, *assets, number=None, **fields):
        name = "view.default" if number is None else f"view.{number}.out"
        self.set(name, json.dumps(self.draft(*assets, **fields)))

    def uploads(self):
        return [
            call for call in self.gh_calls() if call[:1] == ["api"] and "POST" in call
        ]

    def env(self) -> dict[str, str]:
        return {
            "HOME": str(self.home),
            "GH_CONFIG_DIR": str(self.home / "gh-config"),
            "PATH": f"{self.hostile}:/usr/bin:/bin",
            "TMPDIR": str(self.tmp),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "ONOATS_UPLOAD_CODESIGN": str(self.stubs / "codesign"),
            "ONOATS_UPLOAD_BUILDER": str(self.stubs / "build_release_dmg.sh"),
            "ONOATS_UPLOAD_HDIUTIL": str(self.stubs / "hdiutil"),
            "ONOATS_UPLOAD_STAT": str(self.stubs / "stat"),
            "ONOATS_UPLOAD_GENERATE_KEYS": str(self.stubs / "generate_keys"),
            "ONOATS_UPLOAD_SIGN_UPDATE": str(self.stubs / "sign_update"),
            "ONOATS_UPLOAD_SHASUM": str(self.stubs / "shasum"),
            "ONOATS_UPLOAD_GIT": str(self.stubs / "git"),
            "ONOATS_UPLOAD_PLISTBUDDY": str(self.stubs / "plistbuddy"),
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


def assert_refused(h: Harness, res, *, tmp_clean: bool = True) -> None:
    assert res.returncode != 0, blob(res)
    assert "release_upload:" in res.stderr, res.stderr
    assert h.uploads() == []
    assert not any("--clobber" in c for c in h.gh_calls())
    assert h.out_dirs() == []
    if tmp_clean:
        assert list(h.tmp.iterdir()) == []
    assert h.hostile_ran() == []


def assert_no_early_work(h: Harness) -> None:
    assert h.gh_calls() == []
    assert h.calls("build_release_dmg.sh") == []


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
    "hdiutil",
    "generate_keys",
    "sign_update",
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
        "/usr/bin/hdiutil",
        "/usr/bin/shasum",
        "/usr/bin/git",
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


def test_readme_uses_the_verified_resume_and_publication_entries():
    section = _readme_section()
    assert "release_upload.sh" in section
    assert "--resume" in section
    assert "release_publish.sh" in section
    assert "--record" in section
    assert "--publish" in section
    assert "release-requirement.txt" in section
    for command in _fenced_commands(section):
        assert not command.startswith("gh release upload")
        assert "--clobber" not in command


def remote_asset(name, asset_id, size=12):
    return {
        "apiUrl": f"https://api.github.com/repos/vr000m/onoats-bot/releases/assets/{asset_id}",
        "id": f"RA_{asset_id}",
        "name": name,
        "size": size,
        "state": "uploaded",
    }


@pytest.mark.parametrize(
    "fields",
    [
        {"isDraft": False},
        {"isDraft": "true"},
        {"isDraft": None},
        {"isPrerelease": True},
        {"tagName": "v1.9.1"},
        {"targetCommitish": "a" * 40},
        {"databaseId": "101"},
        {"databaseId": 0},
        {"assets": None},
        {"assets": {"name": DMG}},
        {"assets": DMG},
        {"assets": [{**remote_asset(DMG, 11), "name": 5}]},
        {"assets": [{**remote_asset(DMG, 11), "name": None}]},
        {"assets": [{"size": 1}]},
        {"assets": [remote_asset("extra.txt", 11), {"name": 7}]},
        {"assets": [remote_asset("extra.txt", 11), remote_asset("extra.txt", 12)]},
        {"assets": [remote_asset("one.txt", 11), remote_asset("two.txt", 11)]},
        {"assets": [{**remote_asset(DMG, 11), "apiUrl": "https://example.invalid/11"}]},
    ],
)
def test_gate_7_fails_closed_on_invalid_draft_metadata(make, fields):
    h = make()
    h.view(**fields)
    res = h.selftest("--dry-run")
    assert_refused(h, res)
    assert h.release_calls("view")
    assert not h.calls("build_release_dmg.sh")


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
            f"{__file__}::test_real_dmg_preserves_finder_layout_and_signed_app",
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
        r"codesign|hdiutil|PlistBuddy|gh|shasum", res.stderr, re.IGNORECASE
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


@pytest.mark.parametrize("part", TAGGED_RESOURCES)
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
    config = h.root / "gitconfig"
    config.write_text("[color]\n\tui = never\n")
    res = h.selftest(
        "--dry-run",
        env={
            "GIT_CONFIG_GLOBAL": str(config),
            "GIT_CONFIG_PARAMETERS": "'color.ui=never'",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "color.ui",
            "GIT_CONFIG_VALUE_0": "never",
            "GIT_NO_REPLACE_OBJECTS": "0",
        },
    )
    assert res.returncode == 0, blob(res)
    flat = [a for c in h.calls("git") for a in c]
    assert f"refs/tags/{TAG}^{{commit}}" in flat
    assert "--untracked-files=all" in flat
    for call in h.calls("git"):
        assert call[0] == "-C"
        if call[2] == "ls-remote":
            scratch = Path(call[1])
            assert not scratch.is_relative_to(h.repo)
            assert not scratch.exists()
        else:
            assert call[1] == str(h.repo)


def test_gate_4_accepts_a_tag_after_canonical_main_moves_forward(make):
    h = make()
    main = h.git("commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "advance main")
    h.remote(main, tag_object=h.git("rev-parse", f"refs/tags/{TAG}"))
    result = h.selftest("--dry-run")
    assert result.returncode == 0, blob(result)
    assert any(
        call[2:]
        == [
            "ls-remote",
            "https://github.com/vr000m/onoats-bot.git",
            "refs/heads/main",
            f"refs/tags/{TAG}",
            f"refs/tags/{TAG}^{{}}",
        ]
        for call in h.calls("git")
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
    assert h.calls("build_release_dmg.sh") == []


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
    assert h.calls("build_release_dmg.sh") == []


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
    assert h.calls("build_release_dmg.sh") == []


def test_gate_7_auth_failure_also_stops_a_dry_run(make):
    h = make()
    h.set("auth.fail")
    res = h.selftest("--dry-run")
    assert_refused(h, res)
    assert h.calls("build_release_dmg.sh") == []


def test_gate_7_a_view_failure_names_the_first_stderr_line(make):
    h = make()
    h.set("view.rc", "1")
    h.set("view.err", "HTTP 404: Not Found\nsecond line of detail\n")
    res = h.selftest()
    assert_refused(h, res)
    assert "could not verify the draft release" in res.stderr
    assert "HTTP 404: Not Found" in res.stderr
    assert "second line of detail" not in res.stderr
    assert h.calls("build_release_dmg.sh") == []


def test_gate_7_a_published_release_fails_closed(make):
    h = make()
    h.set("view.rc", "1")
    h.set("view.err", "expected a draft release with assets metadata\n")
    res = h.selftest("--dry-run")
    assert_refused(h, res)
    assert h.calls("build_release_dmg.sh") == []


@pytest.mark.parametrize(
    "names",
    [[DMG], [SUM], [FEED], ASSETS, [SUM, "other.txt", DMG, FEED]],
    ids=["dmg-only", "sha256-only", "appcast-only", "all", "among-others"],
)
@pytest.mark.parametrize("dry", [[], ["--dry-run"]])
def test_gate_7_a_target_asset_already_present_is_refused(make, names, dry):
    h = make()
    h.view(*(remote_asset(name, i) for i, name in enumerate(names, 1)))
    res = h.selftest(*dry)
    assert_refused(h, res)
    assert h.calls("build_release_dmg.sh") == []


@pytest.mark.parametrize(
    "name", ["Onoats-1.9.00.dmg", "prefix-" + DMG, DMG + ".bak", "Onoats-1.9.0.zip"]
)
@pytest.mark.parametrize("resume", [False, True])
def test_gate_7_refuses_noncanonical_assets_before_packaging(make, name, resume):
    h = make()
    h.view(remote_asset(name, 51))
    extra = ["--resume", str(h.t / "nonexistent originals")] if resume else []
    res = h.selftest(*extra, "--dry-run")
    assert_refused(h, res)
    assert "outside the three canonical release assets" in res.stderr
    assert h.calls("build_release_dmg.sh") == []
    assert h.calls("hdiutil") == []


# --- Build and verify -------------------------------------------------------


def _refused_after_build(h: Harness, res) -> None:
    assert_refused(h, res)
    assert h.uploads() == []


@pytest.mark.parametrize(
    "flag",
    [
        "fail.builder",
        "fail.attach",
        "fail.verify_copy",
        "bad.checksum",
        "fail.sign_update",
        "fail.verify_update",
        "fail.generate_keys",
    ],
)
def test_a_build_or_verify_failure_removes_the_output_and_never_uploads(make, flag):
    h = make()
    h.set(flag)
    res = h.selftest()
    _refused_after_build(h, res)


@pytest.mark.parametrize("tmp_name", ["ordinary", "[release-build]"])
def test_builder_workspace_survives_an_unconfirmed_detach(make, tmp_name):
    h = make()
    tmp = h.tmp / tmp_name
    tmp.mkdir()
    h.set("builder.detach_failed")
    res = h.selftest(env={"TMPDIR": str(tmp)})
    assert_refused(h, res, tmp_clean=False)
    assert "cannot confirm detach" in res.stderr
    [workspace] = tmp.glob("onoats-upload-work.*/assets/.onoats-dmg.fixture")
    assert workspace.is_dir()
    assert str(workspace.parent) in res.stderr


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


@pytest.mark.parametrize("failure", ["extra", "link", "layout"])
def test_unexpected_mounted_dmg_contents_are_refused(make, failure):
    h = make()
    h.set(f"mount.{failure}")
    result = h.selftest()
    _refused_after_build(h, result)
    assert [call[0] for call in h.calls("hdiutil")] == ["attach", "detach"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("CFBundleShortVersionString", "1.9.1"),
        ("CFBundleVersion", "5"),
        ("LSMinimumSystemVersion", "14.5"),
        ("SUFeedURL", "https://example.invalid/appcast.xml"),
        ("SUPublicEDKey", ""),
        ("SUPublicEDKey", "a" * 44),
    ],
)
def test_mounted_app_metadata_must_match_the_tagged_app(make, field, value):
    h = make()
    (h.ctl / "mount.info.plist").write_bytes(
        plistlib.dumps({**app_info(TAG[1:]), field: value})
    )
    _refused_after_build(h, h.selftest())
    assert h.calls("sign_update") == []


@pytest.mark.parametrize("where", ["app", "tag", "mount"])
@pytest.mark.parametrize(
    "policy,value",
    [
        ("SUAllowsAutomaticUpdates", True),
        ("SUAllowsPackageUpdates", True),
        ("SUShowReleaseNotes", True),
        ("SUShowReleaseNotes", None),
        ("SUEnableSystemProfiling", True),
        ("SUEnableAutomaticChecks", False),
        ("SUScheduledCheckInterval", 1),
        ("SUScheduledCheckInterval", 86400.0),
        ("SUAllowsAutomaticUpdates", 0),
        ("SUEnableAutomaticChecks", "true"),
        ("SUEnableSystemProfiling", None),
    ],
)
def test_sparkle_policy_is_required_with_its_exact_type(make, where, policy, value):
    h = make(commit=False)
    props = app_info(TAG[1:])
    if value is None:
        del props[policy]
    else:
        props[policy] = value
    path = {
        "app": h.app / "Contents/Info.plist",
        "tag": h.source_info,
        "mount": h.ctl / "mount.info.plist",
    }[where]
    path.write_bytes(plistlib.dumps(props))
    h.commit()
    result = h.selftest()
    assert_refused(h, result)
    assert f"invalid Sparkle policy {policy}" in result.stderr
    assert h.calls("sign_update") == []


def test_mounted_framework_uses_the_pinned_version(make):
    h = make()
    (h.ctl / "mount.sparkle.plist").write_bytes(
        plistlib.dumps({"CFBundleShortVersionString": "9.9.9"})
    )
    _refused_after_build(h, h.selftest())
    assert h.calls("sign_update") == []


def test_mounted_app_designated_requirement_is_independently_checked(make):
    h = make()
    h.set("dr.copy.out", REQ_LINE.replace("net.varunsingh.onoats", "other.app"))
    _refused_after_build(h, h.selftest())
    assert h.calls("sign_update") == []


@pytest.mark.parametrize("key", ["", "bad", base64.b64encode(b"f" * 32).decode()])
def test_keychain_public_key_must_match_the_bundle(make, key):
    h = make()
    h.set("key.out", key + "\n")
    _refused_after_build(h, h.selftest())
    assert h.calls("sign_update") == []


# --- Full run ---------------------------------------------------------------


def _full(h: Harness, *extra: str):
    before = tree_digest(h.app)
    res = h.selftest(*extra)
    assert res.returncode == 0, blob(res)
    assert tree_digest(h.app) == before
    return res


def test_a_full_run_uploads_and_reads_back_all_three_assets(make):
    h = make()
    res = _full(h)
    [out_dir] = h.out_dirs()
    assert sorted(p.name for p in out_dir.iterdir()) == sorted(ASSETS)
    assert h.gh_calls()[0] == ["auth", "status", "--hostname", "github.com"]
    for call in h.release_calls("view"):
        assert call[:3] == ["release", "view", TAG]
        assert flag_value(call, "--repo") == SLUG
        assert set(flag_value(call, "--json").split(",")) == {
            "databaseId",
            "isDraft",
            "isPrerelease",
            "tagName",
            "targetCommitish",
            "assets",
        }
    downloads = [c for c in h.gh_calls() if c[:1] == ["api"] and "GET" in c]
    assert len(h.uploads()) == len(ASSETS)
    [_, snapshot_dmg] = h.calls("build_release_dmg.sh")[0]
    snapshot = Path(snapshot_dmg).parent
    assert snapshot.is_relative_to(h.tmp) and not snapshot.exists()
    for call, name in zip(h.uploads(), ASSETS, strict=True):
        assert call == [
            "api",
            f"https://uploads.github.com/repos/vr000m/onoats-bot/releases/{DRAFT_ID}/assets?name={name}",
            "--hostname",
            "github.com",
            "--method",
            "POST",
            "-H",
            "Content-Type: application/octet-stream",
            "--input",
            str(snapshot / name),
        ]
    served_assets = json.loads((h.ctl / "view.default").read_text())["assets"]
    assert {asset["name"] for asset in served_assets} == set(ASSETS)
    for asset in served_assets:
        asset_id = asset["apiUrl"].rsplit("/", 1)[1]
        assert any(
            c[1] == f"repos/vr000m/onoats-bot/releases/assets/{asset_id}"
            and "Accept: application/octet-stream" in c
            for c in downloads
        )
        assert (h.ctl / f"remote.asset.{asset_id}").read_bytes() == (
            out_dir / asset["name"]
        ).read_bytes()
    assert not any("--clobber" in c or "DELETE" in c for c in h.gh_calls())
    text = blob(res)
    assert str(out_dir / DMG) in text
    assert hashlib.sha256((out_dir / DMG).read_bytes()).hexdigest() in text
    assert CDHASH in text
    assert REQ_LINE in text


def test_the_tools_are_called_with_the_pinned_arguments(make):
    h = make()
    _full(h)

    proves = [c for c in h.calls("codesign") if c[:1] == ["--verify"]]
    assert all({"--deep", "--strict"} <= set(c) for c in proves)
    verified = [Path(c[-1]) for c in proves]
    assert h.app in verified
    [mounted] = [p for p in verified if p.name == "Onoats.app" and p != h.app]
    assert any(p.name == "Sparkle.framework" and mounted in p.parents for p in verified)
    for path in (h.app, mounted):
        assert ["-dr", "-", str(path)] in h.calls("codesign")
        assert ["-dvvv", str(path)] in h.calls("codesign")
    dmg = mounted.parent.parent / "assets" / DMG
    assert h.calls("build_release_dmg.sh") == [[str(h.app), str(dmg)]]
    assert h.calls("hdiutil") == [
        [
            "attach",
            "-readonly",
            "-nobrowse",
            "-noautoopen",
            "-mountpoint",
            str(mounted.parent),
            str(dmg),
        ],
        ["detach", str(mounted.parent)],
    ]
    assert h.calls("generate_keys") == [["--account", "onoats", "-p"]]
    assert h.calls("sign_update") == [
        ["--account", "onoats", "-p", str(dmg)],
        ["--account", "onoats", "--verify", str(dmg), SIGNATURE],
    ]
    assert any(c[:2] == ["-a", "256"] for c in h.calls("shasum"))


def test_the_sha256_file_is_exact_and_verifies_after_being_moved(make, short_tmp):
    h = make()
    _full(h)
    [out_dir] = h.out_dirs()
    digest = hashlib.sha256((out_dir / DMG).read_bytes()).hexdigest()
    assert (out_dir / SUM).read_text() == f"{digest}  {DMG}\n"
    elsewhere = short_tmp / "elsewhere"
    elsewhere.mkdir()
    shutil.copy(out_dir / DMG, elsewhere)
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
    assert h.uploads() == []
    assert len(h.release_calls("view")) >= 2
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
    for name in ("codesign", "build_release_dmg.sh", "git", "shasum", "hdiutil", "gh"):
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
    for name in ("git", "gh", "codesign", "build_release_dmg.sh"):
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
    assert h.uploads() == []
    assert len(h.release_calls("view")) >= 2


@pytest.mark.parametrize("name", [*ASSETS, "extra.txt"])
def test_an_asset_appearing_before_upload_means_no_upload(make, name):
    h = make()
    h.view(remote_asset(name, 100), number=2)
    res = h.selftest()
    assert res.returncode != 0
    assert h.uploads() == []


def test_the_release_going_public_before_upload_means_no_upload(make):
    h = make()
    h.view(number=2, isDraft=False)
    res = h.selftest()
    assert res.returncode != 0
    assert h.uploads() == []


@pytest.mark.parametrize(
    "observed",
    [[], [DMG], [SUM], [FEED], ASSETS],
    ids=["none", "dmg-only", "sha256-only", "appcast-only", "all"],
)
def test_a_failed_upload_reports_the_draft_and_keeps_the_output(make, observed):
    h = make()
    h.set("upload.rc", "1")
    h.set(
        "upload.report",
        json.dumps(
            h.draft(*(remote_asset(name, i) for i, name in enumerate(observed, 1)))
        ),
    )
    res = h.selftest()
    assert res.returncode == 1, blob(res)
    assert "success" not in blob(res).lower()
    assert len(h.release_calls("view")) >= 3
    assert h.uploads() != []
    [out_dir] = h.out_dirs()
    assert sorted(p.name for p in out_dir.iterdir()) == sorted(ASSETS)
    assert str(out_dir) in blob(res)
    for name in ASSETS:
        state = "present" if name in observed else "not present"
        assert f"{name} is {state} on the draft" in res.stderr
    assert {c[1] for c in h.gh_calls() if c[0] == "release"} == {"view"}
    assert not any("--clobber" in c for c in h.gh_calls())
    assert list(h.tmp.iterdir()) == []


def test_a_failed_upload_reports_an_incomplete_asset(make):
    h = make()
    h.set("upload.rc", "1")
    starter = {**remote_asset(DMG, 55, size=0), "state": "starter"}
    h.set("upload.report", json.dumps(h.draft(starter)))
    res = h.selftest()
    assert res.returncode == 1, blob(res)
    assert f"{DMG} is incomplete on the draft" in res.stderr
    assert f"{SUM} is not present on the draft" in res.stderr
    assert f"{FEED} is not present on the draft" in res.stderr
    assert len(h.uploads()) == 1
    assert not any("DELETE" in call for call in h.gh_calls())


def test_a_failed_upload_with_a_failed_listing_asks_to_inspect_the_draft(make):
    h = make()
    h.set("upload.rc", "1")
    h.set("upload.view_rc", "1")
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
@pytest.mark.parametrize("hold", ["builder", "attach", "codesign-copy", "gh-view"])
def test_a_signal_before_upload_exits_and_removes_everything(make, hold, sig, rc):
    h = make()
    got, _, err = _signal_at(h, hold, sig)
    assert got == rc, err
    assert h.out_dirs() == []
    assert list(h.tmp.iterdir()) == []
    assert h.uploads() == []
    assert h.hostile_ran() == []


@pytest.mark.parametrize("sig,rc", SIGNALS)
def test_a_signal_during_upload_keeps_the_output_and_asks_to_inspect(make, sig, rc):
    h = make()
    got, out, err = _signal_at(h, "gh-upload", sig)
    assert got == rc, err
    [out_dir] = h.out_dirs()
    assert sorted(p.name for p in out_dir.iterdir()) == sorted(ASSETS)
    assert str(out_dir) in out + err
    assert "inspect" in (out + err).lower()
    assert len(h.release_calls("view")) >= 2
    assert len(h.uploads()) == 1
    assert list(h.tmp.iterdir()) == []


# --- Gate order -------------------------------------------------------------


def test_order_override_check_before_gate_1(make):
    h = make()
    res = h.selftest(tag="V1.9.0", omit=("ONOATS_UPLOAD_HDIUTIL",))
    assert_refused(h, res)
    assert "ONOATS_UPLOAD_HDIUTIL" in res.stderr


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
    h.set("fail.builder")
    res = h.selftest()
    assert_refused(h, res)
    assert h.calls("build_release_dmg.sh") == []


# --- Darwin-only cases with the real tools ----------------------------------

CODESIGN = "/usr/bin/codesign"
DITTO = "/usr/bin/ditto"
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


def build_signed_app(app: Path, version: str, *, with_sparkle=False) -> None:
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Resources").mkdir()
    with open(app / "Contents" / "Info.plist", "wb") as fh:
        plistlib.dump(
            {
                **app_info(version),
                "CFBundleExecutable": "Onoats",
                "CFBundleIdentifier": "net.varunsingh.onoats.fixture",
                "CFBundleName": "Onoats",
                "CFBundlePackageType": "APPL",
            },
            fh,
        )
    for part in APP_PARTS:
        path = app / "Contents" / part
        path.parent.mkdir(exist_ok=True)
        if path.suffix:
            path.write_text("binary\n")
        elif path.name == "uv":
            # The universal DMG verification expects independently signed Mach-O code.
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
            code = _run([CODESIGN, "--force", "-s", "-", str(path)])
            assert code.returncode == 0, blob(code)
    data = app / "Contents" / "Resources" / "data.txt"
    data.write_text("resource\n")
    assert (
        _run([XATTR, "-w", "com.example.fixture", "value", str(data)]).returncode == 0
    )
    if with_sparkle:
        write_sparkle_fixture(app, signed=True)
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


def _signed_harness(make) -> Harness:
    h = make(commit=False)
    shutil.rmtree(h.app)
    build_signed_app(h.app, "1.9.0", with_sparkle=True)
    return h


def _real_tool_env(h: Harness, codesign: Path | str) -> dict[str, str]:
    return {
        "ONOATS_UPLOAD_CODESIGN": str(codesign),
        "ONOATS_UPLOAD_PLISTBUDDY": PLISTBUDDY,
        "ONOATS_UPLOAD_SHASUM": "/usr/bin/shasum",
    }


def test_the_script_runs_with_the_real_tools_against_an_adhoc_fixture(make):
    need_darwin(DITTO, CODESIGN, HDIUTIL, PLISTBUDDY, XATTR, "/usr/bin/shasum")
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
    assert sorted(p.name for p in out_dir.iterdir()) == sorted(ASSETS)
    assert h.uploads() == []


def test_gate_6_refuses_the_unmodified_adhoc_requirement(make):
    need_darwin(DITTO, CODESIGN, HDIUTIL, PLISTBUDDY, XATTR, "/usr/bin/shasum")
    h = _signed_harness(make)
    raw = _run([CODESIGN, "-dr", "-", str(h.app)]).stdout
    assert raw.startswith("# designated => "), raw
    (h.native / "release-requirement.txt").write_text(raw)
    h.commit()
    res = h.selftest("--dry-run", env=_real_tool_env(h, CODESIGN))
    assert_refused(h, res)
    assert re.search(r"requirement|designated", res.stderr, re.IGNORECASE)
    assert h.gh_calls() == []


def _production_shape(h):
    shutil.copy(DMG_BUILDER, h.native / DMG_BUILDER.name)
    archive = h.native / f"build/sparkle-{SPARKLE_VERSION}/Sparkle.tar.xz"
    archive.parent.mkdir(parents=True)
    with tarfile.open(archive, "w:xz") as tar:
        tar.add(h.app / "Contents/Resources/Sparkle-LICENSE.txt", arcname="./LICENSE")
        for entry in ("generate_keys", "sign_update"):
            tar.add(h.stubs / entry, arcname=f"./bin/{entry}")
    (h.native / "sparkle-pin.txt").write_text(
        f"{SPARKLE_VERSION} {hashlib.sha256(archive.read_bytes()).hexdigest()}\n"
    )
    return archive


def test_a_normal_run_ignores_the_overrides_and_a_hostile_path(make):
    need_darwin(DITTO, CODESIGN, HDIUTIL, PLISTBUDDY)
    if not any(Path(p).exists() for p in GH_PATHS):
        _need("a real gh", False, require=REQUIRE_DARWIN)
    h = make(tag="v0.0.0", app_version="0.0.1")
    _production_shape(h)
    res = h.run(
        "v0.0.0",
        "--dry-run",
        env={
            "ONOATS_UPLOAD_APP": str(h.app),
            "ONOATS_UPLOAD_GH": str(h.t / "fake-gh"),
        },
    )
    assert res.returncode != 0, blob(res)
    assert "gate 3" in res.stderr
    assert "0.0.1" in res.stderr
    assert h.hostile_ran() == []
    assert h.gh_calls() == []
    for name in (
        "codesign",
        "build_release_dmg.sh",
        "git",
        "shasum",
        "hdiutil",
        "plistbuddy",
    ):
        assert h.calls(name) == [], name


def test_a_normal_run_with_an_override_app_still_reports_the_missing_app(make):
    need_darwin(DITTO, CODESIGN, HDIUTIL, PLISTBUDDY)
    if not any(Path(p).exists() for p in GH_PATHS):
        _need("a real gh", False, require=REQUIRE_DARWIN)
    h = make(tag="v0.0.0", app_version="0.0.0")
    _production_shape(h)
    fixture_app = h.root / "elsewhere" / "Onoats.app"
    shutil.copytree(h.app, fixture_app)
    shutil.rmtree(h.app)
    res = h.run("v0.0.0", "--dry-run", env={"ONOATS_UPLOAD_APP": str(fixture_app)})
    assert res.returncode != 0, blob(res)
    assert "gate 3" in res.stderr and "Onoats.app" in res.stderr
    assert h.gh_calls() == []
    assert h.hostile_ran() == []


def test_normal_mode_checks_the_archive_before_executing_sparkle_tools(make):
    need_darwin(DITTO, CODESIGN, HDIUTIL, PLISTBUDDY)
    if not any(Path(p).exists() for p in GH_PATHS):
        _need("a real gh", False, require=REQUIRE_DARWIN)
    h = make(tag="v0.0.0", app_version="0.0.0")
    archive = _production_shape(h)
    archive.write_bytes(archive.read_bytes() + b"unverified bytes")
    result = h.run("v0.0.0", "--dry-run")
    assert result.returncode != 0
    assert "gate 2" in result.stderr and "digest mismatch" in result.stderr
    assert h.calls("generate_keys") == h.calls("sign_update") == []


# --- Docs pins ---------------------------------------------------------------

AGENTS = ROOT / "AGENTS.md"
INSTALL = ROOT / "docs" / "installation.md"
TOP_README = ROOT / "README.md"
ASSET_PATTERN = "Onoats-X.Y.Z.dmg"
INSTALL_ANCHOR = "downloaded-app-installs-its-own-recorder"


def _install_section() -> str:
    text = INSTALL.read_text()
    m = re.search(r"^## Downloaded app \(installs its own recorder\)\s*$", text, re.M)
    assert m, "docs/installation.md needs a 'Downloaded app' section"
    rest = text[m.end() :]
    end = re.search(r"^## ", rest, re.M)
    return rest[: end.start()] if end else rest


def test_the_script_builds_the_asset_name_the_docs_use():
    text = _install_section()
    assert ASSET_PATTERN in text
    assert f"{ASSET_PATTERN}.sha256" in text
    assert "Onoats-1.9.0.zip.sha256" in text


def test_agents_names_the_release_sequence_and_its_gates():
    text = AGENTS.read_text()
    assert "native/release_upload.sh" in text
    assert "native/release_publish.sh" in text
    assert "--resume" in text
    assert "--draft" in text
    assert "smoke" in text
    # the skill's create path publishes at once: the paragraph must say to stop first
    assert "Stop before its create" in text
    assert "so don't hand-type" not in text


def test_native_readme_points_at_the_install_section():
    text = README.read_text()
    assert "release-requirement.txt" in text
    assert "docs/installation.md" in text
    assert "release_publish.sh" in _readme_section()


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


# --- Retained originals and canonical refs ---------------------------------


def retained_outputs(h):
    retained = h.t / "retained originals"
    retained.mkdir()
    dmg = retained / DMG
    dmg.write_bytes(b"fixture DMG bytes\0\xff")
    checksum = retained / SUM
    checksum.write_text(f"{hashlib.sha256(dmg.read_bytes()).hexdigest()}  {DMG}\n")
    result = subprocess.run(
        [
            sys.executable,
            str(APPCAST_SCRIPT),
            "write",
            TAG,
            str(h.app),
            str(dmg),
            str(checksum),
            str(retained / FEED),
            "--signature",
            SIGNATURE,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, blob(result)
    return retained


def draft_assets(h, retained, names):
    assets = []
    for asset_id, name in enumerate(names, 55):
        data = (retained / name).read_bytes()
        (h.ctl / f"remote.asset.{asset_id}").write_bytes(data)
        assets.append(remote_asset(name, asset_id, len(data)))
    h.view(*assets)
    return assets


@pytest.mark.parametrize("existing", [[], [DMG], [SUM, FEED], ASSETS])
@pytest.mark.parametrize("dry", [[], ["--dry-run"]])
def test_resume_verifies_and_only_uploads_missing_originals(make, existing, dry):
    h = make()
    retained = retained_outputs(h)
    draft_assets(h, retained, existing)
    before = tree_digest(retained)
    result = h.selftest("--resume", str(retained), *dry)
    assert result.returncode == 0, blob(result)
    uploaded = [call[1].split("?name=")[1] for call in h.uploads()]
    assert uploaded == (
        [] if dry else [name for name in ASSETS if name not in existing]
    )
    downloads = [call for call in h.gh_calls() if "GET" in call]
    assert downloads or (not existing and dry)
    assert all("Accept: application/octet-stream" in call for call in downloads)
    assert h.calls("build_release_dmg.sh") == []
    assert [c[2] for c in h.calls("sign_update")] == ["--verify"]
    assert tree_digest(retained) == before
    assert h.out_dirs() == []


def test_resume_uploads_the_verified_appcast_after_its_original_changes(make):
    h = make()
    retained = retained_outputs(h)
    appcast = retained / FEED
    verified = appcast.read_bytes()
    h.set("change_retained_appcast", str(appcast))
    result = h.selftest("--resume", str(retained))
    assert result.returncode == 0, blob(result)
    assert appcast.read_bytes() == b"changed after verification"
    attach_path = h.calls("hdiutil")[0][-1]
    snapshot = Path(attach_path).parent
    assert snapshot.is_relative_to(h.tmp)
    assert all(
        Path(flag_value(call, "--input")).parent == snapshot for call in h.uploads()
    )
    assets = json.loads((h.ctl / "view.default").read_text())["assets"]
    [asset] = [asset for asset in assets if asset["name"] == FEED]
    asset_id = asset["apiUrl"].rsplit("/", 1)[1]
    assert (h.ctl / f"remote.asset.{asset_id}").read_bytes() == verified


@pytest.mark.parametrize("special", ["symlink", "fifo"])
def test_resume_refuses_a_nonregular_original_before_mounting(make, special):
    h = make()
    retained = retained_outputs(h)
    appcast = retained / FEED
    other = appcast.with_suffix(".original")
    appcast.rename(other)
    if special == "symlink":
        appcast.symlink_to(other)
    else:
        os.mkfifo(appcast)
    result = h.selftest("--resume", str(retained))
    assert result.returncode == 1, blob(result)
    assert "cannot snapshot retained assets" in result.stderr
    assert h.calls("hdiutil") == []
    assert h.uploads() == []
    assert other.is_file()
    assert not list(h.tmp.iterdir())


@pytest.mark.parametrize("bad_input", ["checksum", "signature"])
def test_resume_verifies_retained_bytes_before_mounting(make, bad_input):
    h = make()
    retained = retained_outputs(h)
    if bad_input == "checksum":
        (retained / DMG).write_bytes(b"changed after retention")
        diagnostic = "retained appcast or DMG checksum verification failed"
    else:
        h.set("fail.verify_update")
        diagnostic = "DMG signature verification failed"
    result = h.selftest("--resume", str(retained))
    assert result.returncode == 1, blob(result)
    assert diagnostic in result.stderr
    assert h.calls("hdiutil") == []
    assert h.uploads() == []


@pytest.mark.parametrize("resume", [False, True])
def test_mounted_app_rejects_appledouble_entries(make, resume):
    h = make()
    h.set("mount.appledouble")
    args = ["--resume", str(retained_outputs(h))] if resume else []
    result = h.selftest(*args)
    assert result.returncode == 1, blob(result)
    assert "mounted app contains an AppleDouble entry" in result.stderr
    assert [call[0] for call in h.calls("hdiutil")] == ["attach", "detach"]
    assert h.uploads() == []


@pytest.mark.parametrize("name", ASSETS)
def test_resume_rejects_mismatched_hosted_originals_even_with_the_same_size(make, name):
    h = make()
    retained = retained_outputs(h)
    [asset] = draft_assets(h, retained, [name])
    served = h.ctl / f"remote.asset.{asset['apiUrl'].rsplit('/', 1)[1]}"
    data = served.read_bytes()
    served.write_bytes(bytes([data[0] ^ 1]) + data[1:])
    before = tree_digest(retained)
    result = h.selftest("--resume", str(retained))
    assert result.returncode != 0, blob(result)
    assert name in result.stderr
    assert h.uploads() == []
    assert tree_digest(retained) == before


def test_upload_stops_if_github_serves_different_bytes(make):
    h = make()
    (h.ctl / "upload.serve").write_bytes(b"x" * len(b"fixture-dmg-image-bytes"))
    result = h.selftest()
    assert result.returncode != 0, blob(result)
    assert "bytes differ" in result.stderr
    assert len(h.uploads()) == 1
    [retained] = h.out_dirs()
    assert sorted(p.name for p in retained.iterdir()) == sorted(ASSETS)


def test_upload_stops_if_the_first_remote_asset_is_replaced_between_writes(make):
    h = make()
    h.set("replace_after_first_get")
    result = h.selftest()
    assert result.returncode != 0, blob(result)
    assert "changed between upload steps" in result.stderr
    assert len(h.uploads()) == 1
    [retained] = h.out_dirs()
    assert (h.ctl / "remote.asset.9000").read_bytes() == (retained / DMG).read_bytes()
    assert "inspect the draft" in result.stderr


@pytest.mark.parametrize(
    "case",
    [
        "different-tag",
        "missing-tag",
        "unmerged",
        "missing",
        "pending",
        "malformed",
        "duplicate",
        "non-merge",
        "unreachable",
    ],
)
def test_uploader_refuses_targets_outside_the_integrated_release_history(make, case):
    h = make(make_tag=False, commit=False)
    h.commit()
    previous = h.git("rev-parse", "HEAD")
    if case == "missing":
        h.git("rm", RELEASE_EVIDENCE)
    elif case in {"pending", "malformed", "duplicate", "non-merge", "unreachable"}:
        updater, other = h.merges
        if case == "unreachable":
            side = h.git("commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "side")
            unreachable = h.git(
                "commit-tree",
                "HEAD^{tree}",
                "-p",
                "HEAD",
                "-p",
                side,
                "-m",
                "divergent merge",
            )
        divergent = unreachable if case == "unreachable" else ""
        other = {
            "pending": "pending",
            "malformed": other.upper(),
            "duplicate": updater,
            "non-merge": previous,
            "unreachable": divergent,
        }[case]
        (h.repo / RELEASE_EVIDENCE).write_text(
            f"updater {updater}\nonoats-start {other}\n"
        )
        h.git("add", "--", RELEASE_EVIDENCE)
    h.git("commit", "--allow-empty", "-qm", "release candidate")
    h.git("tag", "-a", TAG, "-m", "fixture")
    target = h.git("rev-parse", "HEAD")
    tag_object = h.git("rev-parse", f"refs/tags/{TAG}")
    h.remote(
        previous if case == "unmerged" else target,
        tag_sha=previous if case == "different-tag" else None,
        tag_object=None if case == "missing-tag" else tag_object,
    )
    result = h.selftest("--dry-run")
    assert_refused(h, result)
    assert "gate 4" in result.stderr
    assert h.gh_calls() == []
    assert h.calls("codesign") == []


@pytest.mark.parametrize(
    "case",
    [
        "unrelated",
        "cli-only",
        "swapped",
        "start-already-present",
        "updater-already-present",
    ],
)
def test_merge_evidence_must_identify_the_actual_incoming_feature(make, case):
    h = make(make_tag=False, commit=False)
    h.commit()
    updater, start = h.merges
    updater_before, updater_incoming = h.git(
        "show", "-s", "--format=%P", updater
    ).split()
    start_before, start_incoming = h.git("show", "-s", "--format=%P", start).split()
    if case == "swapped":
        updater, start = start, updater
    else:
        if case == "unrelated":
            incoming = h.git(
                "commit-tree",
                "HEAD^{tree}",
                "-p",
                updater_before,
                "-m",
                "unrelated work",
            )
            before = updater_before
        elif case == "cli-only":
            incoming = h.git("rev-parse", f"{start_incoming}^")
            before = start_before
        elif case == "start-already-present":
            before, incoming = start, start_incoming
        else:
            before, incoming = updater, updater_incoming
        recorded = h.git(
            "commit-tree",
            "HEAD^{tree}",
            "-p",
            before,
            "-p",
            incoming,
            "-m",
            "unproven merge",
        )
        release_parent = h.git(
            "commit-tree",
            "HEAD^{tree}",
            "-p",
            "HEAD",
            "-p",
            recorded,
            "-m",
            "carry candidate merge",
        )
        h.git("update-ref", "HEAD", release_parent)
        if case in ("unrelated", "updater-already-present"):
            updater = recorded
        else:
            start = recorded
    (h.repo / RELEASE_EVIDENCE).write_text(f"updater {updater}\nonoats-start {start}\n")
    h.git("add", "--", RELEASE_EVIDENCE)
    h.git("commit", "-qm", "record candidate merges")
    h.git("tag", "-a", TAG, "-m", "fixture")
    h.remote(
        h.git("rev-parse", "HEAD"), tag_object=h.git("rev-parse", f"refs/tags/{TAG}")
    )
    result = h.selftest("--dry-run")
    assert_refused(h, result)
    message = (
        "was already present"
        if case.endswith("already-present")
        else "expected integration commits"
    )
    assert message in result.stderr
    assert h.gh_calls() == []
