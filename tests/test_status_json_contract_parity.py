"""Parity guard: ``docs/status-json-contract.md`` must mirror ``status_json``.

The doc calls ``src/onoats/status_json.py`` the source of truth and itself a
mirror. This test parses the doc's ``## Key table`` and ``## Warning branch keys``
tables and fails when either side drifts: a key or type added, removed or renamed
in only one place, a different branch set, endpoint vocabulary or schema version.
"""

from __future__ import annotations

import re
from pathlib import Path

from onoats import app_view, status_json

_DOC = Path(__file__).resolve().parents[1] / "docs" / "status-json-contract.md"
_TEXT = _DOC.read_text(encoding="utf-8")


def _section(heading: str) -> str:
    marker = f"\n## {heading}\n"
    assert marker in _TEXT, f"contract doc has no '## {heading}' section"
    body = _TEXT.split(marker, 1)[1]
    return body.split("\n## ", 1)[0]


def _split_row(line: str) -> list[str]:
    cells = re.split(r"(?<!\\)\|", line.strip().strip("|"))
    return [c.strip().replace("\\|", "|") for c in cells]


def _table(heading: str) -> list[list[str]]:
    rows = []
    for line in _section(heading).splitlines():
        if not line.startswith("|"):
            continue
        cells = _split_row(line)
        if set("".join(cells)) <= set("-: "):
            continue
        rows.append(cells)
    assert rows, f"no table under '## {heading}'"
    return rows[1:]


def _ticked(cell: str) -> str:
    m = re.fullmatch(r"`([^`]+)`", cell)
    assert m, f"first column cell is not one backticked token: {cell!r}"
    return m.group(1)


def _key_rows() -> dict[str, list[str]]:
    rows = {}
    for cells in _table("Key table"):
        key = _ticked(cells[0])
        assert key not in rows, f"duplicate key row {key}"
        rows[key] = cells
    return rows


def test_doc_key_column_equals_contract_keys():
    doc_keys = set(_key_rows())
    code_keys = set(status_json.CONTRACT_KEYS)
    assert doc_keys - code_keys == set(), "keys only in the doc"
    assert code_keys - doc_keys == set(), "keys only in CONTRACT_KEYS"


def test_doc_type_column_equals_contract_key_types():
    rows = _key_rows()
    mismatched = {
        k: (rows[k][1].strip("`"), t)
        for k, t in status_json.CONTRACT_KEYS.items()
        if rows[k][1].strip("`") != t
    }
    assert mismatched == {}


def test_doc_row_order_matches_contract_keys_order():
    assert list(_key_rows()) == list(status_json.CONTRACT_KEYS)


def test_warning_branch_table_equals_warning_branch_keys():
    doc = [_ticked(cells[0]) for cells in _table("Warning branch keys")]
    assert len(doc) == len(set(doc))
    assert set(doc) == set(status_json.WARNING_BRANCH_KEYS)
    assert len(status_json.WARNING_BRANCH_KEYS) == len(
        set(status_json.WARNING_BRANCH_KEYS)
    )


def test_key_table_lists_branches_only_as_a_wildcard():
    named = [
        k
        for k in _key_rows()
        if k.startswith("warnings.branches.")
        and k.split(".")[2] in status_json.WARNING_BRANCH_KEYS
    ]
    assert named == []


def test_endpoint_kinds_match_the_kind_row():
    kind_type = _key_rows()["stt.endpoint.kind"][1].strip("`")
    assert tuple(kind_type.split("|")) == status_json.ENDPOINT_KINDS
    assert status_json.CONTRACT_KEYS["stt.endpoint.kind"] == "|".join(
        status_json.ENDPOINT_KINDS
    )


def test_endpoint_keys_match_the_endpoint_rows():
    doc = tuple(
        k.removeprefix("stt.endpoint.")
        for k in _key_rows()
        if k.startswith("stt.endpoint.")
    )
    assert doc == status_json.ENDPOINT_KEYS
    prose = re.search(r"one fixed key set \(([^)]*)\)", _TEXT.replace("\n", " "))
    assert prose, "doc no longer states the endpoint key set"
    assert tuple(re.findall(r"`([^`]+)`", prose.group(1))) == status_json.ENDPOINT_KEYS


def test_data_root_used_matches_the_used_row():
    used = _key_rows()["data_root.used"][1].strip("`")
    assert tuple(used.split("|")) == status_json.DATA_ROOT_USED


def test_schema_version_matches_doc():
    note = _key_rows()["schema_version"][2]
    assert re.search(r"`(\d+)`", note).group(1) == str(status_json.SCHEMA_VERSION)
    assert f"(v{status_json.SCHEMA_VERSION})" in _TEXT.splitlines()[0]
    assert re.search(rf"starts at `{status_json.SCHEMA_VERSION}`", _TEXT), (
        "versioning policy no longer states the starting version"
    )


def test_launchctl_vocabulary_documented_in_doc():
    doc_row = _key_rows()["view.launchctl"][1].strip("`")
    assert doc_row == status_json.CONTRACT_KEYS["view.launchctl"]
    assert status_json.LAUNCHCTL_NOT_REQUESTED in doc_row.split("|")
    assert app_view.LAUNCHCTL_OK in doc_row.split("|")
    for reason in ("not-macos", "launchctl-missing", "allowlist-unavailable"):
        assert f"`{reason}`" in _TEXT


def test_doc_names_the_app_pinned_keys():
    assert (
        f"`{app_view.PINNED_AUDIO_SOURCE}={app_view.PINNED_AUDIO_SOURCE_VALUE}`"
        in _TEXT
    )
    assert f"`{app_view.PINNED_DATA_DIR}=" in _TEXT
