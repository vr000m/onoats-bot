"""Exercise draft smoke receipts and explicit Latest selection without GitHub."""

import hashlib
import json
import shutil

import pytest
from test_release_upload_script import (
    ASSETS,
    DRAFT_ID,
    Harness,
    ROOT,
    TAG,
    blob,
    draft_assets,
    remote_asset,
    retained_outputs,
)

PUBLISHER = ROOT / "native/release_publish.sh"
API = "repos/vr000m/onoats-bot/releases"


@pytest.fixture
def publisher(tmp_path):
    h = Harness(tmp_path / "fixture", commit=False)
    script = h.native / PUBLISHER.name
    shutil.copy(PUBLISHER, script)
    h.commit()
    retained = retained_outputs(h)
    assets = draft_assets(h, retained, ASSETS)
    receipt = h.t / "smoke receipt.json"
    return h, script, retained, assets, receipt


def _run(publisher, mode, *, supplied_receipt=None, tag=TAG, env=None):
    h, script, retained, _, receipt = publisher
    return h.run(
        "--selftest",
        tag,
        str(retained),
        mode,
        str(supplied_receipt or receipt),
        script=str(script),
        env={
            "ONOATS_PUBLISH_GIT": str(h.stubs / "git"),
            "ONOATS_PUBLISH_OUT": str(h.out),
            **(env or {}),
        },
    )


def _record(publisher):
    result = _run(publisher, "--record")
    assert result.returncode == 0, blob(result)
    return json.loads(publisher[-1].read_bytes())


def _patches(h):
    return [c for c in h.gh_calls() if c[:1] == ["api"] and "PATCH" in c]


def _downloads(h):
    return [c for c in h.gh_calls() if c[:1] == ["api"] and "GET" in c]


def test_smoke_receipt_matches_the_three_authenticated_downloads(publisher):
    h, _, retained, assets, receipt = publisher
    data = _record(publisher)
    assert data == {
        "schema": 1,
        "tag": TAG,
        "target_commit": h.git("rev-parse", "HEAD"),
        "draft_id": DRAFT_ID,
        "assets": {
            a["name"]: {
                "id": int(a["apiUrl"].rsplit("/", 1)[1]),
                "sha256": hashlib.sha256(
                    (retained / a["name"]).read_bytes()
                ).hexdigest(),
            }
            for a in assets
        },
    }
    for call, asset in zip(_downloads(h), assets, strict=True):
        assert call == [
            "api",
            f"{API}/assets/{asset['apiUrl'].rsplit('/', 1)[1]}",
            "--hostname",
            "github.com",
            "--method",
            "GET",
            "-H",
            "Accept: application/octet-stream",
        ]
    assert not _patches(h)
    original = receipt.read_bytes()
    assert _run(publisher, "--record").returncode != 0
    assert receipt.read_bytes() == original


def test_publication_refetches_all_assets_and_explicitly_selects_latest(publisher):
    h = publisher[0]
    _record(publisher)
    start = len(h.gh_calls())
    result = _run(publisher, "--publish")
    assert result.returncode == 0, blob(result)
    calls = h.gh_calls()[start:]
    assert calls[0] == ["auth", "status", "--hostname", "github.com"]
    assert sum(c[:1] == ["api"] and "GET" in c for c in calls) == len(ASSETS)
    assert calls[-2][:3] == ["release", "view", TAG]
    assert calls[-1] == [
        "api",
        f"{API}/{DRAFT_ID}",
        "--hostname",
        "github.com",
        "--method",
        "PATCH",
        "-F",
        "draft=false",
        "-f",
        "make_latest=true",
    ]
    assert _patches(h) == [calls[-1]]
    assert "Latest" in result.stdout


@pytest.mark.parametrize(
    "field", ["schema", "tag", "target_commit", "draft_id", "id", "sha256"]
)
def test_publication_refuses_a_stale_or_unrelated_receipt(publisher, field):
    h, _, _, _, receipt = publisher
    data = _record(publisher)
    if field in {"id", "sha256"}:
        data["assets"][ASSETS[0]][field] = 500 if field == "id" else "a" * 64
    else:
        data[field] = {
            "schema": 2,
            "tag": "v2.4.0",
            "target_commit": "a" * 40,
            "draft_id": 500,
        }[field]
    receipt.write_text(json.dumps(data))
    result = _run(publisher, "--publish")
    assert result.returncode != 0, blob(result)
    assert not _patches(h)


@pytest.mark.parametrize("mode", ["--record", "--publish"])
@pytest.mark.parametrize("index", range(len(ASSETS)))
def test_publication_rejects_same_size_replacements_from_draft_host(
    publisher, mode, index
):
    h, _, _, assets, receipt = publisher
    if mode == "--publish":
        _record(publisher)
    asset_id = assets[index]["apiUrl"].rsplit("/", 1)[1]
    served = h.ctl / f"remote.asset.{asset_id}"
    original = served.read_bytes()
    served.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    result = _run(publisher, mode)
    assert result.returncode != 0, blob(result)
    assert ASSETS[index] in result.stderr
    assert receipt.exists() == (mode == "--publish")
    assert not _patches(h)


@pytest.mark.parametrize(
    "race", ["published", "draft-id", "tag", "target", "asset-id", "extra-asset"]
)
def test_publisher_rechecks_the_draft_after_authenticating_exact_bytes(publisher, race):
    h, _, _, assets, _ = publisher
    _record(publisher)
    fields = {
        "published": {"isDraft": False},
        "draft-id": {"databaseId": 222},
        "tag": {"tagName": "v1.9.1"},
        "target": {"targetCommitish": "a" * 40},
    }
    next_view = int((h.ctl / ".nview").read_text()) + 2
    if race == "asset-id":
        assets[0] = remote_asset(assets[0]["name"], 321, assets[0]["size"])
    if race == "extra-asset":
        assets.append(remote_asset("supplement.txt", 322))
    h.view(*assets, number=next_view, **fields.get(race, {}))
    result = _run(publisher, "--publish")
    assert result.returncode != 0, blob(result)
    assert not _patches(h)
    assert len(_downloads(h)) == 2 * len(ASSETS)


def test_record_requires_the_complete_canonical_asset_set(publisher):
    h, _, _, assets, receipt = publisher
    h.view(*assets[:-1])
    assert _run(publisher, "--record").returncode != 0
    assert not receipt.exists()
    assert not _patches(h)


def test_record_refuses_wrong_appcast_even_if_remote_and_local_agree(publisher):
    h, _, retained, _, receipt = publisher
    appcast = retained / ASSETS[-1]
    payload = appcast.read_text()
    assert "arm64" in payload
    appcast.write_text(payload.replace("arm64", "x86_64"))
    draft_assets(h, retained, ASSETS)
    assert _run(publisher, "--record").returncode != 0
    assert not receipt.exists()
    assert not _patches(h)


def test_publication_stops_on_authentication_failure(publisher):
    h = publisher[0]
    _record(publisher)
    h.set("auth.fail")
    result = _run(publisher, "--publish")
    assert result.returncode != 0, blob(result)
    assert not _patches(h)


def test_no_publication_without_a_recorded_smoke(publisher):
    h = publisher[0]
    result = _run(publisher, "--publish")
    assert result.returncode != 0, blob(result)
    assert not _patches(h)


def test_publisher_rejects_a_release_tag_missing_on_canonical_github(publisher):
    h = publisher[0]
    _record(publisher)
    h.remote(h.git("rev-parse", "HEAD"))
    start = len(h.gh_calls())
    result = _run(publisher, "--publish")
    assert result.returncode != 0, blob(result)
    assert "canonical GitHub" in result.stderr
    assert h.gh_calls()[start:] == []
