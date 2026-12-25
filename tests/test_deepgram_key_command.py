"""``onoats deepgram-key set | status | remove``.

The key reaches the command on standard input only. These tests pin the exit codes
the menu-bar app maps to screen states (0 saved, 1 failed, 3 a 401, 4 not
checkable), that nothing is written unless the key was accepted or the check was
skipped, that the file is 0600 and keeps its other entries, that the key never
appears in output, and that the check follows the one proxy rule.
"""

from __future__ import annotations

import io
import os
import socket
import stat
import subprocess
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from onoats import cli, deepgram_key

KEY = "sentinel-key-0123456789abcdef"
PROXY_PASSWORD = "proxy-pw-sentinel"


class _Stub:
    """A local HTTP server that answers every GET with one chosen status."""

    def __init__(self, status: int = 200, delay: float = 0.0, location: str = ""):
        self.status = status
        self.delay = delay
        self.location = location
        self.requests: list[tuple[str, dict[str, str]]] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                stub.requests.append((self.path, dict(self.headers)))
                if stub.delay:
                    threading.Event().wait(stub.delay)
                self.send_response(stub.status)
                if stub.location:
                    self.send_header("Location", stub.location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub():
    made: list[_Stub] = []

    def make(**kwargs) -> _Stub:
        s = _Stub(**kwargs)
        made.append(s)
        return s

    yield make
    for s in made:
        s.close()


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """A private config home, no proxy from the environment or macOS, a fast check."""
    home = tmp_path / "config-home"
    home.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    monkeypatch.delenv(deepgram_key.KEY_NAME, raising=False)
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)
    # Python reads the macOS settings when the environment sets no proxy.
    monkeypatch.setattr(
        urllib.request, "getproxies", urllib.request.getproxies_environment
    )
    monkeypatch.setattr(
        urllib.request, "proxy_bypass", urllib.request.proxy_bypass_environment
    )
    monkeypatch.setattr(deepgram_key, "CHECK_TIMEOUT_SEC", 2.0)
    return home


def _secrets(home):
    return home / "onoats" / "secrets.env"


def _run(argv, text=KEY + "\n"):
    return deepgram_key.main(argv, stdin=io.StringIO(text))


def _point_at(monkeypatch, stub):
    monkeypatch.setattr(deepgram_key, "CHECK_URL", stub.url + "/v1/projects")


def _config_secrets(home) -> str:
    path = _secrets(home)
    return path.read_text() if path.exists() else ""


def test_an_accepted_key_is_saved_with_mode_0600(monkeypatch, stub, _isolated, capsys):
    s = stub(status=200)
    _point_at(monkeypatch, s)
    assert _run(["set"]) == 0
    out = capsys.readouterr()
    assert out.out.strip() == "saved"
    path = _secrets(_isolated)
    assert KEY in path.read_text()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # The one request carried the key as Deepgram's Token scheme, on a read-only GET.
    assert [p for p, _ in s.requests] == ["/v1/projects"]
    assert s.requests[0][1]["Authorization"] == f"Token {KEY}"
    assert KEY not in out.out + out.err


def test_a_401_is_a_rejection_and_nothing_is_written(
    monkeypatch, stub, _isolated, capsys
):
    _point_at(monkeypatch, stub(status=401))
    assert _run(["set"]) == deepgram_key.EXIT_REJECTED == 3
    out = capsys.readouterr()
    assert "rejected" in out.err and "Nothing was saved" in out.err
    assert not _secrets(_isolated).exists()
    assert KEY not in out.out + out.err


@pytest.mark.parametrize("status", [402, 403, 429, 500, 503])
def test_every_other_answer_is_not_checkable_and_nothing_is_written(
    monkeypatch, stub, _isolated, capsys, status
):
    _point_at(monkeypatch, stub(status=status))
    assert _run(["set"]) == deepgram_key.EXIT_UNCHECKED == 4
    out = capsys.readouterr()
    assert f"HTTP {status}" in out.err and "--skip-check" in out.err
    assert not _secrets(_isolated).exists()
    assert KEY not in out.out + out.err


def test_a_redirect_is_not_followed(monkeypatch, stub, _isolated):
    target = stub(status=200)
    redirecting = stub(status=302, location=target.url + "/elsewhere")
    _point_at(monkeypatch, redirecting)
    assert _run(["set"]) == 4
    assert target.requests == [], "the key must not follow a redirect"
    assert not _secrets(_isolated).exists()


def test_a_timeout_is_not_checkable(monkeypatch, stub, _isolated, capsys):
    monkeypatch.setattr(deepgram_key, "CHECK_TIMEOUT_SEC", 0.3)
    _point_at(monkeypatch, stub(status=200, delay=3.0))
    assert _run(["set"]) == 4
    out = capsys.readouterr()
    assert "could not be reached" in out.err
    assert not _secrets(_isolated).exists()


def test_skip_check_saves_without_a_request(monkeypatch, stub, _isolated, capsys):
    s = stub(status=401)
    _point_at(monkeypatch, s)
    assert _run(["set", "--skip-check"]) == 0
    assert capsys.readouterr().out.strip() == "saved (not checked)"
    assert KEY in _secrets(_isolated).read_text()
    assert s.requests == []


@pytest.mark.parametrize(
    "text",
    [
        "",
        "\n",
        "tiny-qz9",
        "has space qz9 in it and is long enough 1234567",
        "qz9" * 200,
    ],
)
def test_a_value_that_is_not_a_key_is_refused_before_any_request(
    monkeypatch, stub, _isolated, capsys, text
):
    s = stub(status=200)
    _point_at(monkeypatch, s)
    assert _run(["set"], text) == 1
    out = capsys.readouterr()
    assert s.requests == []
    assert not _secrets(_isolated).exists()
    if text.strip():
        assert text.strip() not in out.out + out.err


def test_the_key_cannot_be_given_as_an_argument(_isolated, capsys):
    with pytest.raises(SystemExit) as exc:
        _run(["set", KEY])
    assert exc.value.code == 2
    assert not _secrets(_isolated).exists()


def test_other_entries_survive_set_and_remove(monkeypatch, stub, _isolated, capsys):
    _point_at(monkeypatch, stub(status=200))
    path = _secrets(_isolated)
    path.parent.mkdir(parents=True)
    path.write_text('STT_WS_TOKEN="ws-token-sentinel-0123456789"\n')
    assert _run(["status"]) == 0
    assert capsys.readouterr().out.strip() == "none"
    assert _run(["set"]) == 0
    text = path.read_text()
    assert KEY in text and "ws-token-sentinel-0123456789" in text
    assert _run(["status"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "saved"
    assert _run(["remove"]) == 0
    text = path.read_text()
    assert KEY not in text and "ws-token-sentinel-0123456789" in text
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert _run(["status"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "none"


def test_remove_with_no_key_leaves_the_file_alone(_isolated, capsys):
    assert _run(["remove"]) == 0
    assert capsys.readouterr().out.strip() == "none"
    assert not _secrets(_isolated).exists()


@pytest.mark.parametrize("action", ["status", "remove", "set"])
@pytest.mark.parametrize(
    "bad_encoding", [False, True], ids=["unreadable", "invalid-utf8"]
)
def test_key_commands_fail_closed_on_secrets_read_errors(
    action, bad_encoding, _isolated, monkeypatch, capsys
):
    path = _secrets(_isolated)
    path.parent.mkdir()
    stored = f'DEEPGRAM_API_KEY="{KEY}"\n'.encode()
    if bad_encoding:
        stored += b"\xff"
    path.write_bytes(stored)
    if not bad_encoding:
        open_path = Path.open

        def deny_secrets_read(self, *args, **kwargs):
            if self == path and kwargs.get("encoding") == "utf-8":
                raise PermissionError(f"cannot open {path} with {KEY}")
            return open_path(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", deny_secrets_read)

    args = [action, "--skip-check"] if action == "set" else [action]
    assert _run(args) == deepgram_key.EXIT_FAILED
    out = capsys.readouterr()
    assert out.out == ""
    assert KEY not in out.err and str(path) not in out.err
    assert "secrets.env" in out.err
    assert path.read_bytes() == stored


def test_status_never_prints_the_key(monkeypatch, stub, _isolated, capsys):
    _point_at(monkeypatch, stub(status=200))
    _run(["set"])
    capsys.readouterr()
    _run(["status"])
    out = capsys.readouterr()
    assert KEY not in out.out + out.err


# --- the one proxy rule -------------------------------------------------------


def test_a_socks_only_proxy_sends_no_request_and_is_not_checkable(
    monkeypatch, stub, _isolated, capsys
):
    s = stub(status=200)
    _point_at(monkeypatch, s)
    monkeypatch.setenv("all_proxy", "socks5://proxy.example:1080")
    assert _run(["set"]) == 4
    assert s.requests == []
    assert "SOCKS" in capsys.readouterr().err
    assert not _secrets(_isolated).exists()


def test_a_malformed_proxy_sends_no_request_and_never_echoes_it(
    monkeypatch, stub, _isolated, capsys
):
    s = stub(status=200)
    _point_at(monkeypatch, s)
    monkeypatch.setenv("all_proxy", f"user:{PROXY_PASSWORD}@:8080")
    assert _run(["set"]) == 4
    out = capsys.readouterr()
    assert s.requests == []
    assert PROXY_PASSWORD not in out.out + out.err


def test_a_usable_http_proxy_gets_the_request_and_the_server_gets_none(
    monkeypatch, stub, _isolated
):
    server = stub(status=200)
    proxy = stub(status=200)
    _point_at(monkeypatch, server)
    monkeypatch.setenv("all_proxy", proxy.url)
    assert _run(["set"]) == 0
    assert len(proxy.requests) == 1 and server.requests == []


def test_an_https_proxy_is_refused_and_receives_no_plaintext_bytes(
    monkeypatch, stub, _isolated, capsys
):
    """urllib would send CONNECT and Proxy-Authorization in the clear to a proxy
    declared as https://, so the check refuses it and nothing is sent."""
    received: list[bytes] = []
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(1.0)
    port = listener.getsockname()[1]

    def accept():
        try:
            conn, _ = listener.accept()
            conn.settimeout(0.5)
            try:
                received.append(conn.recv(4096))
            except OSError:
                pass
            conn.close()
        except OSError:
            pass

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    _point_at(monkeypatch, stub(status=200))
    monkeypatch.setenv("all_proxy", f"https://user:{PROXY_PASSWORD}@127.0.0.1:{port}")
    try:
        assert _run(["set"]) == 4
    finally:
        thread.join(2)
        listener.close()
    out = capsys.readouterr()
    assert [chunk for chunk in received if chunk] == []
    assert "https:// proxy" in out.err
    assert PROXY_PASSWORD not in out.out + out.err
    assert not _secrets(_isolated).exists()


def test_no_proxy_is_honoured(monkeypatch, stub, _isolated):
    server = stub(status=200)
    dead = socket.socket()
    dead.bind(("127.0.0.1", 0))
    port = dead.getsockname()[1]
    dead.close()
    _point_at(monkeypatch, server)
    monkeypatch.setenv("all_proxy", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    assert _run(["set"]) == 0
    assert len(server.requests) == 1


def test_a_failing_proxy_is_not_a_rejection_and_never_echoes_its_password(
    monkeypatch, stub, _isolated, capsys
):
    dead = socket.socket()
    dead.bind(("127.0.0.1", 0))
    port = dead.getsockname()[1]
    dead.close()
    _point_at(monkeypatch, stub(status=200))
    monkeypatch.setenv("all_proxy", f"http://user:{PROXY_PASSWORD}@127.0.0.1:{port}")
    assert _run(["set"]) == 4
    out = capsys.readouterr()
    assert PROXY_PASSWORD not in out.out + out.err
    assert not _secrets(_isolated).exists()


# --- the key stays out of every channel ----------------------------------------


@pytest.mark.parametrize("status", [200, 401, 403])
def test_the_key_is_in_no_output_log_or_environment_after_any_outcome(
    monkeypatch, stub, _isolated, capsys, status
):
    from loguru import logger

    logged: list[str] = []
    sink = logger.add(lambda m: logged.append(str(m)), level="TRACE")
    try:
        _point_at(monkeypatch, stub(status=status))
        _run(["set"])
        _run(["status"])
    finally:
        logger.remove(sink)
    out = capsys.readouterr()
    assert KEY not in out.out + out.err + "".join(logged)
    assert KEY not in "".join(os.environ.values())


def test_the_command_is_wired_into_the_cli_and_reads_stdin(
    monkeypatch, stub, _isolated, capsys
):
    _point_at(monkeypatch, stub(status=200))
    monkeypatch.setattr(sys, "stdin", io.StringIO(KEY + "\n"))
    assert cli.main(["deepgram-key", "set"]) == 0
    assert KEY in _secrets(_isolated).read_text()


def test_importing_the_command_loads_no_pipecat_aiohttp_or_runtime():
    code = (
        "import sys, onoats.cli, onoats.deepgram_key, onoats.diarizer_cmd;"
        "bad = [m for m in sys.modules if m.split('.')[0] in "
        "('pipecat', 'aiohttp', 'mlx', 'mlx_audio', 'mlx_whisper')]; "
        "assert not bad, bad; "
        "assert 'onoats.runtime' not in sys.modules"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_the_real_cli_reads_the_key_from_standard_input_only(tmp_path):
    """End to end in a child: the key is on stdin, absent from argv and the output."""
    home = tmp_path / "xdg"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(home),
    }
    child = subprocess.run(
        [sys.executable, "-m", "onoats.cli", "deepgram-key", "set", "--skip-check"],
        input=KEY + "\n",
        capture_output=True,
        text=True,
        env=env,
    )
    assert child.returncode == 0, child.stderr
    assert child.stdout.strip() == "saved (not checked)"
    assert KEY not in child.stdout + child.stderr
    assert KEY in (home / "onoats" / "secrets.env").read_text()
