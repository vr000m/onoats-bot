"""Parity guard: ``docs/status-json-contract.md`` must mirror ``status_json``.

The doc calls ``src/onoats/status_json.py`` the source of truth and itself a
mirror. This test parses the doc's ``## Key table`` and ``## Warning branch keys``
tables and fails when either side drifts: a key or type added, removed or renamed
in only one place, a different branch set, endpoint vocabulary or schema version.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from onoats import app_view, effective, status_json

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
    assert re.search(rf"current\s+version is `{status_json.SCHEMA_VERSION}`", _TEXT), (
        "versioning policy no longer states the current version"
    )


def test_launchctl_vocabulary_documented_in_doc():
    doc_row = _key_rows()["view.launchctl"][1].strip("`")
    assert doc_row == status_json.CONTRACT_KEYS["view.launchctl"]
    assert tuple(doc_row.split("|")) == app_view.LAUNCHCTL_VOCABULARY
    assert status_json.LAUNCHCTL_NOT_REQUESTED in doc_row.split("|")
    assert app_view.LAUNCHCTL_OK in doc_row.split("|")
    for reason in app_view.LAUNCHCTL_SKIP_REASONS:
        assert f"`{reason}`" in _TEXT
    for form in app_view.LAUNCHCTL_VOCABULARY:
        assert f"`{form}`" in _TEXT, f"prose does not name {form}"


def _launchctl_pattern() -> re.Pattern[str]:
    """The declared vocabulary as a regex: ``<reason>`` is the closed reason set,
    ``<keys-or-deadline>`` a non-empty comma list."""
    reasons = "|".join(map(re.escape, app_view.LAUNCHCTL_SKIP_REASONS))
    forms = []
    for form in status_json.CONTRACT_KEYS["view.launchctl"].split("|"):
        rx = re.escape(form)
        rx = rx.replace(re.escape("<reason>"), f"(?:{reasons})")
        rx = rx.replace(re.escape("<keys-or-deadline>"), r"[^,]+(?:,[^,]+)*")
        forms.append(rx)
    return re.compile("|".join(f"(?:{f})" for f in forms))


class _Runner:
    def __init__(self, launchctl, defaults):
        self.launchctl, self.defaults = launchctl, defaults

    def __call__(self, argv, env, timeout):
        if argv[1] == "read":
            return self.defaults
        return self.launchctl.get(argv[2], app_view.RunResult(1))


class _Ticker:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += 1.0
        return self.now


def _emitted_probes(tmp_path):
    ok = app_view.RunResult(0, "v\n")
    fail = app_view.RunResult(None, timed_out=True, error="timeout")
    defaults_value = app_view.RunResult(0, "/opt/onoats\n")
    common = dict(app_data_root="/d", home="/h")
    yield app_view.probe_app_view(
        {}, runner=_Runner({}, defaults_value), platform="linux", **common
    )
    yield app_view.probe_app_view(
        {},
        launchctl_path=str(tmp_path / "none"),
        defaults_path=str(tmp_path / "none"),
        platform="darwin",
        **common,
    )
    yield app_view.probe_app_view(
        {},
        runner=_Runner({}, defaults_value),
        allowlist=None,
        platform="darwin",
        **common,
    )
    for launchctl, kw in (
        ({"A": ok}, {}),
        ({"A": fail, "B": fail}, {}),
        ({"A": ok}, {"overall_timeout": 1.5, "call_timeout": 9.0, "clock": _Ticker()}),
        (
            {"A": fail},
            {"overall_timeout": 2.5, "call_timeout": 9.0, "clock": _Ticker()},
        ),
    ):
        yield app_view.probe_app_view(
            {},
            runner=_Runner(launchctl, defaults_value),
            allowlist=("A", "B"),
            platform="darwin",
            **common,
            **kw,
        )


def test_every_emitted_launchctl_status_is_in_the_declared_vocabulary(
    tmp_path, monkeypatch
):
    pattern = _launchctl_pattern()
    statuses = set()
    for probe in _emitted_probes(tmp_path):
        statuses.add(probe.launchctl)
    monkeypatch.setattr(app_view, "derive_allowlist", lambda: ())
    statuses.add(
        app_view.probe_app_view(
            {},
            app_data_root="/d",
            runner=_Runner({}, app_view.RunResult(1)),
            home="/h",
            platform="darwin",
        ).launchctl
    )
    statuses.add(status_json.LAUNCHCTL_NOT_REQUESTED)
    # Every form is exercised, so a form the emitter dropped would show too.
    kinds = {
        "partial" if s.startswith(app_view.LAUNCHCTL_PARTIAL) else s.split(":")[0]
        for s in statuses
    }
    assert kinds == {"ok", "skipped", "partial", "not-requested"}
    assert sorted(s for s in statuses if not pattern.fullmatch(s)) == []


def _source_patterns() -> list[re.Pattern[str]]:
    bullet = re.search(r"Sources are named:(.*?)\n- \*\*", _TEXT, re.S)
    assert bullet, "doc no longer lists the source forms"
    # Forms are the backticked tokens outside the prose's parenthetical asides.
    forms, depth = [], 0
    for i, part in enumerate(bullet.group(1).split("`")):
        if i % 2:
            if depth == 0:
                forms.append(part)
        else:
            depth += part.count("(") - part.count(")")
    out = []
    for form in forms:
        rx = re.escape(form)
        rx = re.sub(r"<[^>]+>", ".+", rx.replace(r"\<", "<").replace(r"\>", ">"))
        rx = rx.replace(r"\[section\.key\]", r"\[[^.\]]+\.[^\]]+\]")
        rx = rx.replace(r"\[key\]", r"\[[^\]]+\]")
        out.append(re.compile(rx))
    return out


def test_every_emitted_source_has_a_documented_form(tmp_path):
    patterns = _source_patterns()
    sources = set()
    for probe in _emitted_probes(tmp_path):
        if probe.app_cli_path is not None:
            sources.add(probe.app_cli_path.source)
    assert sources == {app_view.SOURCE_EXPLICIT}
    sources.add(app_view.SOURCE_MANAGED)
    unmatched = sorted(s for s in sources if not any(p.fullmatch(s) for p in patterns))
    assert unmatched == []


def test_app_cli_path_sources_and_path_match_the_doc():
    kinds = status_json.CONTRACT_KEYS["view.app_cli_path.source"].split("|")
    assert kinds == [app_view.SOURCE_EXPLICIT, app_view.SOURCE_MANAGED]
    assert f"`~/{app_view.MANAGED_CLI_RELATIVE}`" in _TEXT


def test_doc_names_the_app_pinned_keys():
    assert (
        f"`{app_view.PINNED_AUDIO_SOURCE}={app_view.PINNED_AUDIO_SOURCE_VALUE}`"
        in _TEXT
    )
    assert f"`{app_view.PINNED_DATA_DIR}=" in _TEXT


def test_error_locations_table_equals_error_wheres():
    doc = [_ticked(cells[0]) for cells in _table("Error locations")]
    assert len(doc) == len(set(doc))
    assert doc == list(status_json.ERROR_WHERES)
    assert len(status_json.ERROR_WHERES) == len(set(status_json.ERROR_WHERES))


def _emitted_wheres() -> tuple[set[str], list[re.Pattern[str]]]:
    """Every ``where`` the report's emitters can write, read from their source.

    The first argument of each ``note(...)`` call and each ``{"where": ...}``
    literal in ``status_json`` and ``effective``. An f-string becomes a pattern.
    """
    literals: set[str] = set()
    patterns: list[re.Pattern[str]] = []

    def take(node: ast.expr) -> None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            literals.add(node.value)
        elif isinstance(node, ast.Name) and node.id.startswith("WHERE_"):
            literals.add(getattr(effective, node.id))
        elif isinstance(node, ast.Attribute) and node.attr.startswith("WHERE_"):
            literals.add(getattr(effective, node.attr))
        elif isinstance(node, ast.JoinedStr):
            rx = "".join(
                re.escape(v.value) if isinstance(v, ast.Constant) else "[a-z_]+"
                for v in node.values
            )
            patterns.append(re.compile(rx))
        elif not (isinstance(node, ast.Name) and node.id == "where"):
            raise AssertionError(f"unrecognised where expression: {ast.dump(node)}")

    for module in (status_json, effective):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "note"
                and node.args
            ):
                take(node.args[0])
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values, strict=True):
                    if isinstance(key, ast.Constant) and key.value == "where":
                        take(value)
    return literals, patterns


def test_every_emitted_where_is_a_documented_error_location(tmp_path):
    literals, patterns = _emitted_wheres()
    ws_fields = effective.resolve_effective({"HOME": str(tmp_path)}).stt_ws
    literals |= {f"stt.ws_{name}" for name in ws_fields}
    declared = set(status_json.ERROR_WHERES)
    assert literals - declared == set()
    for rx in patterns:
        assert any(rx.fullmatch(w) for w in declared), rx.pattern
    unemitted = {
        w for w in declared - literals if not any(rx.fullmatch(w) for rx in patterns)
    }
    assert unemitted == set()
