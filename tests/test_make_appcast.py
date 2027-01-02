"""Exercise the one-item appcast writer and readback against release assets."""

import base64
import hashlib
import plistlib
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "native/make_appcast.py"
SPARKLE = "{http://www.andymatuschak.org/xml-namespaces/sparkle}"
TAG = "v2.3.4"
DMG_NAME = "Onoats-2.3.4.dmg"
RELEASE_URL = f"https://github.com/vr000m/onoats-bot/releases/tag/{TAG}"
ENCLOSURE_URL = (
    f"https://github.com/vr000m/onoats-bot/releases/download/{TAG}/{DMG_NAME}"
)
SIGNATURE = base64.b64encode(bytes(range(64))).decode()


@pytest.fixture
def files(tmp_path):
    app = tmp_path / "Onoats.app"
    (app / "Contents").mkdir(parents=True)
    (app / "Contents/Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleShortVersionString": TAG[1:],
                "CFBundleVersion": "271",
                "LSMinimumSystemVersion": "14.4",
            }
        )
    )
    dmg = tmp_path / DMG_NAME
    dmg.write_bytes(b"fixture DMG\x00\xff" * 5)
    checksum = tmp_path / f"{DMG_NAME}.sha256"
    checksum.write_text(f"{hashlib.sha256(dmg.read_bytes()).hexdigest()}  {DMG_NAME}\n")
    return app, dmg, checksum, tmp_path / "appcast.xml"


def _run(action, files, *, tag=TAG, signature=SIGNATURE):
    flags = ["--signature", signature] if action == "write" else []
    return subprocess.run(
        [sys.executable, str(SCRIPT), action, tag, *map(str, files), *flags],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )


def _write(files):
    proc = _run("write", files)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def _assert_refused(proc):
    assert proc.returncode != 0, proc.stdout
    assert proc.stderr.strip()


def test_appcast_pins_the_verified_release_inputs(files):
    _write(files)
    _, dmg, _, appcast = files
    root = ET.parse(appcast).getroot()
    assert root.tag == "rss"
    [item] = root.findall("channel/item")
    assert item.findtext("link") == RELEASE_URL
    assert item.findtext(SPARKLE + "shortVersionString") == TAG[1:]
    assert item.findtext(SPARKLE + "version") == "271"
    assert item.findtext(SPARKLE + "minimumSystemVersion") == "14.4"
    assert item.findtext(SPARKLE + "hardwareRequirements") == "arm64"
    [enclosure] = item.findall("enclosure")
    assert enclosure.get("url") == ENCLOSURE_URL
    assert enclosure.get("length") == str(dmg.stat().st_size)
    assert enclosure.get(SPARKLE + "edSignature") == SIGNATURE
    verified = _run("verify", files)
    assert verified.returncode == 0, verified.stderr
    assert verified.stdout.strip() == SIGNATURE


@pytest.mark.parametrize(
    "field,value",
    [
        ("CFBundleShortVersionString", "2.3.5"),
        ("CFBundleVersion", ""),
        ("CFBundleVersion", "271.0"),
        ("CFBundleVersion", 271),
        ("LSMinimumSystemVersion", "14.invalid"),
        ("LSMinimumSystemVersion", None),
    ],
)
def test_write_rejects_inconsistent_app_metadata(files, field, value):
    app, _, _, appcast = files
    info = app / "Contents/Info.plist"
    props = plistlib.loads(info.read_bytes())
    if value is None:
        del props[field]
    else:
        props[field] = value
    info.write_bytes(plistlib.dumps(props))
    _assert_refused(_run("write", files))
    assert not appcast.exists()


@pytest.mark.parametrize("signature", ["", "not base64", "AAAA", SIGNATURE + "\n"])
def test_write_rejects_malformed_signatures(files, signature):
    _assert_refused(_run("write", files, signature=signature))
    assert not files[-1].exists()


@pytest.mark.parametrize("action", ["write", "verify"])
@pytest.mark.parametrize("damage", ["replaced-dmg", "wrong-name", "extra-line"])
def test_appcast_operations_require_an_exact_matching_checksum(files, action, damage):
    if action == "verify":
        _write(files)
    _, dmg, checksum, _ = files
    if damage == "replaced-dmg":
        dmg.write_bytes(b"X" * dmg.stat().st_size)
    elif damage == "wrong-name":
        checksum.write_text(checksum.read_text().replace(DMG_NAME, "wrong.dmg"))
    else:
        checksum.write_text(checksum.read_text() * 2)
    _assert_refused(_run(action, files))


@pytest.mark.parametrize(
    "field,value",
    [
        ("link", "https://example.invalid/"),
        (SPARKLE + "version", "270"),
        (SPARKLE + "shortVersionString", "2.3.5"),
        (SPARKLE + "minimumSystemVersion", "14.5"),
        (SPARKLE + "hardwareRequirements", "x86_64"),
        ("enclosure:url", ENCLOSURE_URL.replace("https://", "http://")),
        ("enclosure:url", ENCLOSURE_URL.replace(TAG, "latest")),
        ("enclosure:length", "1"),
        ("enclosure:" + SPARKLE + "edSignature", "bad signature"),
        ("duplicate-item", ""),
        ("duplicate-enclosure", ""),
    ],
)
def test_readback_rejects_fields_that_cannot_describe_the_verified_assets(
    files, field, value
):
    _write(files)
    appcast = files[-1]
    root = ET.parse(appcast).getroot()
    channel = root.find("channel")
    item = channel.find("item")
    enclosure = item.find("enclosure")
    if field == "duplicate-item":
        channel.append(item)
    elif field == "duplicate-enclosure":
        item.append(enclosure)
    elif field.startswith("enclosure:"):
        enclosure.set(field.removeprefix("enclosure:"), value)
    else:
        item.find(field).text = value
    ET.ElementTree(root).write(appcast)
    _assert_refused(_run("verify", files))
