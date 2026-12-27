"""``onoats.status_json``: the one machine-readable ``status --json`` report.

Hermetic: tmp data dir and HOME, explicit ``pre_apply_env`` mappings, an injected
liveness callable, and ``_app_view`` probes monkeypatched so no ``launchctl`` or
``defaults`` is ever spawned.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from onoats import cli, effective, status, status_json
from onoats.app_view import AppViewProbe
from onoats.app_view import read_app_cli_path as _real_read_app_cli_path

_CLEARED = (
    "ONOATS_DATA_DIR",
    "KODA_DATA_DIR",
    "XDG_DATA_HOME",
    "XDG_CONFIG_HOME",
    "ONOATS_CATEGORIES",
    "STT_SERVICE",
    "STT_WS_SOCKET",
    "STT_WS_HOST",
    "STT_WS_PORT",
    "STT_WS_URI",
    "STT_WS_DEFAULT_SOCKET",
    "STT_WS_TOKEN",
    "AUDIO_SOURCE",
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    for name in _CLEARED:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setattr(effective, "app_home", lambda: str(h))
    default_cli = effective.Resolved(
        str(h / ".local" / "bin" / "onoats"), "app-default"
    )
    monkeypatch.setattr(
        status_json._app_view,
        "read_app_cli_path",
        lambda caller_env=None, **kw: (default_cli, None),
    )
    return h


def _env(home: Path, **extra: str) -> dict[str, str]:
    return {"HOME": str(home), **extra}


def _config(home: Path, text: str) -> Path:
    path = home / ".config" / "onoats" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _not_running(data_dir: Path) -> status.Liveness:
    return status.Liveness(alive=False, pid=None, status=None)


def _build(home: Path, env: dict[str, str] | None = None, **kw):
    kw.setdefault("liveness", _not_running)
    return status_json.build_status(
        pre_apply_env=_env(home) if env is None else env, **kw
    )


def _record(**kw) -> status.StatusRecord:
    base = dict(
        schema=status.STATUS_SCHEMA_VERSION,
        pid=4242,
        start_time=1.0,
        audio_source="socket",
        stt_label="x",
        running=True,
    )
    base.update(kw)
    return status.StatusRecord(**base)


def _probe(home: Path, **kw) -> AppViewProbe:
    base = dict(
        env={"HOME": str(home)},
        sources={},
        env_keys=("HOME",),
        launchctl="ok",
        shadowed=(),
        app_cli_path=effective.Resolved(
            "/app/onoats", "defaults:net.varunsingh.onoats[cliPath]"
        ),
        cli_path_note=None,
    )
    base.update(kw)
    return AppViewProbe(**base)


def _flatten(obj, prefix=""):
    """Every dotted key path in ``obj``; ``*`` for dynamic warning/error keys."""
    paths = set()
    if isinstance(obj, dict) and set(obj) == {"iso", "epoch"}:
        return paths
    if isinstance(obj, dict):
        for k, v in obj.items():
            seg = "*" if prefix == "warnings.branches" else k
            p = f"{prefix}.{seg}" if prefix else seg
            paths.add(p)
            paths |= _flatten(v, p)
    elif isinstance(obj, list):
        for item in obj:
            paths |= _flatten(item, f"{prefix}.*" if prefix else "*")
    return paths


# ---------------------------------------------------------------------------
# Whole document
# ---------------------------------------------------------------------------


def test_render_is_one_json_object_with_trailing_newline(home):
    text = status_json.render(_build(home))
    assert text.endswith("\n") and not text.endswith("\n\n")
    obj = json.loads(text)
    assert isinstance(obj, dict)
    assert obj["schema_version"] == status_json.SCHEMA_VERSION == 1


def test_every_contract_key_present_even_when_null(home):
    obj = _build(home)
    paths = _flatten(obj)
    # Keys under optional/dynamic parents are only present when the parent is.
    skipped = ("newest_session_file.value.", "warnings.branches.*", "errors.*")
    for key in status_json.CONTRACT_KEYS:
        if key.startswith(skipped):
            continue
        assert key in paths, f"{key} absent from the output"
    assert obj["newest_session_file"]["value"] is None
    assert obj["recorder"]["stopped_at"] is None


def test_populated_document_has_every_contract_key(home):
    data = home / "data"
    (data / "sessions" / "pending").mkdir(parents=True)
    (data / "sessions" / "pending" / "session_1.jsonl").write_text("{}")
    live = status.Liveness(
        alive=True, pid=7, status=_record(warning="mic: silent; stt: down")
    )
    obj = _build(home, _env(home, ONOATS_DATA_DIR=str(data)), liveness=lambda d: live)
    obj["errors"].append({"where": "w", "reason": "r"})
    paths = _flatten(obj)
    missing = [k for k in status_json.CONTRACT_KEYS if k not in paths]
    assert missing == []
    assert paths <= set(status_json.CONTRACT_KEYS)


def test_missing_config_exits_zero_with_error_inside_json(home, capsys, monkeypatch):
    monkeypatch.setenv("ONOATS_DATA_DIR", str(home / "data"))
    rc = cli.main(["status", "--json"])
    assert rc == 0
    obj = json.loads(capsys.readouterr().out)
    assert any(
        e["where"] == "config" and "not found" in e["reason"] for e in obj["errors"]
    )


def test_invalid_config_toml_exits_zero_with_error_and_default_service(
    home, capsys, monkeypatch
):
    _config(home, "this is = = not toml [")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    rc = cli.main(["status", "--json"])
    assert rc == 0
    obj = json.loads(capsys.readouterr().out)
    assert any(e["where"] == "config" for e in obj["errors"])
    assert obj["stt"]["service"]["value"] == "whisper"
    assert obj["stt"]["service"]["source"] == "default"


def test_liveness_exception_becomes_error_not_crash(home):
    def boom(_d):
        raise RuntimeError("pid helper exploded")

    obj = _build(home, liveness=boom)
    assert obj["recorder"] == {"running": False, "pid": None, "stopped_at": None}
    assert any(e["where"] == "recorder" for e in obj["errors"])


def test_recorder_running_uses_injected_liveness(home):
    live = status.Liveness(alive=True, pid=99, status=None)
    obj = _build(home, liveness=lambda d: live)
    assert obj["recorder"]["running"] is True
    assert obj["recorder"]["pid"] == 99


def test_recorder_pid_null_unless_running(home):
    live = status.Liveness(alive=False, pid=99, status=None)
    assert _build(home, liveness=lambda d: live)["recorder"]["pid"] is None


def test_cli_liveness_reports_an_unverified_pid_file_as_not_running(home, tmp_path):
    data = tmp_path / "d"
    pid_path = cli._pid_path(data)
    pid_path.parent.mkdir(parents=True)
    pid_path.write_text(f"{os.getpid()}\nonoats-bot\ncmd\n0.0\n", encoding="utf-8")
    obj = status_json.build_status(
        pre_apply_env=_env(home, ONOATS_DATA_DIR=str(data)),
        liveness=cli._identity_checked_liveness,
    )
    assert obj["recorder"]["running"] is False
    assert obj["recorder"]["pid"] is None


def test_cli_liveness_reads_the_cli_pid_path(home, tmp_path, monkeypatch):
    from onoats._vendor import pid as vendor_pid

    seen = []
    monkeypatch.setattr(
        vendor_pid, "read_pid_record", lambda path: seen.append(path) or None
    )
    data = tmp_path / "d"
    status_json.build_status(
        pre_apply_env=_env(home, ONOATS_DATA_DIR=str(data)),
        liveness=cli._identity_checked_liveness,
    )
    assert seen and set(seen) == {cli._pid_path(data)}


def test_build_status_requires_a_liveness_owner(home):
    with pytest.raises(TypeError):
        status_json.build_status(pre_apply_env=_env(home))


# ---------------------------------------------------------------------------
# data_root
# ---------------------------------------------------------------------------


def test_data_root_agree_false_without_app_view(home):
    env = _env(home, ONOATS_DATA_DIR=str(home / "elsewhere"))
    dr = _build(home, env)["data_root"]
    assert dr["cli"] == {
        "value": str(home / "elsewhere"),
        "source": "env:ONOATS_DATA_DIR",
    }
    assert dr["app"]["value"] == str(home / ".local" / "share" / "onoats")
    assert dr["agree"] is False
    assert dr["used"] == "cli"
    assert dr["legacy_env_used"] is False


def test_data_root_agree_true_when_paths_match(home):
    env = _env(home, ONOATS_DATA_DIR=str(home / ".local" / "share" / "onoats"))
    assert _build(home, env)["data_root"]["agree"] is True


def test_data_root_agree_false_under_app_view_cli_rule_uses_caller_env(
    home, monkeypatch
):
    probe = _probe(home, env={"HOME": str(home)})
    monkeypatch.setattr(status_json._app_view, "probe_app_view", lambda *a, **k: probe)
    env = _env(home, ONOATS_DATA_DIR=str(home / "caller-root"))
    obj = _build(home, env, app_view=True)
    dr = obj["data_root"]
    assert dr["cli"]["value"] == str(home / "caller-root")
    assert dr["cli"]["source"] == "env:ONOATS_DATA_DIR"
    assert dr["agree"] is False
    assert dr["used"] == "app"
    assert obj["status_file"]["path"].startswith(dr["app"]["value"])


@pytest.mark.parametrize(
    ("caller_extra", "flag", "same_file", "reported"),
    [
        ({}, None, False, True),
        ({"ONOATS_DATA_DIR": "/env/root"}, None, False, False),
        ({"ONOATS_DATA_DIR": "   "}, None, False, True),
        ({}, "/flag/root", False, False),
        ({}, None, True, False),
    ],
)
def test_app_view_keeps_a_caller_config_error_that_decided_data_root_cli(
    home, monkeypatch, caller_extra, flag, same_file, reported
):
    caller_cfg = home / "caller" / "onoats" / "config.toml"
    caller_cfg.parent.mkdir(parents=True)
    caller_cfg.write_text("[storage\ndata_dir = ", encoding="utf-8")
    app_env = {"HOME": str(home)}
    if same_file:
        app_env["XDG_CONFIG_HOME"] = str(home / "caller")
    else:
        _config(home, "")
    probe = _probe(home, env=app_env)
    monkeypatch.setattr(status_json._app_view, "probe_app_view", lambda *a, **k: probe)
    env = _env(home, XDG_CONFIG_HOME=str(home / "caller"), **caller_extra)
    obj = _build(home, env, app_view=True, data_dir_flag=flag)
    caller_errors = [
        e
        for e in obj["errors"]
        if e["where"] == "data_root.cli" and str(caller_cfg) in e["reason"]
    ]
    assert len(caller_errors) == (1 if reported else 0)
    config_errors = [e for e in obj["errors"] if e["where"] == "config"]
    assert len(config_errors) == (1 if same_file else 0)


@pytest.mark.parametrize("app_view", [False, True])
@pytest.mark.parametrize("flag", [None, "/tmp/flag"])
def test_data_root_cli_resolver_error_is_reported_only_when_the_rule_decides(
    home, monkeypatch, app_view, flag
):
    probe = _probe(home, env={"HOME": str(home)})
    monkeypatch.setattr(status_json._app_view, "probe_app_view", lambda *a, **k: probe)
    env = _env(home, ONOATS_DATA_DIR="~nosuchuserx/d")
    obj = _build(home, env, app_view=app_view, data_dir_flag=flag)
    cli_errors = [e for e in obj["errors"] if e["where"] == "data_root.cli"]
    assert len(cli_errors) == (0 if flag else 1)
    if flag:
        assert obj["data_root"]["cli"] == {
            "value": "/tmp/flag",
            "source": "flag:--data-dir",
        }


def test_data_dir_flag_overrides_cli_value_and_recomputes_agree(home):
    app_root = str(home / ".local" / "share" / "onoats")
    obj = _build(home, _env(home, KODA_DATA_DIR="/legacy"), data_dir_flag=app_root)
    dr = obj["data_root"]
    assert dr["cli"] == {"value": app_root, "source": "flag:--data-dir"}
    assert dr["agree"] is True
    assert dr["app"]["value"] == app_root
    assert dr["legacy_env_used"] is False
    assert obj["status_file"]["path"].startswith(app_root)


@pytest.mark.parametrize(
    "flag",
    ["~/x/../flagged", "~/flagged", "rel/x/../flagged", "rel/flagged", "ABS"],
)
@pytest.mark.parametrize("app_view", [False, True])
def test_data_dir_flag_is_read_and_reported_as_given(
    home, tmp_path, monkeypatch, flag, app_view
):
    # `status`, `flush` and `stop` use Path(args.data_dir): no `~` expansion. The
    # runtime blocks must read that directory, and every reported path must name it.
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    if flag == "ABS":
        flag = str(tmp_path / "abs" / "flagged")
    raw = Path(flag)
    pending = raw / "sessions" / "pending"
    pending.mkdir(parents=True)
    (pending / "session_1.jsonl").write_text("{}")
    (raw / ".active").mkdir()
    status.write_status(raw, _record())
    probe = _probe(home)
    monkeypatch.setattr(status_json._app_view, "probe_app_view", lambda *a, **k: probe)
    seen: list[Path] = []

    def liveness(data_dir: Path) -> status.Liveness:
        seen.append(data_dir)
        return status.Liveness(alive=True, pid=7, status=status.read_status(data_dir))

    obj = _build(home, data_dir_flag=flag, app_view=app_view, liveness=liveness)
    expected_root = os.path.abspath(flag)
    assert obj["data_root"]["cli"] == {
        "value": expected_root,
        "source": "flag:--data-dir",
    }
    assert obj["data_root"]["agree"] is (
        expected_root == obj["data_root"]["app"]["value"]
    )
    if app_view:
        assert seen == [Path(obj["data_root"]["app"]["value"])]
        assert obj["newest_session_file"]["value"] is None
        return
    assert seen == [raw]
    assert obj["recorder"]["pid"] == 7
    assert obj["status_file"]["path"] == os.path.join(
        expected_root, ".active", status.STATUS_FILENAME
    )
    assert obj["status_file"]["mtime"] is not None
    assert obj["newest_session_file"]["value"]["path"] == os.path.join(
        expected_root, "sessions", "pending", "session_1.jsonl"
    )


def test_config_only_data_dir_reports_config_source_via_pre_apply_env(home):
    cfg = _config(home, f'[storage]\ndata_dir = "{home}/cfgroot"\n')
    env = _env(home)
    obj = _build(home, env)
    assert obj["data_root"]["cli"]["value"] == str(home / "cfgroot")
    assert obj["data_root"]["cli"]["source"] == f"config:{cfg}[storage.data_dir]"


def test_post_apply_env_would_mislabel_but_snapshot_does_not(home):
    _config(home, f'[storage]\ndata_dir = "{home}/cfgroot"\n')
    post_apply = _env(home, ONOATS_DATA_DIR=str(home / "cfgroot"))
    assert _build(home, post_apply)["data_root"]["cli"]["source"] == (
        "env:ONOATS_DATA_DIR"
    )
    assert _build(home, _env(home))["data_root"]["cli"]["source"].startswith("config:")


def test_koda_data_dir_sets_legacy_env_used(home):
    obj = _build(home, _env(home, KODA_DATA_DIR=str(home / "old")))
    dr = obj["data_root"]
    assert dr["legacy_env_used"] is True
    assert dr["cli"]["source"] == "env:KODA_DATA_DIR (legacy)"
    assert dr["cli"]["value"] == str(home / "old")


def test_pre_apply_env_defaults_to_os_environ(home, monkeypatch):
    monkeypatch.setenv("ONOATS_DATA_DIR", str(home / "fromenv"))
    obj = status_json.build_status(liveness=_not_running)
    assert obj["data_root"]["cli"]["source"] == "env:ONOATS_DATA_DIR"


def test_build_status_does_not_mutate_process_env(home, monkeypatch):
    monkeypatch.setenv("ONOATS_DATA_DIR", str(home / "d"))
    before = dict(os.environ)
    _build(home, _env(home, STT_SERVICE="websocket"))
    assert dict(os.environ) == before


# ---------------------------------------------------------------------------
# stt endpoint
# ---------------------------------------------------------------------------

_WS = {"STT_SERVICE": "websocket"}


def _endpoint(home, **env):
    return _build(home, _env(home, **_WS, **env))["stt"]["endpoint"]


def test_endpoint_key_set_is_fixed_in_every_kind(home):
    cases = [
        {"STT_WS_SOCKET": str(home / "s.sock")},
        {"STT_WS_HOST": "h", "STT_WS_PORT": "1"},
        {"STT_WS_URI": "wss://h/x"},
        {"STT_WS_PORT": "1"},
    ]
    for env in cases:
        assert tuple(_endpoint(home, **env)) == status_json.ENDPOINT_KEYS
    non_ws = _build(home)["stt"]["endpoint"]
    assert tuple(non_ws) == status_json.ENDPOINT_KEYS


def test_endpoint_uds(home):
    sock = str(home / "s.sock")
    ep = _endpoint(home, STT_WS_SOCKET=sock)
    assert ep["kind"] == "uds"
    assert ep["path"] == sock
    assert ep["source"] == "env:STT_WS_SOCKET"
    assert ep["host"] is ep["port"] is ep["display_uri"] is ep["reason"] is None


def test_endpoint_uds_relative_socket_path_is_absolute(home, monkeypatch):
    monkeypatch.chdir(home)
    ep = _endpoint(home, STT_WS_SOCKET="run/../s.sock")
    assert ep["kind"] == "uds"
    assert ep["path"] == str(home / "s.sock")


def test_endpoint_tcp(home):
    ep = _endpoint(home, STT_WS_HOST="stt.example", STT_WS_PORT="9000")
    assert (ep["kind"], ep["host"], ep["port"]) == ("tcp", "stt.example", 9000)
    assert ep["path"] is ep["display_uri"] is ep["reason"] is None


@pytest.mark.parametrize(
    ("config_line", "env", "port", "source_key"),
    [
        ("ws_host = 'cfg-host'", {"STT_WS_PORT": "7000"}, 7000, "config-host"),
        ("ws_host = 'cfg-host'\nws_port = 7001", {}, 7001, "config-host"),
        ("ws_port = 7002", {"STT_WS_HOST": "env-host"}, 7002, "env-host"),
        ("", {"STT_WS_HOST": "env-host", "STT_WS_PORT": "7003"}, 7003, "env-host"),
    ],
)
def test_tcp_endpoint_source_is_the_host_source_whatever_set_the_port(
    home, config_line, env, port, source_key
):
    # Contract page, `stt.endpoint`: a tcp `source` names the host's input only.
    path = _config(home, f"[stt]\nservice = 'websocket'\n{config_line}\n")
    ep = _build(home, _env(home, **env))["stt"]["endpoint"]
    assert (ep["kind"], ep["port"]) == ("tcp", port)
    assert (
        ep["source"]
        == {
            "config-host": f"config:{path}[stt.ws_host]",
            "env-host": "env:STT_WS_HOST",
        }[source_key]
    )


def test_endpoint_default_tcp_has_default_source(home):
    ep = _endpoint(home)
    assert ep["kind"] == "tcp"
    assert ep["source"] == "default"


def test_endpoint_uri_is_redacted_and_query_stripped(home):
    ep = _endpoint(home, STT_WS_URI="wss://user:s3cret@h.example:8/p?token=QQQ#frag")
    assert ep["kind"] == "uri"
    assert ep["source"] == "env:STT_WS_URI"
    assert "user" not in ep["display_uri"]
    assert "s3cret" not in ep["display_uri"]
    assert "QQQ" not in ep["display_uri"]
    assert "?" not in ep["display_uri"]
    assert "h.example" in ep["display_uri"]
    assert ep["path"] is ep["host"] is ep["port"] is ep["reason"] is None


@pytest.mark.parametrize(
    ("uri", "shown"),
    [
        ("ws://alice:PWSECRET@h:bad/?token=QTOKEN", "ws://h:bad/"),
        ("wss://h:443x/v1?token=QTOKEN", "wss://h:443x/v1"),
        ("wss://h:${PORT}/v1?token=QTOKEN", "wss://h:${PORT}/v1"),
        ("ws://alice:PWSECRET@h:bad#QTOKEN", "ws://h:bad"),
        ("ws://h:443x/p#frag?token=QTOKEN", "ws://h:443x/p"),
        ("ws://h:bad?token=QTOKEN#f", "ws://h:bad"),
        ("wss://h:8/v1?token=QTOKEN", "wss://h:8/v1"),
        ("wss://h/v1", "wss://h/v1"),
    ],
)
def test_endpoint_uri_drops_query_and_fragment_for_any_port_shape(home, uri, shown):
    obj = _build(home, _env(home, **_WS, STT_WS_URI=uri))
    ep = obj["stt"]["endpoint"]
    assert (ep["kind"], ep["display_uri"]) == ("uri", shown)
    text = status_json.render(obj)
    assert "QTOKEN" not in text
    assert "PWSECRET" not in text


def test_endpoint_lone_port_is_unresolved(home):
    ep = _endpoint(home, STT_WS_PORT="9000")
    assert ep["kind"] == "unresolved"
    assert ep["reason"] == "incomplete endpoint: port without host"
    assert ep["source"] == "env:STT_WS_PORT"


def test_endpoint_lone_host_is_unresolved(home):
    ep = _endpoint(home, STT_WS_HOST="h")
    assert ep["kind"] == "unresolved"
    assert ep["reason"] == "incomplete endpoint: host without port"


def test_endpoint_non_websocket_service_is_unresolved_with_reason(home):
    ep = _build(home, _env(home, STT_SERVICE="whisper"))["stt"]["endpoint"]
    assert ep["kind"] == "unresolved"
    assert ep["reason"] == "stt.service is whisper"
    assert ep["source"] is None


@pytest.mark.parametrize("where", ["env", "file"])
def test_an_unknown_service_is_reported_without_its_value(home, where):
    """It can be a pasted key. The reader still learns which setting is wrong."""
    if where == "env":
        env = _env(home, STT_SERVICE="hf_SECRET")
        source = "env:STT_SERVICE"
    else:
        path = _config(home, '[stt]\nservice = "hf_SECRET"\n')
        env = _env(home, XDG_CONFIG_HOME=str(home / ".config"))
        source = f"config:{path}[stt.service]"
    obj = _build(home, env)
    assert obj["stt"]["service"] == {"value": "unknown", "source": source}
    assert obj["stt"]["endpoint"]["reason"] == "stt.service is unknown"
    reasons = [e["reason"] for e in obj["errors"] if e["where"] == "stt.service"]
    assert reasons == [
        'STT_SERVICE or [stt].service must be "whisper", "websocket" or "deepgram"'
    ]
    assert "secret" not in json.dumps(obj).lower()


def test_endpoint_resolver_exception_becomes_unresolved(home):
    obj = _build(home, _env(home, **_WS, STT_WS_HOST="h", STT_WS_PORT="not-a-port"))
    ep = obj["stt"]["endpoint"]
    assert ep["kind"] == "unresolved"
    assert ep["reason"]
    assert obj["stt"]["service"]["value"] == "websocket"


def test_endpoint_resolve_effective_exception_never_fails_command(home, monkeypatch):
    real = status_json._effective.resolve_effective

    def raising(env, **kw):
        snap = real(env, **kw)
        return type(snap)(
            **{**snap.__dict__, "endpoint": None, "endpoint_error": "boom: redacted"}
        )

    monkeypatch.setattr(status_json._effective, "resolve_effective", raising)
    ep = _endpoint(home)
    assert (ep["kind"], ep["reason"]) == ("unresolved", "boom: redacted")


def test_stt_service_never_null_when_config_cannot_load(home):
    _config(home, "broken = = toml")
    obj = _build(home, _env(home, XDG_CONFIG_HOME=str(home / ".config")))
    assert obj["stt"]["service"] == {"value": "whisper", "source": "default"}
    assert obj["errors"]


def test_unresolved_endpoint_never_changes_service(home):
    obj = _build(home, _env(home, **_WS, STT_WS_PORT="9000"))
    assert obj["stt"]["endpoint"]["kind"] == "unresolved"
    assert obj["stt"]["service"]["value"] == "websocket"


def test_token_and_userinfo_never_appear_anywhere(home):
    token = "TOKEN-SENTINEL-8841"
    secret = "PASSWORD-SENTINEL-2207"
    env = _env(
        home,
        **_WS,
        STT_WS_TOKEN=token,
        STT_WS_URI=f"wss://alice:{secret}@h.example/p?token={token}&k=v",
    )
    text = status_json.render(_build(home, env))
    assert token not in text
    assert secret not in text
    assert "alice" not in text
    bad = _env(
        home, **_WS, STT_WS_TOKEN=token, STT_WS_HOST=f"u:{secret}@h", STT_WS_PORT="x"
    )
    text = status_json.render(_build(home, bad))
    assert token not in text and secret not in text


@pytest.mark.parametrize("from_config", [False, True])
@pytest.mark.parametrize(
    ("host", "shown"),
    [
        ("stt.example", "stt.example"),
        ("10.0.0.1", "10.0.0.1"),
        ("[::1]", "[::1]"),
        ("::1", "::1"),
        ("USERX:PWSECRET@stt.example", "stt.example"),
        ("USERX@stt.example", "stt.example"),
        (":PWSECRET@stt.example", "stt.example"),
        ("@stt.example", "stt.example"),
        ("USERX:PWSECRET@[::1]", "[::1]"),
        ("USERX:PW@SECRET@10.0.0.1", "10.0.0.1"),
    ],
)
def test_tcp_host_never_carries_userinfo(home, host, shown, from_config):
    if from_config:
        _config(
            home, f'[stt]\nservice = "websocket"\nws_host = "{host}"\nws_port = 9\n'
        )
        obj = _build(home, _env(home))
    else:
        obj = _build(home, _env(home, **_WS, STT_WS_HOST=host, STT_WS_PORT="9"))
    ep = obj["stt"]["endpoint"]
    assert (ep["kind"], ep["host"], ep["port"]) == ("tcp", shown, 9)
    text = status_json.render(obj)
    for secret in ("USERX", "PWSECRET", "SECRET@"):
        assert secret not in text


# Malformed and well-formed URI shapes; ``shown`` is the whole display_uri.
_URI_SHAPES = [
    ("ws//USERX:PWSECRET@h", "h"),
    ("ws//USERX@h:1/p", "h:1/p"),
    ("ws:/USERX:PWSECRET@h", "h"),
    ("USERX:PWSECRET@h", "h"),
    ("/USERX:PWSECRET@h/p", "h/p"),
    ("ws//USERX:PW?SECRET@h/x?token=QTOKEN", "h/x"),
    ("ws//USERX:PW#SECRET@h", "h"),
    ("ws://USERX:PWSECRET/x@h", "ws://h"),
    ("ws://USERX/x:PWSECRET@h/p", "ws://h/p"),
    ("ws://USERX:PWSECRET@h/x?token=QTOKEN", "ws://h/x"),
    ("ws://USERX:PW@SECRET@[::1]:9/p", "ws://[::1]:9/p"),
    ("ws ://USERX:PWSECRET@h", "h"),
    ("ws://h:1/p", "ws://h:1/p"),
    ("wss://h/x", "wss://h/x"),
    ("wss://[::1]:9/p", "wss://[::1]:9/p"),
    ("wss://[fe80::1%25en0]:9/p", "wss://[fe80::1%25en0]:9/p"),
    ("unix:///tmp/s.sock", "unix:///tmp/s.sock"),
    ("/tmp/s.sock", "/tmp/s.sock"),
]


@pytest.mark.parametrize("from_config", [False, True])
@pytest.mark.parametrize(("uri", "shown"), _URI_SHAPES)
def test_uri_endpoint_never_carries_userinfo(home, uri, shown, from_config):
    if from_config:
        _config(home, f"[stt]\nservice = \"websocket\"\nws_uri = '{uri}'\n")
        obj = _build(home, _env(home))
    else:
        obj = _build(home, _env(home, **_WS, STT_WS_URI=uri))
    ep = obj["stt"]["endpoint"]
    assert (ep["kind"], ep["display_uri"]) == ("uri", shown)
    assert ep["source"].startswith("config:" if from_config else "env:STT_WS_URI")
    text = status_json.render(obj)
    for secret in ("USERX", "PWSECRET", "SECRET", "QTOKEN"):
        assert secret not in text


def test_display_uri_drops_userinfo_across_the_shape_space():
    prefixes = ["", "ws://", "ws//", "ws:/", "ws:", "//", "/", "ws:///", "x/"]
    prefixes += ["ws/", "w s://", "ws ://", "wss:\\\\", "WS+x.y://"]
    users = ["u:SECRET", "SECRET", "u:SE/CRET", "u:SE?CRET", "u:SE#CRET"]
    users += ["u/x:SECRET", "u:SECRET@x", "u:SE:CRET", "u:SE%40CRET", "u:SE CRET"]
    users += ["u:SE[CRET", "u:SE]CRET", "u:SE?a#CRET", "u:SE/?#CRET"]
    hosts = ["h", "h:1/p", "[::1]:9/p", "h/x?token=T", "h/a@b", "h:bad/?q=1", "h#f"]
    leaked = [
        (uri, shown)
        for prefix in prefixes
        for user in users
        for host in hosts
        for uri in [f"{prefix}{user}@{host}"]
        for shown in [status_json._display_uri(uri)]
        if "SE" in shown or "CRET" in shown
    ]
    assert leaked == []


def test_display_uri_keeps_uris_without_userinfo_byte_identical():
    for uri in ("ws://h:1/p", "wss://h/x", "wss://[::1]:9/p", "/tmp/a.sock"):
        assert status_json._display_uri(uri) == uri


def test_legacy_socket_present_reflects_filesystem(home):
    assert _build(home)["stt"]["legacy_socket_present"] is False
    import socket

    sock_path = home / "Library" / "Caches" / "pipecat-stt" / "stt.sock"
    sock_path.parent.mkdir(parents=True)
    s = socket.socket(socket.AF_UNIX)
    try:
        # AF_UNIX paths are short; bind through a relative chdir.
        cwd = os.getcwd()
        os.chdir(sock_path.parent)
        try:
            s.bind("stt.sock")
        finally:
            os.chdir(cwd)
        assert _build(home)["stt"]["legacy_socket_present"] is True
        ep = _endpoint(home)
        assert (ep["kind"], ep["path"]) == ("uds", str(sock_path))
        assert ep["source"] == "default:legacy-socket"
    finally:
        s.close()


def test_endpoint_default_socket_source_names_its_env_var(home):
    ep = _endpoint(home, STT_WS_DEFAULT_SOCKET=str(home / "d.sock"))
    assert (ep["kind"], ep["path"]) == ("uds", str(home / "d.sock"))
    assert ep["source"] == "env:STT_WS_DEFAULT_SOCKET"


def test_every_endpoint_origin_has_a_source_rule():
    from onoats.stt import endpoint

    handled = set(status_json._DEFAULT_ORIGIN_SOURCES) | {endpoint.ORIGIN_EXPLICIT}
    assert handled == set(endpoint.ORIGINS)
    assert len(endpoint.ORIGINS) == len(set(endpoint.ORIGINS))


def test_unknown_endpoint_origin_is_unresolved_not_default(home, monkeypatch):
    from onoats.stt import endpoint

    monkeypatch.setattr(
        endpoint,
        "select_endpoint",
        lambda env, **kw: endpoint.EndpointSelection(None, "h", 1, None, "new-kind"),
    )
    ep = _endpoint(home)
    assert ep["kind"] == "unresolved"
    assert ep["source"] is None
    assert ep["reason"] == "unknown endpoint origin: new-kind"


# ---------------------------------------------------------------------------
# config_path / category_set
# ---------------------------------------------------------------------------


def test_config_path_agree_and_sources(home):
    obj = _build(home)
    cp = obj["config_path"]
    assert cp["app"] == {
        "value": str(home / ".config" / "onoats" / "config.toml"),
        "source": "app-default",
    }
    assert cp["agree"] is True
    other = _build(home, _env(home, XDG_CONFIG_HOME=str(home / "xdg")))["config_path"]
    assert other["recorder"]["source"] == "env:XDG_CONFIG_HOME"
    assert other["agree"] is False


def test_relative_or_dotdot_xdg_config_home_is_reported_normalised(home, monkeypatch):
    cfg = home / "cfg" / "onoats" / "config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('[stt]\nservice = "whisper"\n', encoding="utf-8")
    monkeypatch.chdir(home)
    for raw in ("cfg", "cfg/../cfg/", str(home / "x" / ".." / "cfg")):
        obj = _build(home, _env(home, XDG_CONFIG_HOME=raw))
        assert obj["config_path"]["recorder"]["value"] == str(cfg)
        assert obj["stt"]["service"]["source"] == f"config:{cfg}[stt.service]"
        assert not [e for e in obj["errors"] if e["where"] == "config"]


def test_non_utf8_config_is_an_error_inside_the_json_not_a_crash(home):
    path = _config(home, "")
    path.write_bytes(b'[stt]\nservice = "\xff\xfe"\n')
    obj = _build(home, _env(home, XDG_CONFIG_HOME=str(home / ".config")))
    assert any(e["where"] == "config" for e in obj["errors"])
    assert obj["stt"]["service"] == {"value": "whisper", "source": "default"}


def test_fifo_config_does_not_hang_the_report(home):
    path = home / ".config" / "onoats" / "config.toml"
    path.parent.mkdir(parents=True)
    os.mkfifo(path)
    obj = _build(home, _env(home, XDG_CONFIG_HOME=str(home / ".config")))
    assert any(e["where"] == "config" for e in obj["errors"])


def test_fifo_status_file_does_not_hang_the_report(home, tmp_path):
    import threading

    data = tmp_path / "data"
    fifo = status.status_path(data)
    fifo.parent.mkdir(parents=True)
    os.mkfifo(fifo)
    result: list = []
    worker = threading.Thread(
        target=lambda: result.append(
            status_json.build_status(
                pre_apply_env=_env(home, ONOATS_DATA_DIR=str(data)),
                liveness=cli._identity_checked_liveness,
            )
        ),
        daemon=True,
    )
    worker.start()
    worker.join(timeout=5)
    hung = worker.is_alive()
    if hung:
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        worker.join(timeout=5)
    assert not hung, "status --json blocked on a FIFO status file"
    obj = result[0]
    assert obj["recorder"]["running"] is False
    assert obj["warnings"] == {"branches": {}, "unparsed": None}


def test_category_set_comes_from_recorder_file(home):
    cfg = _config(home, '[categories]\nset = ["b", "a"]\n')
    cs = _build(home)["category_set"]
    assert cs["value"] == ["a", "b", "uncategorized"]
    assert cs["source"] == f"config:{cfg}[categories.set]"


# ---------------------------------------------------------------------------
# newest_session_file
# ---------------------------------------------------------------------------


def _sessions(data: Path, sub: str = "pending") -> Path:
    d = data / "sessions" / sub
    d.mkdir(parents=True, exist_ok=True)
    return d


def test_newest_session_empty_queue(tmp_path):
    out = status_json._newest_session_file(tmp_path)
    assert out == {"value": None, "reason": "empty queue"}
    _sessions(tmp_path)
    assert status_json._newest_session_file(tmp_path)["reason"] == "empty queue"


def test_newest_session_picks_newest_across_queue_dirs(tmp_path):
    old = _sessions(tmp_path, "done") / "session_old.jsonl"
    new = _sessions(tmp_path, "failed") / "session_new.jsonl"
    old.write_text("{}")
    new.write_text("{}")
    os.utime(old, (1_000_000, 1_000_000))
    os.utime(new, (2_000_000, 2_000_000))
    out = status_json._newest_session_file(tmp_path)
    assert out["reason"] is None
    assert out["value"]["path"] == str(new)
    assert out["value"]["mtime"] == status_json.timestamp(2_000_000)
    assert out["value"]["truncated"] is False


def test_newest_session_excludes_active_and_ignores_other_names(tmp_path):
    active = tmp_path / ".active"
    active.mkdir()
    (active / "session_live.jsonl").write_text("{}")
    pending = _sessions(tmp_path)
    (pending / "notes.txt").write_text("x")
    (pending / "session_x.tmp").write_text("x")
    (pending / "other_1.jsonl").write_text("x")
    (pending / "session_dir.jsonl").mkdir()
    assert status_json._newest_session_file(tmp_path)["value"] is None
    (pending / "session_ok.jsonl").write_text("{}")
    out = status_json._newest_session_file(tmp_path)
    assert out["value"]["path"] == str(pending / "session_ok.jsonl")


def test_newest_session_symlink_is_not_followed(tmp_path):
    pending = _sessions(tmp_path)
    target = tmp_path / "elsewhere.jsonl"
    target.write_text("{}")
    (pending / "session_link.jsonl").symlink_to(target)
    assert status_json._newest_session_file(tmp_path)["value"] is None


def test_newest_session_truncation_bound(tmp_path, monkeypatch):
    monkeypatch.setattr(status_json, "MAX_SESSION_SCAN_ENTRIES", 3)
    pending = _sessions(tmp_path)
    for i in range(6):
        (pending / f"session_{i}.jsonl").write_text("{}")
    out = status_json._newest_session_file(tmp_path)
    assert out["value"]["truncated"] is True


def test_newest_session_truncated_before_any_session_file(tmp_path, monkeypatch):
    monkeypatch.setattr(status_json, "MAX_SESSION_SCAN_ENTRIES", 0)
    pending = _sessions(tmp_path)
    (pending / "session_late.jsonl").write_text("{}")
    out = status_json._newest_session_file(tmp_path)
    assert out["value"] is None
    assert out["reason"] == "scan truncated before any session file"


def test_newest_session_scan_error_is_reported_not_raised(tmp_path, monkeypatch):
    _sessions(tmp_path)

    def boom(_path):
        raise PermissionError("denied")

    monkeypatch.setattr(status_json.os, "scandir", boom)
    out = status_json._newest_session_file(tmp_path)
    assert out["value"] is None
    assert out["reason"].startswith("scan error:")


def test_build_status_survives_scan_helper_crash(home, monkeypatch):
    def boom(_d):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(status_json, "_newest_session_file", boom)
    obj = _build(home)
    assert obj["newest_session_file"]["value"] is None
    assert obj["newest_session_file"]["reason"].startswith("scan error:")


# ---------------------------------------------------------------------------
# warnings
# ---------------------------------------------------------------------------


def _warnings(home, warning):
    live = status.Liveness(alive=True, pid=1, status=_record(warning=warning))
    return _build(home, liveness=lambda d: live)["warnings"]


def test_warnings_empty_when_no_record_or_warning(home):
    assert _build(home)["warnings"] == {"branches": {}, "unparsed": None}
    assert _warnings(home, None) == {"branches": {}, "unparsed": None}


def test_warnings_known_and_unknown_branch_keys(home):
    w = _warnings(home, "mic: silent; weird: odd")
    assert w["branches"]["mic"] == {
        "message": "silent",
        "warning_at": None,
        "known": True,
    }
    assert w["branches"]["weird"]["known"] is False
    assert w["unparsed"] is None


def test_warnings_unparsed_free_form_note(home):
    w = _warnings(home, "waiting for the permission prompt")
    assert w["branches"] == {}
    assert w["unparsed"] == "waiting for the permission prompt"


def test_warnings_unparsed_alongside_branches(home):
    w = _warnings(home, "mic: silent; free note")
    assert list(w["branches"]) == ["mic"]
    assert w["unparsed"] == "free note"


def test_stt_system_is_distinct_from_system(home):
    w = _warnings(home, "stt-system: down; system: zeros")
    assert w["branches"]["stt-system"]["message"] == "down"
    assert w["branches"]["system"]["message"] == "zeros"
    assert w["branches"]["stt-system"]["known"] is True
    assert w["branches"]["system"]["known"] is True
    unknown = _warnings(home, "system-stt: x")
    assert unknown["branches"]["system-stt"]["known"] is False


def test_warning_branch_keys_equal_real_producers():
    produced = set(status.CAPTURE_WARNING_BRANCHES) | {
        status.stt_branch(None),
        status.stt_branch("mic"),
        status.stt_branch("system"),
    }
    assert set(status_json.WARNING_BRANCH_KEYS) == produced
    assert len(status_json.WARNING_BRANCH_KEYS) == len(produced)
    assert status.stt_branch("system") != "system"


def test_capture_warning_branches_are_the_capturer_chunker_labels():
    sources = Path(cli.__file__).resolve().parents[2] / "native" / "onoats-capturer"
    labels = set()
    for name in ("MicCapture.swift", "SystemCapture.swift"):
        text = (sources / "Sources" / name).read_text(encoding="utf-8")
        labels |= set(re.findall(r'FrameChunker\(\s*label:\s*"([^"]+)"', text))
    assert labels == set(status.CAPTURE_WARNING_BRANCHES)


@pytest.mark.parametrize("event", ["zero-run-warning", "zero-run-clear"])
def test_supervisor_admits_exactly_the_capture_warning_branches(tmp_path, event):
    """Drive the real stderr reader: only the owned branch keys reach the status."""
    import asyncio
    import logging

    candidates = (
        *status.CAPTURE_WARNING_BRANCHES,
        *(k for k in status_json.WARNING_BRANCH_KEYS if k.startswith("stt")),
        "bogus",
        "?",
    )
    admitted = set()
    for branch in candidates:
        data_dir = tmp_path / f"d-{branch}"
        data_dir.mkdir()
        status.write_running(data_dir, pid=1, audio_source="socket", stt_label="x")
        if event == "zero-run-clear":
            status.set_warning_branch(data_dir, branch, "seeded")

        async def drain(data_dir=data_dir, branch=branch):
            reader = asyncio.StreamReader()
            reader.feed_data(f"ONOATS-EVENT {event} branch={branch} hint=h\n".encode())
            reader.feed_eof()
            await cli._drain_capturer_stderr(
                reader, data_dir, logging.getLogger("test")
            )

        asyncio.run(drain())
        record = status.read_status(data_dir)
        assert record is not None
        branches = status.parse_warning_branches(record.warning)
        if (event == "zero-run-warning") == (branch in branches):
            admitted.add(branch)
    assert admitted == set(status.CAPTURE_WARNING_BRANCHES)
    assert admitted <= set(status_json.WARNING_BRANCH_KEYS)


def test_parse_warning_branches_public_matches_private_and_unparsed_is_remainder():
    cases = [
        None,
        "",
        "mic: a",
        "mic: a; system: b",
        "note only",
        "mic: a; note; stt: c",
        "a: b: c; ; x",
    ]
    for w in cases:
        assert status.parse_warning_branches(w) == status._parse_warning_branches(w)
    assert status.unparsed_warning_text(None) is None
    assert status.unparsed_warning_text("mic: a") is None
    assert status.unparsed_warning_text("mic: a; note; other") == "note; other"
    assert status.unparsed_warning_text("just a note") == "just a note"


def test_warning_at_and_stopped_at_are_null_without_stamps(home):
    w = _warnings(home, "mic: x; stt: y")
    assert all(b["warning_at"] is None for b in w["branches"].values())
    assert _build(home)["recorder"]["stopped_at"] is None


def test_warning_at_and_stopped_at_are_reported_as_timestamps(home):
    record = _record(
        warning="mic: x; stt: y",
        warning_at={"mic": 1_700_000_000.5},
        stopped_at=1_700_000_100.0,
        running=False,
    )
    live = status.Liveness(alive=False, pid=None, status=record)
    obj = _build(home, liveness=lambda d: live)
    branches = obj["warnings"]["branches"]
    assert branches["mic"]["warning_at"] == {
        "iso": "2023-11-14T22:13:20.500000Z",
        "epoch": 1_700_000_000.5,
    }
    assert branches["stt"]["warning_at"] is None  # a branch with no stamp
    assert obj["recorder"]["stopped_at"] == {
        "iso": "2023-11-14T22:15:00Z",
        "epoch": 1_700_000_100.0,
    }
    # A stamp for a branch no longer in the warning text is not reported.
    gone = _record(warning="mic: x", warning_at={"system": 5.0})
    live = status.Liveness(alive=True, pid=1, status=gone)
    assert "system" not in _build(home, liveness=lambda d: live)["warnings"]["branches"]


# Every place warning text reaches the output x every secret shape: userinfo
# with a scheme, scheme-less leading userinfo, a query token, both together.
_WARNING_SECRETS = {
    "userinfo": ("wss://u:SECRETPW@h/x", "wss://h/x"),
    "bare-userinfo": ("u:SECRETPW@h/x", "h/x"),
    "query": ("wss://h/x?token=SECRETTOK", "wss://h/x"),
    "both": ("wss://u:SECRETPW@h/x?token=SECRETTOK", "wss://h/x"),
}


@pytest.mark.parametrize("shape", list(_WARNING_SECRETS))
@pytest.mark.parametrize("where", ["branch-head", "branch-tail", "unparsed"])
def test_warning_text_is_redacted_everywhere_it_is_reported(home, shape, where):
    secret, shown = _WARNING_SECRETS[shape]
    if where == "branch-head":
        w = _warnings(home, f"stt: {secret}")
        got = w["branches"]["stt"]["message"]
        assert got == shown
    elif where == "branch-tail":
        w = _warnings(home, f"mic: reconnect to {secret} failed")
        got = w["branches"]["mic"]["message"]
        if shape != "bare-userinfo":  # only a leading scheme-less token is userinfo
            assert got == f"reconnect to {shown} failed"
    else:
        w = _warnings(home, f"mic: ok; {secret} unreachable")
        got = w["unparsed"]
        assert got == f"{shown} unreachable"
    text = json.dumps(w)
    assert "SECRETTOK" not in text
    if where != "branch-tail" or shape != "bare-userinfo":
        assert "SECRETPW" not in text


def test_plain_warning_text_is_unchanged_by_redaction(home):
    w = _warnings(home, "mic: silent for 30s; stt: down?; waiting for the prompt")
    assert w["branches"]["mic"]["message"] == "silent for 30s"
    assert w["branches"]["stt"]["message"] == "down?"
    assert w["unparsed"] == "waiting for the prompt"


_TOKEN = "TOKEN-SENTINEL-5150"


def _token_warnings(home, warning, token=_TOKEN):
    live = status.Liveness(alive=True, pid=1, status=_record(warning=warning))
    env = _env(home, STT_WS_TOKEN=token)
    return _build(home, env, liveness=lambda d: live)


# Every place warning text reaches the output x every way the bare token can sit
# in it. ``shown`` is what the field reads; ``None`` = not asserted.
@pytest.mark.parametrize(
    ("warning", "field", "shown"),
    [
        (f"stt: credential {_TOKEN}", ("stt", "message"), "credential [redacted]"),
        (f"stt: {_TOKEN}", ("stt", "message"), "[redacted]"),
        (f"mic: a {_TOKEN}{_TOKEN} b", ("mic", "message"), "a [redacted][redacted] b"),
        (f"stt: ws://h/x?t={_TOKEN}", ("stt", "message"), "ws://h/x"),
        (f"stt: u:{_TOKEN}@h/x", ("stt", "message"), "h/x"),
        (f"mic: ok; sent {_TOKEN}", ("unparsed",), "sent [redacted]"),
        (f"note {_TOKEN} here", ("unparsed",), "note [redacted] here"),
        (f"mic: ok; stt: {_TOKEN}; x {_TOKEN}", ("stt", "message"), "[redacted]"),
    ],
)
def test_bare_stt_ws_token_is_masked_in_every_warning_field(
    home, warning, field, shown
):
    obj = _token_warnings(home, warning)
    w = obj["warnings"]
    got = w["unparsed"] if field == ("unparsed",) else w["branches"][field[0]][field[1]]
    assert got == shown
    assert _TOKEN not in status_json.render(obj)


def test_token_mask_strips_the_env_value_and_skips_very_short_tokens(home):
    obj = _token_warnings(home, f"stt: got {_TOKEN}", token=f"  {_TOKEN}\n")
    assert obj["warnings"]["branches"]["stt"]["message"] == "got [redacted]"
    short = _token_warnings(home, "stt: the abc of it", token="abc")
    assert short["warnings"]["branches"]["stt"]["message"] == "the abc of it"
    none = _token_warnings(home, "stt: plain", token="")
    assert none["warnings"]["branches"]["stt"]["message"] == "plain"


def test_bare_stt_ws_token_is_masked_in_error_reasons(home):
    def boom(data_dir):
        raise RuntimeError(f"pid file said {_TOKEN}")

    obj = _build(home, _env(home, STT_WS_TOKEN=_TOKEN), liveness=boom)
    assert {"where": "recorder", "reason": "pid file said [redacted]"} in obj["errors"]
    assert _TOKEN not in status_json.render(obj)


# Socket values that carry a misplaced URI or ``user:pass@``, from every input
# that can name the uds path; ``shown`` is relative to the cwd.
_SOCKET_SECRET_SHAPES = [
    ("ws://alice:PWSECRET@h:1/", "ws:/h:1"),
    ("wss://alice:PWSECRET@h/s.sock?token=QTOKEN", "wss:/h/s.sock"),
    ("alice:PWSECRET@h:1", "h:1"),
    ("run/alice:PWSECRET@h.sock", "h.sock"),
    ("unix://alice@h/s.sock", "unix:/h/s.sock"),
]


@pytest.mark.parametrize("slot", ["STT_WS_SOCKET", "STT_WS_DEFAULT_SOCKET", "config"])
@pytest.mark.parametrize(("raw", "shown"), _SOCKET_SECRET_SHAPES)
def test_uds_path_never_carries_userinfo(home, monkeypatch, slot, raw, shown):
    monkeypatch.chdir(home)
    if slot == "config":
        _config(home, f"[stt]\nservice = \"websocket\"\nws_socket = '{raw}'\n")
        obj = _build(home, _env(home))
    else:
        obj = _build(home, _env(home, **_WS, **{slot: raw}))
    ep = obj["stt"]["endpoint"]
    assert (ep["kind"], ep["path"]) == ("uds", str(home / shown))
    text = status_json.render(obj)
    for secret in ("alice", "PWSECRET", "QTOKEN"):
        assert secret not in text


@pytest.mark.parametrize(
    "raw",
    [
        "s.sock",
        "run/a@b/s.sock",
        "run/a:b/c@d.sock",
        "run/x:y/s.sock",
        "run/user@host.sock",
        "run/q?x#y.sock",
    ],
)
def test_ordinary_uds_paths_are_reported_unchanged(home, monkeypatch, raw):
    monkeypatch.chdir(home)
    ep = _endpoint(home, STT_WS_SOCKET=raw)
    assert (ep["kind"], ep["path"]) == ("uds", os.path.abspath(raw))


@pytest.mark.parametrize(
    "port", ["alice:PWSECRET@h", "PWSECRET", "9x", "ws://u:PWSECRET@h"]
)
@pytest.mark.parametrize("from_config", [False, True])
def test_invalid_port_reason_is_fixed_and_never_quotes_the_value(
    home, port, from_config
):
    if from_config:
        _config(
            home,
            f"[stt]\nservice = \"websocket\"\nws_host = 'h'\nws_port = '{port}'\n",
        )
        obj = _build(home, _env(home))
    else:
        obj = _build(home, _env(home, **_WS, STT_WS_HOST="h", STT_WS_PORT=port))
    ep = obj["stt"]["endpoint"]
    assert (ep["kind"], ep["reason"]) == ("unresolved", "invalid STT_WS_PORT")
    assert "PWSECRET" not in status_json.render(obj)


def test_nul_after_tilde_user_in_ws_socket_is_an_endpoint_error(home):
    _config(home, '[stt]\nservice = "websocket"\nws_socket = "~a\\u0000b/s.sock"\n')
    obj = _build(home, _env(home))
    ep = obj["stt"]["endpoint"]
    assert ep["kind"] == "unresolved"
    assert "null" in ep["reason"]
    assert obj["stt"]["service"]["value"] == "websocket"
    assert not any(e["where"] == "status_json" for e in obj["errors"])


def test_nul_after_tilde_user_in_app_data_dir_is_a_data_root_app_error(home):
    _config(home, "[storage]\ndata_dir = ~a\x00b/d\n")
    obj = _build(home)
    assert obj["data_root"]["app"] == {
        "value": str(home / ".local" / "share" / "onoats"),
        "source": "app-default",
    }
    reasons = [e["reason"] for e in obj["errors"] if e["where"] == "data_root.app"]
    assert len(reasons) == 1 and reasons[0].startswith("invalid [storage].data_dir:")


# ---------------------------------------------------------------------------
# Totality: malformed inputs still yield one JSON object, never a traceback
# ---------------------------------------------------------------------------


def test_nul_in_configured_data_dir_is_json_not_a_traceback(home, capsys, monkeypatch):
    _config(home, '[storage]\ndata_dir = "/tmp/a\\u0000b"\n')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    rc = cli.main(["status", "--json"])
    assert rc == 0
    obj = json.loads(capsys.readouterr().out)
    assert obj["data_root"]["cli"]["value"] == "/tmp/a\x00b"
    assert obj["status_file"]["mtime"] is None
    assert obj["warnings"] == {"branches": {}, "unparsed": None}


def test_deeply_nested_config_is_json_not_a_traceback(home, capsys, monkeypatch):
    _config(home, "a = " + "[" * 5000 + "]" * 5000 + "\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("ONOATS_DATA_DIR", str(home / "data"))
    rc = cli.main(["status", "--json"])
    assert rc == 0
    obj = json.loads(capsys.readouterr().out)
    assert any(e["where"] == "config" for e in obj["errors"])


def _required_contract_paths(obj) -> set[str]:
    """The contract's presence rule: every non-dynamic key, except the children of an
    ``object|null`` key whose value is null."""

    def value_at(key):
        cur = obj
        for part in key.split("."):
            cur = cur[part]
        return cur

    null_parents = [
        k
        for k, t in status_json.CONTRACT_KEYS.items()
        if t == "object|null" and value_at(k) is None
    ]
    return {
        k
        for k in status_json.CONTRACT_KEYS
        if "*" not in k and not any(k.startswith(p + ".") for p in null_parents)
    }


@pytest.mark.parametrize("doc", ["empty", "populated", "failure"])
def test_documents_carry_exactly_the_keys_the_presence_rule_requires(home, doc):
    if doc == "failure":
        obj = status_json.failure_status(RuntimeError("boom"))
    elif doc == "populated":
        data = home / "data"
        (data / "sessions" / "pending").mkdir(parents=True)
        (data / "sessions" / "pending" / "session_1.jsonl").write_text("{}")
        obj = _build(home, _env(home, ONOATS_DATA_DIR=str(data)))
        assert obj["newest_session_file"]["value"] is not None
    else:
        obj = _build(home)
        assert obj["newest_session_file"]["value"] is None
    present = {p for p in _flatten(obj) if "*" not in p}
    assert present == _required_contract_paths(obj)


def test_failure_status_carries_exactly_the_contract_keys():
    obj = status_json.failure_status(RuntimeError("boom"))
    paths = _flatten(obj)
    expected = _required_contract_paths(obj) | {"errors.*.where", "errors.*.reason"}
    assert paths == expected
    assert obj["schema_version"] == status_json.SCHEMA_VERSION
    assert obj["errors"] == [{"where": "status_json", "reason": "boom"}]
    assert obj["warnings"] == {"branches": {}, "unparsed": None}
    assert obj["newest_session_file"] == {"value": None, "reason": None}


def test_a_raising_build_still_prints_one_json_object(home, capsys, monkeypatch):
    def boom(**_kw):
        raise RuntimeError("failed at wss://u:SECRETPW@h/x?token=SECRETTOK")

    monkeypatch.setattr(status_json, "build_status", boom)
    rc = cli.main(["status", "--json"])
    out = capsys.readouterr().out
    assert rc == 0
    obj = json.loads(out)
    assert obj["errors"] == [{"where": "status_json", "reason": "failed at wss://h/x"}]
    assert "SECRET" not in out


def test_deleted_working_directory_still_prints_one_json_object(
    home, tmp_path, capsys, monkeypatch
):
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    rc = cli.main(["status", "--json", "--data-dir", "relative"])
    assert rc == 0
    obj = json.loads(capsys.readouterr().out)
    assert [e["where"] for e in obj["errors"]] == ["status_json"]


# ---------------------------------------------------------------------------
# onoats.version / commit_id
# ---------------------------------------------------------------------------


class _FakeDist:
    version = "9.9.9"

    def __init__(self, direct_url):
        self._direct_url = direct_url

    def read_text(self, name):
        assert name == "direct_url.json"
        return self._direct_url


def _patch_dist(monkeypatch, dist):
    from importlib import metadata

    monkeypatch.setattr(metadata, "distribution", lambda name: dist)


def test_commit_id_null_for_non_vcs_install(monkeypatch):
    for raw in (
        None,
        "",
        json.dumps({"url": "file:///x", "dir_info": {"editable": True}}),
        "not json",
        json.dumps([1]),
        json.dumps({"vcs_info": {"vcs": "git"}}),
    ):
        _patch_dist(monkeypatch, _FakeDist(raw))
        assert status_json._install_info() == ("9.9.9", None)


def test_commit_id_from_vcs_direct_url(monkeypatch):
    raw = json.dumps(
        {"url": "https://x/y.git", "vcs_info": {"vcs": "git", "commit_id": "abc123"}}
    )
    _patch_dist(monkeypatch, _FakeDist(raw))
    assert status_json._install_info() == ("9.9.9", "abc123")


def test_install_info_when_distribution_missing(monkeypatch):
    from importlib import metadata

    def missing(name):
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, "distribution", missing)
    assert status_json._install_info() == ("unknown", None)


def test_onoats_block_has_version_and_commit_key(home):
    block = _build(home)["onoats"]
    assert set(block) == {"version", "commit_id"}
    assert isinstance(block["version"], str) and block["version"]


# ---------------------------------------------------------------------------
# view / app_view
# ---------------------------------------------------------------------------


def test_view_without_app_view(home):
    view = _build(home)["view"]
    assert view["app_view"] is False
    assert view["launchctl"] == "not-requested"
    assert view["env_keys"] == [] and view["shadowed"] == []


def test_app_cli_path_without_app_view_uses_read_app_cli_path(home, monkeypatch):
    calls = []

    def fake(caller_env=None, **kw):
        calls.append(dict(caller_env))
        return effective.Resolved("/custom/onoats", "defaults:d[cliPath]"), None

    monkeypatch.setattr(status_json._app_view, "read_app_cli_path", fake)
    monkeypatch.setattr(
        status_json._app_view,
        "probe_app_view",
        lambda *a, **k: pytest.fail("probe must not run without --app-view"),
    )
    obj = _build(home)
    assert obj["view"]["app_cli_path"] == {
        "value": "/custom/onoats",
        "source": "defaults:d[cliPath]",
    }
    assert calls and calls[0]["HOME"] == str(home)


@pytest.mark.parametrize(
    ("platform", "result", "is_error"),
    [
        ("linux", None, False),
        ("darwin", "unset", False),
        ("darwin", "empty", False),
        ("darwin", "value", False),
        # The default runner with no `defaults` binary: a skip, not an error.
        ("darwin", "missing", False),
        ("darwin", "timeout", True),
        ("darwin", "spawn-failed", True),
        ("darwin", "too-long", True),
    ],
)
def test_app_cli_path_note_from_the_real_reader_is_classified(
    home, tmp_path, monkeypatch, platform, result, is_error
):
    from onoats import app_view

    results = {
        "unset": app_view.RunResult(1, ""),
        "empty": app_view.RunResult(0, "\n"),
        "value": app_view.RunResult(0, "/opt/onoats\n"),
        "timeout": app_view.RunResult(None, timed_out=True, error="timeout"),
        "spawn-failed": app_view.RunResult(None, error="spawn-failed:OSError"),
        "too-long": app_view.RunResult(0, "/" + "x" * app_view.MAX_VALUE_CHARS + "\n"),
    }
    if result == "missing":
        reader = {"runner": None, "defaults_path": str(tmp_path / "no-defaults")}
    else:
        reader = {"runner": lambda argv, env, timeout: results[result]}
    real = _real_read_app_cli_path(
        {"HOME": str(home)}, home=str(home), platform=platform, **reader
    )
    if result == "missing":
        assert real[1] == app_view.CLI_PATH_NOTE_MISSING
    monkeypatch.setattr(
        status_json._app_view, "read_app_cli_path", lambda *a, **k: real
    )
    errs = [e for e in _build(home)["errors"] if e["where"] == "view.app_cli_path"]
    assert errs == (
        [{"where": "view.app_cli_path", "reason": real[1]}] if is_error else []
    )


def test_app_cli_path_failure_note_is_an_error(home, monkeypatch):
    monkeypatch.setattr(
        status_json._app_view,
        "read_app_cli_path",
        lambda caller_env=None, **kw: (
            effective.Resolved("/d", "app-default"),
            "defaults timed out",
        ),
    )
    errs = _build(home)["errors"]
    assert {"where": "view.app_cli_path", "reason": "defaults timed out"} in errs


@pytest.mark.parametrize(
    "launchctl",
    [
        "ok",
        "skipped:not-macos",
        "skipped:launchctl-missing",
        "skipped:partial:A,deadline",
    ],
)
def test_app_view_launchctl_vocabulary_and_shadowed(home, monkeypatch, launchctl):
    probe = _probe(
        home,
        launchctl=launchctl,
        shadowed=("AUDIO_SOURCE", "ONOATS_DATA_DIR"),
        env_keys=("AUDIO_SOURCE", "HOME", "ONOATS_DATA_DIR"),
    )
    monkeypatch.setattr(status_json._app_view, "probe_app_view", lambda *a, **k: probe)
    view = _build(home, app_view=True)["view"]
    assert view["app_view"] is True
    assert view["launchctl"] == launchctl
    assert view["shadowed"] == ["AUDIO_SOURCE", "ONOATS_DATA_DIR"]
    assert view["env_keys"] == ["AUDIO_SOURCE", "HOME", "ONOATS_DATA_DIR"]
    assert view["app_cli_path"] == {
        "value": "/app/onoats",
        "source": "defaults:net.varunsingh.onoats[cliPath]",
    }


def test_app_view_resolves_recorder_values_over_probe_env(home, monkeypatch):
    probe = _probe(home, env={"HOME": str(home), "STT_SERVICE": "websocket"})
    monkeypatch.setattr(status_json._app_view, "probe_app_view", lambda *a, **k: probe)
    obj = _build(home, _env(home, STT_SERVICE="whisper"), app_view=True)
    assert obj["stt"]["service"]["value"] == "websocket"
    obj = _build(home, _env(home, STT_SERVICE="websocket"))
    assert obj["stt"]["service"]["value"] == "websocket"


def test_app_view_attributes_launchctl_supplied_values_to_launchctl(home, monkeypatch):
    xdg = home / "xdg"
    config = xdg / "onoats" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[storage]\ndata_dir = "/from-app-config"\n', encoding="utf-8")
    probe = _probe(
        home,
        env={
            "HOME": str(home),
            "STT_SERVICE": "websocket",
            "STT_WS_HOST": "h",
            "STT_WS_PORT": "9",
            "ONOATS_CATEGORIES": "a,b",
            "XDG_CONFIG_HOME": str(xdg),
        },
        sources={
            "HOME": "caller",
            "STT_SERVICE": "launchctl",
            "STT_WS_HOST": "launchctl",
            "STT_WS_PORT": "caller",
            "ONOATS_CATEGORIES": "launchctl",
            "XDG_CONFIG_HOME": "launchctl",
        },
    )
    monkeypatch.setattr(status_json._app_view, "probe_app_view", lambda *a, **k: probe)
    obj = _build(home, app_view=True)
    assert obj["stt"]["service"]["source"] == "launchctl:STT_SERVICE"
    assert obj["category_set"]["source"] == "launchctl:ONOATS_CATEGORIES"
    assert obj["config_path"]["recorder"]["source"] == "launchctl:XDG_CONFIG_HOME"
    assert obj["config_path"]["app"] == obj["config_path"]["recorder"]
    assert obj["config_path"]["agree"] is True
    assert obj["data_root"]["app"]["value"] == "/from-app-config"
    ep = obj["stt"]["endpoint"]
    assert ep["kind"] == "tcp"
    assert ep["source"] == "launchctl:STT_WS_HOST"


def test_launchctl_attribution_leaves_other_sources_alone():
    probe = _probe(Path("/h"), sources={"STT_SERVICE": "launchctl", "HOME": "caller"})
    attribute = status_json._launchctl_attribution(probe)
    assert attribute("env:STT_SERVICE") == "launchctl:STT_SERVICE"
    assert attribute("env:HOME") == "env:HOME"
    assert attribute("env:STT_MODEL") == "env:STT_MODEL"
    assert attribute("config:/c[stt.service]") == "config:/c[stt.service]"
    assert attribute("default") == "default"
    assert status_json._launchctl_attribution(None)("env:STT_SERVICE") == (
        "env:STT_SERVICE"
    )


def test_render_survives_lone_surrogates_in_paths(home):
    obj = _build(home)
    obj["newest_session_file"] = {"value": {"path": "/d/s\udcff.jsonl"}, "reason": None}
    text = status_json.render(obj)
    text.encode("utf-8")  # a strict UTF-8 stdout can write it
    assert (
        json.loads(text)["newest_session_file"]["value"]["path"] == "/d/s\udcff.jsonl"
    )


def test_app_view_env_values_never_printed(home, monkeypatch):
    probe = _probe(
        home,
        env={"HOME": str(home), "STT_WS_TOKEN": "SECRET-VALUE-1"},
        env_keys=("HOME",),
    )
    monkeypatch.setattr(status_json._app_view, "probe_app_view", lambda *a, **k: probe)
    assert "SECRET-VALUE-1" not in status_json.render(_build(home, app_view=True))


# ---------------------------------------------------------------------------
# timestamp
# ---------------------------------------------------------------------------


def test_timestamp_shape():
    ts = status_json.timestamp(1_700_000_000.5)
    assert ts == {"iso": "2023-11-14T22:13:20.500000Z", "epoch": 1_700_000_000.5}
    assert status_json.timestamp(0) == {"iso": "1970-01-01T00:00:00Z", "epoch": 0.0}
    assert status_json.timestamp(None) is None


def test_timestamp_out_of_range_epoch_is_null():
    for bad in (1e30, -1e30, float("inf"), float("nan")):
        assert status_json.timestamp(bad) is None


def test_status_file_mtime_is_timestamp_or_null(home, tmp_path):
    data = tmp_path / "d"
    env = _env(home, ONOATS_DATA_DIR=str(data))
    assert _build(home, env)["status_file"]["mtime"] is None
    path = status.status_path(data)
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    os.utime(path, (1_700_000_000, 1_700_000_000))
    sf = _build(home, env)["status_file"]
    assert sf["path"] == str(path)
    assert sf["mtime"] == status_json.timestamp(1_700_000_000)


def _status_leaf(shape: str, path: Path, tmp_path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if shape == "regular":
        path.write_text("{}")
    elif shape == "at-cap":
        path.write_bytes(b" " * status.STATUS_MAX_BYTES)
    elif shape == "oversized":
        path.write_bytes(b" " * (status.STATUS_MAX_BYTES + 1))
    elif shape == "symlink":
        target = tmp_path / "elsewhere.json"
        target.write_text("{}")
        path.symlink_to(target)
    elif shape == "dangling-symlink":
        path.symlink_to(tmp_path / "missing.json")
    elif shape == "fifo":
        os.mkfifo(path)
    elif shape == "directory":
        path.mkdir()
    if path.exists() or path.is_symlink():
        os.utime(path, (1_700_000_000, 1_700_000_000), follow_symlinks=False)


@pytest.mark.parametrize(
    ("shape", "has_mtime"),
    [
        ("absent", False),
        ("regular", True),
        ("at-cap", True),
        ("oversized", False),
        ("symlink", False),
        ("dangling-symlink", False),
        ("fifo", False),
        ("directory", False),
        ("nul-in-data-dir", False),
    ],
)
def test_status_file_mtime_follows_the_status_reader_acceptance_rule(
    home, tmp_path, shape, has_mtime
):
    data = Path(f"{tmp_path}/d\x00x") if shape == "nul-in-data-dir" else tmp_path / "d"
    path = status.status_path(data)
    if shape != "nul-in-data-dir":
        _status_leaf(shape, path, tmp_path)
    obj = _build(home, _env(home, ONOATS_DATA_DIR=str(data)))
    mtime = obj["status_file"]["mtime"]
    assert (mtime is not None) is has_mtime
    # One rule: an mtime is reported exactly when the status reader opens the file.
    assert (mtime is not None) is (status._read_status_bytes(path) is not None)
    assert (status.status_file_mtime(data) is not None) is has_mtime
    if not has_mtime:
        assert status.read_status(data) is None
    if has_mtime:
        assert mtime == status_json.timestamp(1_700_000_000)


# ---------------------------------------------------------------------------
# read_app_cli_path (app_view)
# ---------------------------------------------------------------------------


def test_read_app_cli_path_default_off_macos(tmp_path):
    from onoats import app_view

    res, note = app_view.read_app_cli_path(
        {"HOME": str(tmp_path)}, home=str(tmp_path), platform="linux"
    )
    assert res == effective.Resolved(
        str(tmp_path / ".local" / "bin" / "onoats"), "app-default"
    )
    assert note == "not-macos"


def test_read_app_cli_path_uses_injected_runner_and_never_spawns(tmp_path):
    from onoats import app_view

    seen = []

    def runner(argv, env, timeout):
        seen.append(argv)
        return app_view.RunResult(0, "/Users/x/bin/onoats\n")

    res, note = app_view.read_app_cli_path(
        {"HOME": str(tmp_path)}, runner=runner, home=str(tmp_path), platform="darwin"
    )
    assert seen and seen[0][0] == app_view.DEFAULTS_PATH
    assert res.value == "/Users/x/bin/onoats"
    assert res.source == "defaults:net.varunsingh.onoats[cliPath]"
    assert note is None


def test_stopped_at_is_not_reported_while_the_recorder_is_alive(home):
    # pid alive but the file is still the previous run's stopped record.
    leftover = _record(running=False, stopped_at=1_700_000_100.0)
    live = status.Liveness(alive=True, pid=7, status=leftover)
    assert _build(home, liveness=lambda d: live)["recorder"]["stopped_at"] is None
