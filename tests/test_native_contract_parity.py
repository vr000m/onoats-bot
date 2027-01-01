"""Cross-language contract parity: Swift literals vs Python constants.

The native side re-states several Python contracts as Swift literals — the
wire version (capturer handshake), the status-file schema/path (menu-bar
reader), the pid-file marker (menu-bar liveness), the XDG data-dir default,
and the STT service list (menu-bar picker). None of those literals are
compiled against the Python source, so a one-sided edit passes every other
test and only fails at runtime (handshake rejected, menu bar mis-rendering,
liveness silently broken).

Same approach as ``test_audio_socket_contract_parity.py`` takes with the
markdown contract doc: grep the Swift source for each literal and assert it
equals the Python constant it mirrors. Editing either side without the other
fails here, with the file/constant named.

Also pins the ConfigStore writer contract: the Swift TOML line editor emits
``key = "value"`` with ``\\``/``\"`` escaping; a sample written in exactly
that format must round-trip through ``tomllib`` (what the Python CLI parses
config.toml with) back to the original value. ``_swift_write_value`` below is
a maintained line-by-line mirror of ``ConfigStore.writeValue`` — update it in
the same change whenever the Swift writer changes.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _swift_escape(value: str) -> str:
    """ConfigStore.escape's exact rule: backslash first, then double quote."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


RECORDER_MODEL = REPO / "native" / "onoats-menubar" / "Sources" / "RecorderModel.swift"
SESSION_PROCESS = RECORDER_MODEL.with_name("SessionProcess.swift")
RECORDER_RECORDS = (
    REPO / "native" / "onoats-menubar" / "Sources" / "RecorderRecords.swift"
)
RECORDER_SYSTEM_OPS = (
    REPO / "native" / "onoats-menubar" / "Sources" / "RecorderSystemOps.swift"
)
FRAME_WRITER = REPO / "native" / "onoats-capturer" / "Sources" / "FrameWriter.swift"
SUPPORT = REPO / "native" / "onoats-capturer" / "Sources" / "Support.swift"
UI_TELEMETRY = REPO / "native" / "onoats-menubar" / "Sources" / "UiTelemetry.swift"
MENU_BAR_APP = REPO / "native" / "onoats-menubar" / "Sources" / "OnoatsMenuBarApp.swift"
RECORDING_PANEL = (
    REPO / "native" / "onoats-menubar" / "Sources" / "RecordingPanelView.swift"
)
SETTINGS_PANEL = (
    REPO / "native" / "onoats-menubar" / "Sources" / "SettingsPanelView.swift"
)
AUDIO_DEVICES = REPO / "native" / "onoats-menubar" / "Sources" / "AudioDevices.swift"
UI_FIXTURES = REPO / "tests" / "fixtures" / "ui_telemetry"


def _extract(pattern: str, path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    m = re.search(pattern, text)
    assert m, f"pattern {pattern!r} not found in {path.relative_to(REPO)}"
    return m.group(1)


def _swift_default_recorder_directory() -> Path:
    components = _extract(
        r"static let defaultDirectoryComponents = \[([^\]]+)\]", SESSION_PROCESS
    )
    return Path(*re.findall(r'"([^"]+)"', components))


def test_wire_version_matches_swift():
    from onoats.transports.socket_audio import WIRE_VERSION

    swift = int(_extract(r"let WIRE_VERSION\s*=\s*(\d+)", FRAME_WRITER))
    assert swift == WIRE_VERSION


def test_status_schema_version_matches_swift():
    from onoats.status import STATUS_SCHEMA_VERSION

    swift = int(_extract(r"statusSchemaVersion\s*=\s*(\d+)", RECORDER_MODEL))
    assert swift == STATUS_SCHEMA_VERSION


def test_status_record_fields_match_swift():
    """The Swift StatusRecord mirror must carry exactly the Python dataclass's
    fields, in the same order — a one-sided field addition (e.g. a schema-v2
    optional) otherwise decodes fine and silently never renders."""
    from dataclasses import fields as dc_fields

    from onoats.status import StatusRecord

    text = RECORDER_RECORDS.read_text(encoding="utf-8")
    m = re.search(r"struct StatusRecord: Decodable \{(.*?)\n\}", text, re.DOTALL)
    assert m, "struct StatusRecord not found in RecorderRecords.swift"
    swift_fields = re.findall(r"let (\w+):", m.group(1))
    python_fields = [f.name for f in dc_fields(StatusRecord)]
    assert swift_fields == python_fields


def test_status_file_relative_path_matches_swift():
    from onoats.status import status_path

    python_rel = status_path(Path("X")).relative_to("X").as_posix()
    swift = _extract(
        r'appendingPathComponent\("(\.active/onoats\.status\.json)"\)', RECORDER_RECORDS
    )
    assert swift == python_rel


def test_recorder_publication_status_is_distinct_from_prestart_status(
    tmp_path: Path,
):
    from onoats.status import (
        read_status,
        write_prestart_failure,
        write_prestart_waiting,
        write_running,
    )

    write_prestart_waiting(tmp_path, audio_source="socket", note="waiting")
    waiting = read_status(tmp_path)
    assert waiting is not None and waiting.stt_label == ""

    write_prestart_failure(
        tmp_path,
        audio_source="socket",
        exit_reason="capturer-exited",
        last_error="failed before recorder startup",
    )
    failure = read_status(tmp_path)
    assert failure is not None and failure.stt_label == ""

    write_running(
        tmp_path,
        pid=4242,
        audio_source="socket",
        stt_label="websocket",
        start_time=100.0,
    )
    recorder = read_status(tmp_path)
    assert recorder is not None and recorder.stt_label == "websocket"

    swift = RECORDER_MODEL.read_text(encoding="utf-8")
    assert "&& !status.stt_label.isEmpty" in swift


def test_pid_marker_and_path_match_swift():
    from onoats._vendor.pid import PID_MARKER
    from onoats.cli import PID_FILENAME

    swift_marker = _extract(r'lines\[1\]\s*==\s*"([^"]+)"', RECORDER_RECORDS)
    assert swift_marker == PID_MARKER

    swift_path = _extract(
        r'appendingPathComponent\("(\.active/onoats\.pid)"\)', RECORDER_RECORDS
    )
    assert swift_path == f".active/{PID_FILENAME}"


def test_pid_identity_is_named_as_control_authority_in_swift():
    source = RECORDER_MODEL.read_text(encoding="utf-8")
    assert "ControlAuthority" in source
    assert "controlAuthority" in source
    assert "TelemetryAuthority" not in source
    assert "telemetryAuthority" not in source


def test_xdg_default_data_dir_matches_swift(monkeypatch: pytest.MonkeyPatch):
    from onoats._vendor.store import onoats_data_dir

    monkeypatch.delenv("ONOATS_DATA_DIR", raising=False)
    monkeypatch.delenv("KODA_DATA_DIR", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    python_default = onoats_data_dir()
    assert python_default == Path.home() / ".local" / "share" / "onoats"

    assert Path.home() / _swift_default_recorder_directory() == python_default


def test_stt_service_list_matches_swift():
    from onoats.runtime import VALID_STT_SERVICES

    # The [^\]]+ capture assumes a SINGLE-LINE, comment-free Swift array
    # literal (re.DOTALL is off, so a multi-line reformat truncates the
    # match). The count assertion below turns a partial parse into a loud
    # failure instead of a garbled comparison.
    raw = _extract(r"sttServices\s*=\s*\[([^\]]+)\]", RECORDER_MODEL)
    swift = tuple(re.findall(r'"([^"]+)"', raw))
    assert len(swift) == len(VALID_STT_SERVICES), (
        f"parsed {len(swift)} services from Swift, expected "
        f"{len(VALID_STT_SERVICES)} — if the Swift array went multi-line, "
        f"keep it on one line or update this test's regex"
    )
    assert swift == tuple(VALID_STT_SERVICES)


def test_event_line_prefix_matches_swift():
    """The capturer's emitEvent prefix and the supervisor's parser prefix are
    the same string-with-trailing-space, restated in two languages — a
    one-sided edit silently turns every event into an ignored log line."""
    from onoats.cli import _ONOATS_EVENT_PREFIX

    swift = _extract(r'let line = "(ONOATS-EVENT )" \+ type', SUPPORT)
    assert swift == _ONOATS_EVENT_PREFIX


def test_device_event_emission_matches_supervisor_parser():
    """Both capture branches emit `ONOATS-EVENT device branch=<b> hint=<desc>`
    (hint is the trailing free-text field BY CONTRACT — device names contain
    spaces) and the supervisor's stderr reader consumes exactly that event
    type into the schema-v2 mic_device/system_device fields. A one-sided
    rename silently turns every device event into an ignored log line."""
    mic = REPO / "native" / "onoats-capturer" / "Sources" / "MicCapture.swift"
    system = REPO / "native" / "onoats-capturer" / "Sources" / "SystemCapture.swift"
    assert re.search(
        r'emitEvent\("device", "branch=mic hint=', mic.read_text(encoding="utf-8")
    ), "MicCapture.swift no longer emits the device event the supervisor parses"
    assert re.search(
        r'emitEvent\("device", "branch=system hint=',
        system.read_text(encoding="utf-8"),
    ), "SystemCapture.swift no longer emits the device event the supervisor parses"

    supervisor = (REPO / "src" / "onoats" / "cli.py").read_text(encoding="utf-8")
    assert 'event_type == "device"' in supervisor, (
        "cli._drain_capturer_stderr no longer handles the `device` event type"
    )


def test_tap_preflight_precedes_sockets_and_announces_permission_wait():
    """Phase 7 keystone (inverted startup order): the TCC-prompting tap call
    runs BEFORE the listening sockets exist, announced by
    `ONOATS-EVENT waiting-for-permission` — and the supervisor consumes
    exactly that event type to extend its socket wait. A one-sided rename
    (or a reorder back to sockets-first) silently revives the 10 s
    prompt-pending death this phase removed."""
    main_swift = (
        REPO / "native" / "onoats-capturer" / "Sources" / "main.swift"
    ).read_text(encoding="utf-8")

    emit_pos = main_swift.find('emitEvent(\n    "waiting-for-permission"')
    if emit_pos == -1:
        emit_pos = main_swift.find('emitEvent("waiting-for-permission"')
    assert emit_pos != -1, (
        "main.swift no longer emits the waiting-for-permission event the "
        "supervisor keys its extended socket wait on"
    )
    tap_start_pos = main_swift.find("try systemCapture.start()")
    socket_pos = main_swift.find("makeListeningSocket")
    assert tap_start_pos != -1 and socket_pos != -1
    assert emit_pos < tap_start_pos < socket_pos, (
        "startup order regressed: the waiting-for-permission emit and the "
        "system-tap start (the TCC-prompting call) must both precede socket "
        "creation — see the Phase-7 startup-sequence comment in main.swift"
    )

    supervisor = (REPO / "src" / "onoats" / "cli.py").read_text(encoding="utf-8")
    assert 'event_type == "waiting-for-permission"' in supervisor, (
        "cli._drain_capturer_stderr no longer handles the "
        "waiting-for-permission event type"
    )


def test_microphone_prompt_is_announced_before_it_can_block():
    """The microphone request blocks until the user answers, so it needs the event too:
    without it the first Start of a new user ended after 10 s with the prompt open."""
    main_swift = (
        REPO / "native" / "onoats-capturer" / "Sources" / "main.swift"
    ).read_text(encoding="utf-8")
    recording = main_swift[main_swift.index("// MARK: - 1. mic grant") :]
    announce = re.search(
        r"^if AVCaptureDevice\.authorizationStatus\(for: \.audio\) == \.notDetermined \{\n"
        r'    emitEvent\("waiting-for-permission", "branch=mic ',
        recording,
        re.MULTILINE,
    )
    assert announce
    assert announce.start() < recording.index("if !requestMicGrantBlocking()")


def test_level_only_mode_contract():
    """The app reads what `onoats-capturer --levels` writes: the flag, the line, the two
    words, the limits and the exit codes. The two Swift programs share no source."""
    capturer = REPO / "native" / "onoats-capturer" / "Sources"
    mode = (capturer / "LevelMode.swift").read_text(encoding="utf-8")
    main = (capturer / "main.swift").read_text(encoding="utf-8")
    app = (
        REPO / "native" / "onoats-menubar" / "Sources" / "PermissionsModel.swift"
    ).read_text(encoding="utf-8")

    assert 'static let flag = "--levels"' in mode
    assert 'static let flag = "--levels"' in app
    assert (
        'return "LEVEL \\(field(mic, micLevel)) \\(field(system, systemLevel))\\n"'
        in mode
    )
    assert 'fields[0] == "LEVEL"' in app and "fields.count == 3" in app
    assert 'String(format: "%.4f", min(max(level, 0), 1))' in mode
    assert "(0...1).contains(level)" in app
    for word in ("refused", "failed"):
        assert f'case .{word}: return "{word}"' in mode
        assert f'field == "{word}"' in app
    # Only the microphone can be refused.
    block = main[main.index("if cliArgs.contains(LevelMode.flag)") :]
    block = block[: block.index("guard let micSocketPath, let systemSocketPath")]
    mic, system = block.split("startSystem: {")
    assert "return .refused" in mic and ".refused" not in system
    # A microphone that is not bound yet would read as one that hears nothing.
    assert (
        mic.index("capture.start()")
        < mic.index("guard capture.waitUntilBound(seconds: LevelMode.micWaitSec)")
        < mic.index("return .running")
    )
    assert 'emitEvent("waiting-for-permission"' in system
    assert system.index("emitEvent(") < system.index("capture.start()")
    for absent in ("makeListeningSocket", "nonce", "FrameWriter("):
        assert absent not in block

    assert "static let intervalSec = 0.1\n" in mode
    assert "static let limitBeforeFirstLineSec = 240.0\n" in mode
    assert "static let limitAfterFirstLineSec = 30.0\n" in mode
    capture = (capturer / "MicCapture.swift").read_text(encoding="utf-8")
    holds = [
        float(re.search(rf"{name}(?:: \w+)? = ([\d.]+)", source)[1])
        for name, source in (
            ("halInitCapSec", capture),
            ("startTimeoutSec", capture),
            ("micWaitSec", mode),
        )
    ]
    # The mode's own limit must not come first, also after a prompt that was open for 77 s.
    assert sum(holds) + 77 < 240
    seconds = re.search(r"testSeconds: TimeInterval = (\d+)\n", app)
    assert seconds and int(seconds[1]) < 30
    # The signal handling comes before the first call that a prompt can block.
    run = mode[mode.index("func run(") :]
    assert (
        run.index("makeSignalSource")
        < run.index("startMic(micMeter)")
        < run.index("startSystem(systemMeter)")
    )
    assert "finish(ExitCode.ok, " in run
    assert 'finish(ExitCode.socketFailed, "standard output is closed")' in run
    # The app kills the group after 2 s; the mode's own hard exit comes first.
    choices = (
        REPO / "native" / "onoats-menubar" / "Sources" / "SttChoices.swift"
    ).read_text(encoding="utf-8")
    grace = re.search(r"child\.terminate\(grace: ([\d.]+)\)", choices)
    hard_exit = re.search(r"hardExitAfterSeconds: ([\d.]+)", block)
    assert grace and hard_exit and float(hard_exit[1]) < float(grace[1])


def test_capturer_exit_codes_are_all_accounted_for():
    """Every non-ok ExitCode in Support.swift must be either mapped to a
    specific exit_reason in cli._CAPTURER_RC_REASONS or deliberately listed
    as generic below. Adding a new ExitCode fails here until someone decides
    which bucket it belongs in."""
    from onoats.cli import _CAPTURER_RC_REASONS

    support = (
        REPO / "native" / "onoats-capturer" / "Sources" / "Support.swift"
    ).read_text(encoding="utf-8")
    swift_codes = {
        name: int(value)
        for name, value in re.findall(r"static let (\w+): Int32 = (\d+)", support)
    }
    assert swift_codes, "no ExitCode constants found in Support.swift"

    # Deliberately generic: these stamp as plain "capturer-crash" because the
    # menu bar has no more-useful label for them. ok/usage never reach the
    # mid-session stamping path.
    generic = {"ok", "usage", "socketFailed", "captureFailed"}

    assert swift_codes["micDenied"] in _CAPTURER_RC_REASONS
    assert swift_codes["systemAudioFailed"] in _CAPTURER_RC_REASONS
    mapped_values = set(_CAPTURER_RC_REASONS)
    unaccounted = {
        name
        for name, value in swift_codes.items()
        if value not in mapped_values and name not in generic
    }
    assert not unaccounted, (
        f"new ExitCode(s) {sorted(unaccounted)} are neither mapped in "
        f"cli._CAPTURER_RC_REASONS nor listed as deliberately generic here"
    )


@pytest.mark.parametrize(
    "value",
    [
        "/Users/x/plain",
        '/Users/x/my"dir',  # double-quote — legal in macOS dir names
        "/Users/x/back\\slash",
        '/Users/x/we\\"ird',
    ],
)
def test_configstore_escaping_round_trips_through_tomllib(value: str):
    """Emulate ConfigStore.writeValue's exact output format and parse it with
    tomllib (what every Python entrypoint uses on config.toml). If the Swift
    escaping rules drift from TOML basic-string rules, this fails before a
    user's chosen data dir can corrupt their config."""
    escaped = _swift_escape(value)
    doc = f'[storage]\ndata_dir = "{escaped}"\n'
    parsed = tomllib.loads(doc)
    assert parsed["storage"]["data_dir"] == value


def _swift_write_value(text: str, section: str, key: str, value: str) -> str | None:
    """Line-by-line Python model of ConfigStore.writeValue (Swift).

    Mirrors the Swift writer exactly — same line split (components on "\\n",
    which keeps a CRLF file's "\\r" attached to each line), same
    whitespace-and-newline trim for scanning, same escape rules, same
    replace/insert/append placement, same "\\n" join. Structural drift between
    this model and the Swift source is caught by
    test_configstore_writer_structure_matches_python_model below; behavioural
    drift by test_config_store_matches_the_shared_vectors, which runs the Swift
    writer. ``None`` means the writer refuses.
    """
    from onoats.effective import _swift_header_path, _swift_key_path

    # Swift: escape() — backslash first, then double-quote.
    escaped = _swift_escape(value)
    # Swift: text.components(separatedBy: "\n") — \r stays on the line.
    lines = text.split("\n")
    new_line = f'{key} = "{escaped}"'

    current: list[str] = []
    section_header_idx: int | None = None
    dotted_idx: int | None = None
    key_idx: int | None = None
    for i, raw_line in enumerate(lines):
        # Swift: trimmingCharacters(in: .whitespacesAndNewlines) — the
        # CRLF-tolerant scan (a bare .whitespaces would leave "\r" on the
        # line and miss every "[section]\r" header).
        line = raw_line.strip()
        header = _swift_header_path(line)
        if header is not None:
            current = header
            if current == [section]:
                section_header_idx = i
            continue
        eq = line.find("=")
        if line.startswith("#") or eq == -1:
            continue
        path = current + _swift_key_path(line[:eq])
        if not current and path[0] == section:
            if len(path) == 1:
                return None
            if dotted_idx is None:
                dotted_idx = i
        if path == [section, key]:
            key_idx = i
            break  # Swift breaks on the FIRST in-section match
    if section_header_idx is None and dotted_idx is not None:
        new_line = f"{section}.{new_line}"

    if key_idx is not None:
        lines[key_idx] = new_line
    elif section_header_idx is not None:
        lines.insert(section_header_idx + 1, new_line)
    elif dotted_idx is not None:
        lines.insert(dotted_idx, new_line)
    else:
        if text and lines[-1] != "":
            lines.append("")
        lines.append(f"[{section}]")
        lines.append(new_line)
        lines.append("")
    return "\n".join(lines)


def _assert_untouched_lines_byte_identical(
    before: str, after: str, touched_after_idx: int, inserted: bool = False
) -> None:
    """Every output line except the edited/inserted one must be byte-identical
    to its input counterpart — the writer's core promise (comments and
    formatting elsewhere survive verbatim, CRLF terminators included)."""
    before_lines = before.split("\n")
    after_lines = after.split("\n")
    if inserted:
        rest = after_lines[:touched_after_idx] + after_lines[touched_after_idx + 1 :]
        assert rest == before_lines
    else:
        assert len(after_lines) == len(before_lines)
        for i, (b, a) in enumerate(zip(before_lines, after_lines)):
            if i != touched_after_idx:
                assert a == b, f"untouched line {i} changed: {b!r} -> {a!r}"


def test_configstore_writer_structure_matches_python_model():
    """Greps pinning the Swift writer's structural shape to the Python model
    above: split on \\n, CRLF-tolerant trim in BOTH scan loops (readValue and
    writeValue), in-place replace, insert at header+1, join with \\n. A Swift
    refactor that breaks any of these invalidates every round-trip test below."""
    text = (
        REPO / "native" / "onoats-menubar" / "Sources" / "ConfigStore.swift"
    ).read_text(encoding="utf-8")
    assert text.count('components(separatedBy: "\\n")') == 2, (
        "line split changed — model splits on bare \\n with \\r kept on lines"
    )
    scanner = text.split("static func readValuePresence", 1)[1]
    assert scanner.count("trimmingCharacters(in: .whitespacesAndNewlines)") == 2, (
        "both scan loops must trim with .whitespacesAndNewlines — bare "
        ".whitespaces excludes \\r, so a CRLF file's `[section]\\r` header is "
        "never recognised and writeValue appends a duplicate section that "
        "tomllib rejects (the Phase-9 CRLF divergence)"
    )
    assert re.search(r"lines\[\w+\] = \w+", text), "in-place replace gone"
    assert re.search(r"lines\.insert\(\w+, at: \w+ \+ 1\)", text), (
        "insert-at-header+1 gone"
    )
    assert 'joined(separator: "\\n")' in text, "join separator changed"


def test_configstore_write_preserves_comments_on_other_lines():
    """Whole-line comments and trailing comments on UNTOUCHED lines survive
    byte-identically; the edited value updates; the result still parses."""
    doc = (
        "# top-of-file comment\n"
        "[storage]\n"
        "# section comment\n"
        'data_dir = "/old"\n'
        'note = "keep"  # trailing comment on a neighbour\n'
    )
    out = _swift_write_value(doc, "storage", "data_dir", "/new")
    parsed = tomllib.loads(out)
    assert parsed["storage"]["data_dir"] == "/new"
    assert parsed["storage"]["note"] == "keep"
    _assert_untouched_lines_byte_identical(doc, out, touched_after_idx=3)


def test_configstore_write_drops_trailing_comment_on_edited_line_only():
    """The edited line is rewritten wholesale, so a trailing comment ON THAT
    LINE is dropped — the documented cost of a line editor. Every other line
    (including the other commented neighbour) is byte-identical, and the
    output parses."""
    doc = (
        "[storage]\n"
        'data_dir = "/old"  # chosen in the GUI\n'
        'note = "keep"  # untouched trailing comment\n'
    )
    out = _swift_write_value(doc, "storage", "data_dir", "/new")
    parsed = tomllib.loads(out)
    assert parsed["storage"]["data_dir"] == "/new"
    out_lines = out.split("\n")
    assert out_lines[1] == 'data_dir = "/new"'  # comment gone, by contract
    _assert_untouched_lines_byte_identical(doc, out, touched_after_idx=1)


def test_configstore_write_tolerates_whitespace_variants():
    """Hand-edited `[ storage ]` headers and padded `key   =   "v"` lines are
    still found; the replacement is canonical `key = "value"`; padded
    neighbours keep their padding byte-for-byte."""
    doc = '  [ storage ]  \n  data_dir   =   "/old"  \n\tnote =\t"keep"\n'
    out = _swift_write_value(doc, "storage", "data_dir", "/new")
    parsed = tomllib.loads(out)
    assert parsed["storage"]["data_dir"] == "/new"
    assert parsed["storage"]["note"] == "keep"
    assert out.split("\n")[1] == 'data_dir = "/new"'  # canonical form
    _assert_untouched_lines_byte_identical(doc, out, touched_after_idx=1)


def test_configstore_write_absent_section_appends_at_end():
    """Missing section: a blank separator + `[section]` + the key line are
    appended; the original document is a byte-identical prefix; the result
    parses with both tables intact."""
    doc = '[stt]\nservice = "whisper"'  # no trailing newline, exercises padding
    out = _swift_write_value(doc, "storage", "data_dir", "/new")
    parsed = tomllib.loads(out)
    assert parsed["stt"]["service"] == "whisper"
    assert parsed["storage"]["data_dir"] == "/new"
    assert out.startswith(doc), "original bytes must be an untouched prefix"
    # The writer pads a blank separator line before the appended section.
    assert out == doc + '\n\n[storage]\ndata_dir = "/new"\n'


@pytest.mark.parametrize("header", ["[stt]\n", '[stt]\nservice = "whisper"\n', ""])
def test_configstore_service_write_leaves_the_model_tables_alone(header: str):
    """The menu bar's service picker edits `[stt]` in a file that also has the
    per-service model tables, whether or not `[stt]` and its key exist yet."""
    tables = '[stt.deepgram]\nmodel = "nova-2"\n\n[stt.whisper]\nmodel = "small"\n'
    out = _swift_write_value(header + tables, "stt", "service", "deepgram")
    assert tomllib.loads(out)["stt"] == {
        "service": "deepgram",
        "deepgram": {"model": "nova-2"},
        "whisper": {"model": "small"},
    }


def test_configstore_write_absent_key_inserts_after_header():
    """Section exists, key doesn't: the new line lands directly under the
    header; every original line is byte-identical; the result parses."""
    doc = "[storage]\n# keep me adjacent to the header\nother = 3\n"
    out = _swift_write_value(doc, "storage", "data_dir", "/new")
    parsed = tomllib.loads(out)
    assert parsed["storage"]["data_dir"] == "/new"
    assert parsed["storage"]["other"] == 3
    assert out.split("\n")[1] == 'data_dir = "/new"'
    _assert_untouched_lines_byte_identical(doc, out, touched_after_idx=1, inserted=True)


def test_configstore_write_same_key_name_in_another_section_untouched():
    """Key matching is section-scoped: the same key name in a different
    section is not the writer's target and stays byte-identical (this is the
    VALID-toml duplicate-key-name case; in-section duplicates are below)."""
    doc = '[stt]\ndata_dir = "/stt-scratch"\n\n[storage]\ndata_dir = "/old"\n'
    out = _swift_write_value(doc, "storage", "data_dir", "/new")
    parsed = tomllib.loads(out)
    assert parsed["storage"]["data_dir"] == "/new"
    assert parsed["stt"]["data_dir"] == "/stt-scratch"
    _assert_untouched_lines_byte_identical(doc, out, touched_after_idx=4)


def test_configstore_write_duplicate_key_in_section_replaces_first_only():
    """In-section duplicate keys are INVALID TOML on the way in (tomllib
    rejects the input), so there is no parse contract to keep — the writer's
    actual behaviour, modelled from the Swift `break` on first match, is:
    replace the first occurrence, leave the second byte-identical. The output
    is still duplicate-keyed (the writer never repairs a broken file), so
    tomllib must reject it too — garbage in, the same garbage shape out."""
    doc = '[storage]\ndata_dir = "/first"\ndata_dir = "/second"\n'
    with pytest.raises(tomllib.TOMLDecodeError):
        tomllib.loads(doc)  # the input was never valid
    out = _swift_write_value(doc, "storage", "data_dir", "/new")
    out_lines = out.split("\n")
    assert out_lines[1] == 'data_dir = "/new"'
    assert out_lines[2] == 'data_dir = "/second"'  # second occurrence untouched
    with pytest.raises(tomllib.TOMLDecodeError):
        tomllib.loads(out)


def test_configstore_write_preserves_non_string_neighbours():
    """Non-string scalars adjacent to the edited key (outside the writer's
    subset, but legal tomllib input) pass through byte-identically with their
    types intact — the writer only ever rewrites its one target line."""
    doc = '[storage]\nmax_files = 5\ndata_dir = "/old"\ncompress = true\nratio = 0.5\n'
    out = _swift_write_value(doc, "storage", "data_dir", "/new")
    parsed = tomllib.loads(out)
    assert parsed["storage"] == {
        "max_files": 5,
        "data_dir": "/new",
        "compress": True,
        "ratio": 0.5,
    }
    _assert_untouched_lines_byte_identical(doc, out, touched_after_idx=2)


def test_configstore_write_untouched_line_byte_identity_across_sections():
    """Belt-and-braces sweep: a document mixing comments, blank lines,
    padding, and multiple sections — every byte outside the single edited
    line survives, and the result round-trips through tomllib."""
    doc = (
        "# onoats config\n"
        "\n"
        "[stt]\n"
        'service = "whisper"  # picked in the menu\n'
        "\n"
        "  [ storage ]\n"
        "# data lives here\n"
        'data_dir = "/old"\n'
        "max_files = 5\n"
        "\n"
        "[devices]\n"
        'mic = "Built-in"\n'
    )
    out = _swift_write_value(doc, "storage", "data_dir", "/new")
    parsed = tomllib.loads(out)
    assert parsed["storage"]["data_dir"] == "/new"
    assert parsed["stt"]["service"] == "whisper"
    assert parsed["devices"]["mic"] == "Built-in"
    _assert_untouched_lines_byte_identical(doc, out, touched_after_idx=7)


def test_configstore_write_crlf_untouched_lines_verbatim_edited_line_lf():
    """CRLF contract (pinned in the release plan): untouched lines keep their
    original bytes — CRLF terminators verbatim — while the edited line is
    written with LF, and the mixed-ending result still parses under tomllib.
    Before the Phase-9 fix, the Swift scan trimmed with .whitespaces (which
    excludes \\r), so `[storage]\\r` was never seen as a header and writeValue
    appended a DUPLICATE [storage] section that tomllib rejected."""
    doc = '# saved on Windows\r\n[storage]\r\ndata_dir = "/old"\r\nnote = "keep"\r\n'
    out = _swift_write_value(doc, "storage", "data_dir", "/new")
    parsed = tomllib.loads(out)
    assert parsed["storage"]["data_dir"] == "/new"
    assert parsed["storage"]["note"] == "keep"
    out_lines = out.split("\n")
    assert out_lines[0] == "# saved on Windows\r"  # CRLF verbatim
    assert out_lines[1] == "[storage]\r"  # CRLF verbatim
    assert out_lines[2] == 'data_dir = "/new"'  # edited line: LF, no \r
    assert out_lines[3] == 'note = "keep"\r'  # CRLF verbatim
    assert "[storage]" in out and out.count("[storage]") == 1, (
        "a second [storage] header means the CRLF header was not recognised "
        "— the pre-fix divergence"
    )


def test_configstore_write_crlf_absent_key_inserts_lf_line():
    """Same CRLF contract on the insert path: the new key lands under the
    CRLF header as an LF-terminated line; all original CRLF lines verbatim."""
    doc = "[storage]\r\nmax_files = 5\r\n"
    out = _swift_write_value(doc, "storage", "data_dir", "/new")
    parsed = tomllib.loads(out)
    assert parsed["storage"]["data_dir"] == "/new"
    assert parsed["storage"]["max_files"] == 5
    out_lines = out.split("\n")
    assert out_lines[0] == "[storage]\r"
    assert out_lines[1] == 'data_dir = "/new"'
    assert out_lines[2] == "max_files = 5\r"
    _assert_untouched_lines_byte_identical(doc, out, touched_after_idx=1, inserted=True)


def test_seminars_toggle_passes_a_category_the_cli_accepts():
    """The menu-bar Seminar toggle spawns `onoats bot --category seminars`.

    Pins the three restatements of that contract: the Swift category literal,
    the `--category` argv the Start path builds, and Python's real validator
    accepting the name once it is in `[categories] set` (and rejecting it
    when it is not, which is what an unconfigured install sees).
    """
    from onoats.categories import InvalidCategoryError, validate_category
    from onoats.config import OnoatsConfig
    from onoats.ui_telemetry import SEMINAR_CATEGORY

    swift = RECORDER_MODEL.read_text()
    category = re.search(r'seminarCategory\s*=\s*"([^"]+)"', swift)
    assert category, "RecorderModel.seminarCategory literal not found"
    assert category.group(1) == SEMINAR_CATEGORY
    # Which Seminar choice a Start launches with (the one at the click) is
    # Swift-internal behaviour, pinned by the harness's
    # `testWaitingStartLaunchesWithTheClickedSeminarChoice` on the spawned argv.
    assert re.search(
        r'if seminar \{ p\.arguments\? \+= \["--category", Self\.seminarCategory\] \}',
        swift,
    ), "the shared start path no longer passes --category for Seminar"

    configured = OnoatsConfig(
        {"categories": {"set": ["uncategorized", category.group(1)]}}
    )
    assert validate_category(category.group(1), config=configured) == category.group(1)
    with pytest.raises(InvalidCategoryError):
        validate_category(category.group(1), config=OnoatsConfig(raw={}))


def _swift_string_enum_raw_values(swift: str, name: str) -> set[str]:
    """Raw values of a ``String``-backed Swift enum (implicit or explicit)."""
    body = re.search(
        rf"enum\s+{name}\s*:\s*String[^{{]*\{{(.*?)\n\}}", swift, re.DOTALL
    )
    assert body, f"Swift enum {name} not found"
    values: set[str] = set()
    for declaration in re.findall(r"^\s*case\s+([^\n]+)$", body.group(1), re.MULTILINE):
        for item in declaration.split(","):
            case_name, _, raw = item.partition("=")
            literal = re.search(r'"([^"]*)"', raw)
            values.add(literal.group(1) if literal else case_name.strip())
    return values


def test_swift_string_enum_raw_value_parser():
    swift = 'enum S: String, Decodable {\n    case a, b\n    case c = "see"\n}\n'
    assert _swift_string_enum_raw_values(swift, "S") == {"a", "b", "see"}


def test_telemetry_constants_have_one_swift_owner():
    """No alias or unread duplicate of a parity-checked Swift constant."""
    sources = {
        path.name: path.read_text(encoding="utf-8")
        for path in UI_TELEMETRY.parent.glob("*.swift")
    }
    declared = [
        name
        for name, text in sources.items()
        if re.search(r"static\s+let\s+seminarCategory\b", text)
    ]
    assert declared == ["RecorderModel.swift"]
    telemetry = sources[UI_TELEMETRY.name]
    for alias in ("levelMinimum", "levelMaximum"):
        assert alias not in telemetry


def test_ui_telemetry_contract_matches_swift():
    """Every consumer-side telemetry literal mirrors the Python leaf module."""
    from onoats import ui_telemetry as py

    swift = UI_TELEMETRY.read_text(encoding="utf-8")
    numeric = {
        "schemaVersion": py.UI_TELEMETRY_SCHEMA_VERSION,
        "maxWriteHz": py.MAX_WRITE_HZ,
        "heartbeatSeconds": py.HEARTBEAT_SECONDS,
        "snapshotExpirySeconds": py.SNAPSHOT_EXPIRY_SECONDS,
        "audioObservationExpirySeconds": py.AUDIO_OBSERVATION_EXPIRY_SECONDS,
        "audioObservationRefreshSeconds": py.AUDIO_OBSERVATION_REFRESH_SECONDS,
        "transcriptLimit": py.TRANSCRIPT_LIMIT,
        "detailLimit": py.DETAIL_LIMIT,
        "maxSnapshotBytes": py.MAX_SNAPSHOT_BYTES,
        "levelMin": py.LEVEL_MIN,
        "levelMax": py.LEVEL_MAX,
    }
    for name, expected in numeric.items():
        match = re.search(
            rf"(?:static\s+)?let\s+{name}\s*(?::[^=]+)?=\s*([0-9.]+)", swift
        )
        assert match, f"UiTelemetry.swift missing {name}"
        assert float(match.group(1)) == float(expected), name

    filename = re.search(
        r'(?:static\s+)?let\s+fileName\s*(?::[^=]+)?=\s*"([^"]+)"', swift
    )
    assert filename and filename.group(1) == py.UI_TELEMETRY_FILENAME

    # The decoder validates through `UiSttState(rawValue:)`, so the enum's case
    # list IS the Swift state contract; pin it, not a parallel array.
    swift_states = _swift_string_enum_raw_values(swift, "UiSttState")
    assert swift_states == set(py.STT_STATES)
    assert "sttStates" not in swift, "UiSttState is the one Swift state owner"

    precedence = re.search(r"sttPrecedence\s*(?::[^=]+)?=\s*\[([^\]]+)\]", swift)
    assert precedence, "UiTelemetry.swift missing sttPrecedence literal"
    assert tuple(re.findall(r'"([^"]+)"', precedence.group(1))) == py.STT_PRECEDENCE
    assert set(py.STT_PRECEDENCE) == swift_states

    assert py.UI_TELEMETRY_SCHEMA_VERSION == 2
    assert re.search(r"let\s+transcriptRunID:\s*String", swift)
    field_sets = {
        "rootRequiredFields": py.ROOT_REQUIRED_FIELDS,
        "rootOptionalFields": py.ROOT_OPTIONAL_FIELDS,
        "audioFields": py.AUDIO_FIELDS,
        "sttFields": py.STT_FIELDS,
        "sttBranchRequiredFields": py.STT_BRANCH_REQUIRED_FIELDS,
        "sttBranchOptionalFields": py.STT_BRANCH_OPTIONAL_FIELDS,
        "transcriptRequiredFields": py.TRANSCRIPT_REQUIRED_FIELDS,
        "transcriptOptionalFields": py.TRANSCRIPT_OPTIONAL_FIELDS,
    }
    for name, expected in field_sets.items():
        declaration = re.search(
            rf"(?:static\s+)?let\s+{name}\s*:\s*Set<String>\s*=\s*\[([^\]]*)\]",
            swift,
            re.DOTALL,
        )
        assert declaration, f"UiTelemetry.swift missing {name}"
        assert set(re.findall(r'"([^"]+)"', declaration.group(1))) == set(expected)
        assert swift.count(f"UiTelemetryContract.{name}") >= 1, (
            f"Swift decoder does not enforce parity-checked {name}"
        )
    assert "transcript_run_id" in py.ROOT_REQUIRED_FIELDS
    assert re.search(r"let\s+transcript_run_id:\s*String", swift)
    run_id_pattern = re.search(
        r'(?:static\s+)?let\s+transcriptRunIDPattern\s*(?::[^=]+)?=\s*"([^"]+)"',
        swift,
    )
    assert run_id_pattern, "UiTelemetry.swift missing transcriptRunIDPattern"
    assert run_id_pattern.group(1) == py.TRANSCRIPT_RUN_ID_PATTERN


def test_ui_telemetry_shared_decoder_vectors_match_python_contract(tmp_path: Path):
    """Keep native fixtures live against the producer-side tolerant reader."""
    from onoats.ui_telemetry import read_snapshot

    cases = json.loads((UI_FIXTURES / "decoder_cases.json").read_text())
    assert cases
    for case in cases:
        snapshot_path = tmp_path / f"{case['name']}.json"
        snapshot_path.write_text(json.dumps(case["snapshot"]), encoding="utf-8")
        result = read_snapshot(
            snapshot_path,
            pid=case["owner_pid"],
            start_epoch=case["owner_start_epoch"],
            now=case["now"],
        )
        # PID liveness is deliberately Swift-only: Python's reader receives an
        # already-authoritative owner tuple and therefore has no owner_alive arg.
        expected = case["accepted"] if case["owner_alive"] else True
        assert (result is not None) is expected, case["name"]

    for name in ("malformed.json", "nonfinite_nan.json", "nonfinite_infinity.json"):
        path = UI_FIXTURES / name
        assert (
            read_snapshot(path, pid=4242, start_epoch=1699999900.0, now=1700000000.0)
            is None
        )


def test_swift_decoder_validation_consumes_the_parity_checked_run_id_pattern(
    tmp_path: Path,
):
    """Mutating only the shared pattern must change decoder acceptance.

    A source-presence assertion cannot detect a decoder that keeps an unused
    parity constant beside a hand-written duplicate grammar.
    """
    if sys.platform != "darwin" or not shutil.which("swiftc"):
        pytest.skip("Swift mutation harness requires macOS swiftc")
    source = UI_TELEMETRY.read_text(encoding="utf-8")
    needle = 'transcriptRunIDPattern = "^[0-9a-f]{32}$"'
    assert source.count(needle) == 1
    mutated = source.replace(needle, 'transcriptRunIDPattern = "^[A-F]{32}$"', 1)
    mutated_source = tmp_path / "UiTelemetry.swift"
    mutated_source.write_text(mutated, encoding="utf-8")
    binary = tmp_path / "ui-telemetry-mutated"
    compile_result = subprocess.run(
        [
            "swiftc",
            "-parse-as-library",
            "-module-cache-path",
            str(tmp_path / "module-cache"),
            str(mutated_source),
            str(REPO / "native/onoats-menubar/Tests/UiTelemetryDecoderHarness.swift"),
            "-o",
            str(binary),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert compile_result.returncode == 0, compile_result.stderr
    mutation_result = subprocess.run(
        [str(binary), str(UI_FIXTURES)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert mutation_result.returncode != 0, (
        "decoder ignored the mutated transcriptRunIDPattern and kept accepting "
        "the original lowercase grammar"
    )


def test_ui_telemetry_string_boundary_vectors_cover_unicode_scalars():
    """The shared vector table pins exact inclusive/exclusive string bounds."""
    from onoats.ui_telemetry import DETAIL_LIMIT, TRANSCRIPT_LIMIT

    cases = json.loads((UI_FIXTURES / "string_boundaries.json").read_text())
    assert {(case["field"], case["scalar_count"]) for case in cases} == {
        ("transcript", TRANSCRIPT_LIMIT - 1),
        ("transcript", TRANSCRIPT_LIMIT),
        ("transcript", TRANSCRIPT_LIMIT + 1),
        ("detail", DETAIL_LIMIT),
        ("detail", DETAIL_LIMIT + 1),
        ("speaker_label", DETAIL_LIMIT),
        ("speaker_label", DETAIL_LIMIT + 1),
        ("locked_category", DETAIL_LIMIT),
        ("locked_category", DETAIL_LIMIT + 1),
    }
    # Six Unicode scalars per motif: combining mark, astral characters, and
    # the scalar components of a ZWJ sequence. Swift must count unicodeScalars,
    # not UTF-16 code units or extended grapheme clusters.
    motif = "e\u0301🙂👩\u200d💻"
    for case in cases:
        text = (motif * ((case["scalar_count"] // len(motif)) + 1))[
            : case["scalar_count"]
        ]
        assert len(text) == case["scalar_count"]


def test_level_verdict_vectors_match_python_producer():
    from onoats.ui_telemetry import UITelemetryState

    cases = json.loads((UI_FIXTURES / "level_verdicts.json").read_text())
    for case in cases:
        state = UITelemetryState(
            4242,
            1.0,
            transcript_run_id="0123456789abcdef0123456789abcdef",
            clock=lambda: 2.0,
        )
        accepted = state.observe_level("me", float(case["input"]))
        assert accepted is case["accepted"], case["input"]
        if accepted:
            assert state.snapshot()["audio"]["me"]["level"] == case["published"]


def test_swift_model_pins_data_directory_contract():
    """Start env and identity-checked signals must use the pinned active dir."""
    store = (REPO / "src" / "onoats" / "_vendor" / "store.py").read_text()
    cli = (REPO / "src" / "onoats" / "cli.py").read_text()
    swift = RECORDER_MODEL.read_text(encoding="utf-8")

    assert '"ONOATS_DATA_DIR"' in store
    environment = _extract(
        r'dataDirEnvironment\s*(?::[^=]+)?=\s*"([^"]+)"', RECORDER_MODEL
    )
    argument = _extract(r'dataDirArgument\s*(?::[^=]+)?=\s*"([^"]+)"', RECORDER_MODEL)
    assert environment == "ONOATS_DATA_DIR"
    assert argument == "--data-dir"
    assert cli.count('"--data-dir"') >= 2
    assert "environment[Self.dataDirEnvironment]" in swift
    for command in ("stop", "flush"):
        assert re.search(
            rf'"{command}",\s*"--data-dir",\s*directory\.path,\s*'
            r'"--expected-pid",\s*String\([^)]*\.pid\),\s*'
            r'"--expected-start-epoch",\s*String\([^)]*\.startEpoch\)',
            swift,
        )


def test_invalid_category_machine_tag_matches_swift():
    """The GUI may branch only on the CLI's stable tag, never its prose."""
    from onoats.categories import INVALID_CATEGORY_ERROR_TAG

    swift = _extract(
        r'invalidCategoryErrorTag\s*(?::[^=]+)?=\s*"([^"]+)"', RECORDER_MODEL
    )
    assert swift == INVALID_CATEGORY_ERROR_TAG


def test_swift_telemetry_consumer_has_no_network_probe():
    for path in (UI_TELEMETRY, RECORDER_MODEL):
        text = path.read_text(encoding="utf-8")
        assert "URLSession" not in text, path
        assert "NWConnection" not in text, path


def test_recorder_model_delegates_system_and_record_parsing_subsystems():
    model = RECORDER_MODEL.read_text(encoding="utf-8")
    records = RECORDER_RECORDS.read_text(encoding="utf-8")
    system_ops = RECORDER_SYSTEM_OPS.read_text(encoding="utf-8")
    assert "final class RecorderModel" in model
    assert "protocol SystemOps" not in model
    assert "final class NativeSystemOps" not in model
    assert "JSONDecoder" not in model and "JSONSerialization" not in model
    assert "enum RecorderRecordReader" in records
    assert "protocol SystemOps" in system_ops


def test_unused_ui_telemetry_compatibility_facade_is_absent():
    assert not (REPO / "src/onoats/ui_telemetry_contract.py").exists()


def test_menu_bar_uses_distinct_template_images_for_every_recorder_state():
    """The native template glyph and its accessibility description share the
    panel's displayed recorder state.
    """
    app = MENU_BAR_APP.read_text(encoding="utf-8")
    status = MENU_BAR_APP.with_name("MenuBarStatus.swift").read_text(encoding="utf-8")
    assert "MenuBarStatus(" in app and "state: model.displayState" in app
    assert "Image(nsImage: status.image())" in app
    assert "OnoatsHeader" not in app
    assert "OnoatsMenuBarTemplate" in status
    assert re.search(r"\.isTemplate\s*=\s*true", status)
    assert "image.accessibilityDescription = accessibilityLabel" in status
    for glyph in ("idle", "busy", "recording", "warning", "failed"):
        assert f'case {glyph} = "{glyph.title()}"' in status


# --- window-style recording panel contracts (menu-bar Phase 6) ------------


def _panel_sources() -> tuple[str, str, str]:
    assert RECORDING_PANEL.is_file(), "RecordingPanelView.swift is missing"
    assert SETTINGS_PANEL.is_file(), "SettingsPanelView.swift is missing"
    return (
        MENU_BAR_APP.read_text(encoding="utf-8"),
        RECORDING_PANEL.read_text(encoding="utf-8"),
        SETTINGS_PANEL.read_text(encoding="utf-8"),
    )


def test_menu_bar_opens_window_style_fixed_width_recording_panel():
    app, _, _ = _panel_sources()
    assert ".menuBarExtraStyle(.window)" in app
    assert re.search(r"ControlPanelRoot\s*\(", app)
    assert re.search(r"RecordingPanelView\s*\(", app)
    width = re.search(r"\.frame\s*\(\s*width:\s*(\d+(?:\.\d+)?)", app)
    assert width, "the shared panel must declare a stable fixed width"
    assert 280 <= float(width.group(1)) <= 480


def test_recording_panel_keeps_primary_actions_and_live_distinctions_visible():
    _, recording, _ = _panel_sources()
    for label in (
        "Start",
        "Stop",
        "Seminar",
        "Flush",
        "Me",
        "Them",
        "No signal",
        "STT",
        "Category unavailable",
        "started outside the menu bar",
        "Recording to:",
        "Next recording:",
    ):
        assert label in recording, f"main panel lost {label!r}"

    running = recording.split("case .running(let ours):", 1)[1].split(
        "case .starting:", 1
    )[0]
    assert re.search(
        r'HStack\s*\([^)]*\)\s*\{\s*Button\("Flush"\).*'
        r"\.buttonStyle\(\.bordered\).*Spacer\([^)]*\).*"
        r'Button\("Stop Recording",',
        running,
        re.DOTALL,
    ), "Flush must be a bordered button on the left, separated from Stop"

    # Start/Stop stay prominent; Flush shares the recording action row as the
    # secondary action. Enablement remains tied to the model authorities.
    for action in ("start", "stop"):
        assert f".buttonStyle(PanelActionStyle(action: .{action}))" in recording
    assert ".frame(maxWidth: .infinity)" in recording
    assert re.search(r"\.disabled\s*\(\s*!model\.canStart\s*\)", recording)
    assert ".disabled(launch.isQuitPending)" in recording
    # Stop of a recorder that the app did not start, and Flush, run the CLI.
    assert (
        ".disabled(model.stopRequested || (!ours && !model.cliAvailable))" in recording
    )
    assert ".disabled(!model.cliAvailable)" in recording
    assert "model.categoryUnavailable" in recording
    assert "model.activeDataDirDisplay" in recording
    assert "model.nextDataDirDisplay" in recording
    assert "model.aggregateStt" in recording
    assert "model.meStt" in recording and "model.themStt" in recording
    assert "model.transcriptPreview" in recording


def test_phase8_panel_identity_seminar_switch_and_activity_wording_are_explicit():
    _, recording, _ = _panel_sources()
    assert 'Text("Oats")' in recording
    assert 'Text("Organized Transcript System")' in recording
    assert 'accessibilityLabel("Oats - Organized Transcript System")' in recording
    assert 'Image("OnoatsHeader"' not in recording, (
        "transparent bitmap bounds must not determine the panel header layout"
    )

    assert "Toggle(isOn: $model.seminarMode)" in recording
    assert 'Text("Applies to the next recording")' in recording
    assert "RoundedRectangle" in recording
    assert "systemImage:" in recording
    assert 'accessibilityHint("Applies to the next recording only")' in recording

    for label in ('"Signal"', '"Silent"', '"No signal"', '"Unavailable"'):
        assert label in recording
    assert re.search(r"activity\.level\s*>\s*0", recording), (
        "fresh zero must render Silent rather than Signal"
    )


def test_settings_panel_preserves_every_existing_control_and_diagnostics():
    app, _, settings = _panel_sources()
    assert re.search(r"SettingsPanelView\s*\(", app)
    for label in (
        "Microphone",
        "System output",
        "Open config.toml",
        "Data Directory",
        "transcript preview",
        "Diagnostics",
        "Open Log",
        "Show Logs Folder",
        "CLI",
        "Active",
        "Next recording",
        "Quit Onoats",
        "Stop & Quit Onoats",
        "Changes apply on next Start",
    ):
        assert label in settings, f"settings panel lost {label!r}"

    assert "model.openLog" in settings
    assert "model.showLogsFolder" in settings
    assert "model.openConfig" in settings
    assert "model.chooseDataDir" in settings
    assert "model.setTranscriptPreviewEnabled" in settings
    # The service picker lives in the shared choices view, which Settings hosts.
    assert "SttChoicesView(choices: model.sttChoices" in settings
    choices_view = (
        REPO / "native" / "onoats-menubar" / "Sources" / "SttChoicesView.swift"
    ).read_text(encoding="utf-8")
    assert "Configured service" in choices_view
    assert "pickService" in choices_view

    # The panel edits `[stt].ws_host` and `[stt].ws_port` (through the choices
    # sink) and shows a note for `ws_socket`, `ws_uri`, `STT_WS_*` and
    # `launchd_label`; it never edits those, and the panel file itself names
    # no endpoint key.
    forbidden = ("ws_socket", "ws_uri", "ws_host", "ws_port", "endpoint editor")
    assert not any(value in settings for value in forbidden)


def test_next_start_caption_is_scoped_to_deferred_configuration_controls():
    _, _, settings = _panel_sources()
    audio = settings.index('GroupBox("Audio")')
    speech = settings.index('GroupBox("Speech to text")')
    storage = settings.index('GroupBox("Storage and privacy")')
    diagnostics = settings.index('Button("Diagnostics')

    # Two call sites plus the shared caption declaration: STT and storage are
    # deferred recorder configuration, while microphone and preview apply now.
    assert settings.count("appliesNextStart") == 3
    assert "appliesNextStart" not in settings[audio:speech]
    assert settings[speech:storage].count("appliesNextStart") == 1
    assert settings[storage:diagnostics].count("appliesNextStart") == 1
    assert "Microphone changes set the macOS system default input" in settings
    assert "Transcript preview visibility updates immediately" in settings


def test_panel_keyboard_focus_and_icon_accessibility_contracts_are_explicit():
    app, recording, settings = _panel_sources()
    combined = app + recording + settings
    assert ".onExitCommand" in app
    assert ".focused(" in combined
    assert "FocusState" in combined
    assert ".defaultAction" in recording
    assert re.search(r"\.accessibilityLabel\s*\(", combined)
    assert re.search(r"\.help\s*\(", combined)
    for action in ("Start", "Stop", "Seminar", "Flush", "Settings", "Back"):
        assert action in combined, f"focusable action {action!r} is absent"


def test_warning_region_is_bounded_and_panel_does_not_render_log_contents():
    _, recording, settings = _panel_sources()
    assert "hintCaptionLines" in recording
    # `testNoticeTakesItsOwnHeight` checks the height that the text really gets.
    cap = re.search(
        r"CappedHeight\s*\(\s*limit:\s*(\d+)\s*\)\s*\{\s*ScrollView", recording
    )
    assert cap, "warning/failure text must scroll inside a bounded height"
    assert 28 <= int(cap.group(1)) <= 160
    assert re.search(r"\.fixedSize\s*\(\s*horizontal:\s*false", recording)

    combined = recording + settings
    forbidden = (
        "String(contentsOf:",
        "readToEnd",
        "readDataToEndOfFile",
        "TextEditor(",
        "logTail",
        "logContents",
    )
    assert not any(token in combined for token in forbidden), (
        "the panel may open logs but must never read or render their contents"
    )


def test_warning_log_actions_preserve_owned_external_distinction():
    _, recording, _ = _panel_sources()
    assert "model.canOpenLogForCurrentSurface" in recording
    assert "Log not captured (started outside the menu bar)" in recording
    assert re.search(r"if\s+model\.canOpenLogForCurrentSurface", recording)
    assert "model.seminarConfigurationFailure" in recording
    assert "Seminar needs 'seminars' in config.toml [categories]" in recording


def test_system_ops_protocol_stays_main_actor_isolated():
    """An attribute separated from its declaration silently binds to the next one.

    A doc comment and a helper type once landed between `@MainActor` and
    `protocol SystemOps`, which moved the isolation onto the helper.
    """
    source = (REPO / "native/onoats-menubar/Sources/RecorderSystemOps.swift").read_text(
        encoding="utf-8"
    )
    assert re.search(
        r"^@MainActor\nprotocol SystemOps: AnyObject \{", source, re.MULTILINE
    )
    assert not re.search(r"^@MainActor\n(?:///.*\n)*enum ", source, re.MULTILINE)


def test_capturer_start_hold_fits_inside_the_supervisor_socket_wait():
    """MicCapture.start() can hold the capturer for up to halInitCapSec (first
    CoreAudio call) plus startTimeoutSec (first bind) BEFORE the sockets exist.
    The supervisor only outlasts that because `waiting-for-permission` extends
    its 10 s socket wait by _PERMISSION_WAIT_EXTRA_SEC; if the event moved after
    `micCapture.start()` or the extension shrank, the supervisor would kill the
    capturer before its own loud 60 s failure."""
    from onoats.cli import _PERMISSION_WAIT_EXTRA_SEC, _SOCKET_WAIT_TIMEOUT_SEC

    sources = REPO / "native" / "onoats-capturer" / "Sources"
    # _extract fails the test if either constant disappears.
    hal_cap = float(
        _extract(r"static let halInitCapSec = ([0-9.]+)", sources / "MicCapture.swift")
    )
    bind_bound = float(
        _extract(
            r"static let startTimeoutSec = ([0-9.]+)", sources / "MicCapture.swift"
        )
    )
    assert hal_cap + bind_bound < _SOCKET_WAIT_TIMEOUT_SEC + _PERMISSION_WAIT_EXTRA_SEC

    main_swift = (sources / "main.swift").read_text(encoding="utf-8")
    # Column-0 statements only: a helper defined above but called later would
    # not count as the top-level emit.
    emit = re.search(
        r'^emitEvent\(\s*"waiting-for-permission"', main_swift, re.MULTILINE
    )
    start = re.search(r"^\s*try micCapture\.start\(\)", main_swift, re.MULTILINE)
    assert emit and start
    emit_pos, start_pos = emit.start(), start.start()
    assert emit_pos < start_pos, (
        "waiting-for-permission must be announced before micCapture.start(), "
        "which can hold up to halInitCapSec + startTimeoutSec"
    )


def test_sigpipe_is_ignored_before_the_first_stderr_write():
    """A closed stderr pipe must not kill the capturer: SIGPIPE is ignored
    before the first log or startup mark writes to stderr."""
    main_swift = (
        REPO / "native" / "onoats-capturer" / "Sources" / "main.swift"
    ).read_text(encoding="utf-8")
    ignore = re.search(r"^signal\(SIGPIPE, SIG_IGN\)", main_swift, re.MULTILINE)
    assert ignore
    # No top-level stderr write (log, event or startup mark) may precede it.
    # Calls inside helper bodies are indented, so column 0 selects load-time code.
    early = re.search(
        r"^(?:logLine|emitEvent|StartupClock\.mark|fail)\(",
        main_swift[: ignore.start()],
        re.MULTILINE,
    )
    assert early is None, "a top-level stderr write precedes signal(SIGPIPE, SIG_IGN)"
    assert re.search(r"^StartupClock\.mark\(", main_swift, re.MULTILINE)


def test_audio_device_monitor_registers_removable_coreaudio_listeners():
    """On macOS 27 `AudioObjectRemovePropertyListenerBlock` returns noErr and
    leaves the block registered (measured against a live HAL), so a `stop()` or
    a re-registration after a coreaudiod restart built on it stacks listeners.
    The monitor must use the C-proc API, whose removal does stop deliveries.
    The Swift harness runs with `observeSystem: false`, so only this pin sees it.
    """
    swift = AUDIO_DEVICES.read_text(encoding="utf-8")
    code = "\n".join(
        line for line in swift.splitlines() if not line.lstrip().startswith("//")
    )
    assert "AudioObjectAddPropertyListener(" in code
    assert "AudioObjectRemovePropertyListener(" in code
    assert "PropertyListenerBlock" not in code


# ---------------------------------------------------------------------------
# status --json --app-view: the Python mirror of the app's rules
# (onoats.app_view / onoats.effective) against the Swift sources.
# ---------------------------------------------------------------------------

CONFIG_STORE = REPO / "native" / "onoats-menubar" / "Sources" / "ConfigStore.swift"
MENU_BAR_INFO_PLIST = REPO / "native" / "onoats-menubar" / "Info.plist"
MENU_BAR_SOURCES = REPO / "native" / "onoats-menubar" / "Sources"
CONFIG_READ_HARNESS = (
    REPO / "native" / "onoats-menubar" / "Tests" / "ConfigStoreReadHarness.swift"
)


def test_app_view_bundle_id_matches_menu_bar_info_plist():
    from onoats.app_view import APP_BUNDLE_ID

    swift = _extract(
        r"<key>CFBundleIdentifier</key>\s*<string>([^<]+)</string>",
        MENU_BAR_INFO_PLIST,
    )
    assert swift == APP_BUNDLE_ID


def test_app_view_cli_path_order_matches_swift():
    from onoats import app_view

    installer = (MENU_BAR_SOURCES / "RuntimeInstaller.swift").read_text("utf-8")
    cli = re.search(r"(?s)struct OnoatsCLI\b.*?\n}\n", installer).group(0)
    assert f'defaultsKey = "{app_view.CLI_PATH_KEY}"' in cli
    managed = re.search(r'managedRelative =\s*"([^"]+)"', cli)
    assert managed and managed.group(1) == app_view.MANAGED_CLI_RELATIVE
    assert f'rootRelative = "{app_view.MANAGED_ROOT_RELATIVE}"' in installer
    assert f'completeMarker = "{app_view.MANAGED_COMPLETE_MARKER}"' in installer
    # An empty override is unset, and a set one is not trimmed.
    assert "!explicit.isEmpty" in cli and "trimming" not in cli
    # The app picks no CLI by itself: no source names the shim's folder.
    for path in sorted(MENU_BAR_SOURCES.glob("*.swift")):
        code = re.sub(r"(?m)//.*$", "", path.read_text(encoding="utf-8"))
        assert app_view.DEFAULT_CLI_RELATIVE not in code, path.name


def test_install_cli_installs_where_app_view_says():
    from onoats.app_view import CLI_PATH_KEY, DEFAULT_CLI_RELATIVE

    makefile = (REPO / "native" / "Makefile").read_text(encoding="utf-8")
    assert f"CLI_SHIM := $(HOME)/{DEFAULT_CLI_RELATIVE}\n" in makefile
    recipe = re.search(r"(?m)^install-cli:\n((?:\t.*\n)+)", makefile).group(1)
    # Without it uv puts the command where the user's own uv settings say.
    folder = DEFAULT_CLI_RELATIVE.rpartition("/")[0]
    assert f'UV_TOOL_BIN_DIR="$(HOME)/{folder}" uv tool install' in recipe
    assert f'write $(BUNDLE_ID) {CLI_PATH_KEY} -string "$(CLI_SHIM)"' in recipe


def test_app_view_pinned_environment_matches_swift():
    from onoats import app_view

    source = RECORDER_MODEL.read_text(encoding="utf-8")
    pinned = re.findall(r'environment\["([A-Z_]+)"\]\s*=\s*"([^"]+)"', source)
    assert (app_view.PINNED_AUDIO_SOURCE, app_view.PINNED_AUDIO_SOURCE_VALUE) in pinned
    data_dir_env = _extract(
        r'dataDirEnvironment\s*(?::[^=]+)?=\s*"([^"]+)"', RECORDER_MODEL
    )
    assert data_dir_env == app_view.PINNED_DATA_DIR
    assert "environment[Self.dataDirEnvironment] = pinned.path" in source


def test_app_data_root_default_and_key_match_swift(tmp_path: Path):
    from onoats import effective

    body = _extract(
        r"(?s)static func resolveRecorderDirectory\(\) -> RecorderDirectory \{(.*?)\n    \}",
        RECORDER_MODEL,
    )
    lookup = re.search(
        r'ConfigStore\.readValuePresence\(path:\s*\["([^"]+)",\s*"([^"]+)"\]', body
    )
    default = _swift_default_recorder_directory()
    assert lookup and "RecorderRestartLocks.defaultDirectory(in: home)" in body
    assert lookup.groups() == ("storage", "data_dir")
    home = tmp_path / "home"
    root, note = effective.app_data_root(home=str(home))
    assert (root.value, root.source, note) == (
        str(home / default),
        "app-default",
        None,
    )
    cfg = home / ".config" / "onoats" / "config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('[storage]\ndata_dir = "~/elsewhere"\n', encoding="utf-8")
    root, _ = effective.app_data_root(home=str(home))
    assert root.value == str(home / "elsewhere")


def test_swift_whitespace_sets_are_category_zs_plus_tab():
    import unicodedata

    from onoats import effective

    zs = {chr(c) for c in range(0x10000) if unicodedata.category(chr(c)) == "Zs"}
    assert set(effective.SWIFT_WHITESPACES) == zs | {"\t"}
    assert set(effective.SWIFT_WHITESPACES_AND_NEWLINES) == (
        zs | {"\t"} | set("\n\x0b\x0c\r\x85\u2028\u2029")
    )


# (config text, section, key, value ConfigStore.readValue returns). Shared by the
# Python mirror (always) and the compiled Swift reader (macOS with swiftc).
_CONFIG_READ_VECTORS: list[tuple[str, str, str, str | None]] = [
    ('[storage]\ndata_dir = "~/x"\n', "storage", "data_dir", "~/x"),
    ('[storage]\r\ndata_dir = "/a"\r\n', "storage", "data_dir", "/a"),
    ("[ storage ]\ndata_dir=/raw # c\n", "storage", "data_dir", "/raw"),
    ("[storage]\ndata_dir = '/lit'\n", "storage", "data_dir", "'/lit'"),
    ('[storage]\ndata_dir = ""\n', "storage", "data_dir", None),
    ("[storage]\ndata_dir =\n", "storage", "data_dir", None),
    ('[storage]\ndata_dir = "unterminated\n', "storage", "data_dir", None),
    ('[storage]\ndata_dir = "esc\\"\n', "storage", "data_dir", None),
    ('[storage]\ndata_dir = "a\\"b\\\\c"\n', "storage", "data_dir", 'a"b\\c'),
    ('[storage]\ndata_dir = "trailing\\\\"\n', "storage", "data_dir", "trailing\\"),
    ('[storage]\ndata_dir = "\\u0041"\n', "storage", "data_dir", "u0041"),
    ('[storage]\ndata_dir = "/a#b" # c\n', "storage", "data_dir", "/a#b"),
    ("[storage]\ndata_dir = # only\n", "storage", "data_dir", None),
    ('[storage]\n# data_dir = "/c"\ndata_dir = "/d"\n', "storage", "data_dir", "/d"),
    ('[other]\ndata_dir = "/o"\n[storage]\n', "storage", "data_dir", None),
    ('[storage]\ndata_dir = "/1"\ndata_dir = "/2"\n', "storage", "data_dir", "/1"),
    ("[storage]\ndata_dir =\ndata_dir = /2\n", "storage", "data_dir", None),
    ("[storage]\n  data_dir   =   /sp  \n", "storage", "data_dir", "/sp"),
    ("[storage]\ndata_dir\n", "storage", "data_dir", None),
    ('[storage]\ndata_dir.sub = "/n"\n', "storage", "data_dir", None),
    ('[storage.x]\ndata_dir = "/n"\n', "storage", "data_dir", None),
    ('[storage]\ndata_dir = "/tab"\t\n', "storage", "data_dir", "/tab"),
    ('[\u00a0storage\u00a0]\ndata_dir = "/h"\n', "storage", "data_dir", "/h"),
    ('[storage]\n\u00a0data_dir\u00a0= "/k"\n', "storage", "data_dir", "/k"),
    ('[storage]\ndata_dir =\u00a0"/v"\n', "storage", "data_dir", "/v"),
    ("[storage]\ndata_dir = /raw\u00a0# c\n", "storage", "data_dir", "/raw"),
    ('\u3000[storage]\u3000\ndata_dir = "/i"\n', "storage", "data_dir", "/i"),
    ('[storage]\x1c\ndata_dir = "/fs"\n', "storage", "data_dir", None),
    ('[storage]\ndata_dir = "/fs"\x1c\n', "storage", "data_dir", "/fs"),
    ('[storage]\x0b\ndata_dir = "/vt"\n', "storage", "data_dir", "/vt"),
    ('[storage]\x0c\ndata_dir = "/ff"\n', "storage", "data_dir", "/ff"),
    ('[storage]\u2028data_dir = "/ls"\n', "storage", "data_dir", None),
    ('[storage]\ndata_dir = "/x"\u2028\n', "storage", "data_dir", "/x"),
    ("[storage]\ndata_dir = /x\x85\n", "storage", "data_dir", "/x"),
    ('\ufeff[storage]\ndata_dir = "/bom"\n', "storage", "data_dir", "/bom"),
    ('[storage]\ndata_dir = "/x\ufeff"\n', "storage", "data_dir", "/x\ufeff"),
    ('[stt]\nservice = "websocket"\n', "stt", "service", "websocket"),
    ('[stt] # mine\nservice = "deepgram"\n', "stt", "service", "deepgram"),
    ('stt.service = "deepgram"\n', "stt", "service", "deepgram"),
    (' stt . service="deepgram" # c\n[x]\n', "stt", "service", "deepgram"),
    ('stt.language = "de"\n', "stt", "service", None),
    ('[x]\nstt.service = "deepgram"\n', "stt", "service", None),
    ('stt.deepgram.service = "x"\n', "stt", "service", None),
    ('[stt]\n"service" = "deepgram"\n', "stt", "service", "deepgram"),
    ("[ 'stt' ]\n'service' = \"deepgram\"\n", "stt", "service", "deepgram"),
    ('"stt" . "service" = "deepgram"\n', "stt", "service", "deepgram"),
    ('[stt]\n"service\' = "deepgram"\n', "stt", "service", None),
    ('[stt]\n"" = "deepgram"\n', "stt", "service", None),
    ('[stt]\n"serv\\u0069ce" = "deepgram"\n', "stt", "service", "deepgram"),
    ('["st\\u0074"]\nservice = "deepgram"\n', "stt", "service", "deepgram"),
    ("[stt]\n'serv\\u0069ce' = \"deepgram\"\n", "stt", "service", None),
    ('[stt]\n"serv\\qce" = "deepgram"\n', "stt", "service", None),
    ('["stt.service"]\nservice = "x"\n', "stt", "service", None),
    ('[stt]\na = 1\n[[x]] # c\nservice = "no"\n', "stt", "service", None),
    ('[stt]\na = [\n  [1], # c\n]\nservice = "w"\n', "stt", "service", "w"),
]

# (config text, the line the service edit adds or replaces). ``None``: refused.
_SERVICE_WRITE_VECTORS: list[tuple[str, str | None]] = [
    ("", 'service = "deepgram"'),
    ('[stt]\nservice = "whisper"\n', 'service = "deepgram"'),
    ('[stt] # mine\nlanguage = "de"\n', 'service = "deepgram"'),
    ('[stt] # mine\nservice = "whisper"\n', 'service = "deepgram"'),
    ('stt.language = "de"\n', 'stt.service = "deepgram"'),
    ('stt.service = "whisper"\nstt.language = "de"\n', 'stt.service = "deepgram"'),
    ('a = 1\r\nstt.language = "de"\r\n[x]\r\nb = 2\r\n', 'stt.service = "deepgram"'),
    ('stt.deepgram.model = "nova-2"\n[x]\n', 'stt.service = "deepgram"'),
    ('stt.words = [\n  "a",\n]\n', 'stt.service = "deepgram"'),
    ('[stt.deepgram]\nmodel = "nova-2"\n', 'service = "deepgram"'),
    ('[x]\nstt.language = "de"\n', 'service = "deepgram"'),
    ('[stt]\n"service" = "whisper"\n', 'service = "deepgram"'),
    ("['stt'] # mine\n'language' = \"de\"\n", 'service = "deepgram"'),
    ('"stt".language = "de"\n', 'stt.service = "deepgram"'),
    ('[stt]\n"serv\\u0069ce" = "whisper"\n', 'service = "deepgram"'),
    ('[[x]]\nservice = "no"\n', 'service = "deepgram"'),
    ('stt = { service = "whisper" }\n', None),
]


@pytest.mark.parametrize(("text", "line"), _SERVICE_WRITE_VECTORS)
def test_service_edit_keeps_the_config_valid_and_changes_nothing_else(text, line):
    out = _swift_write_value(text, "stt", "service", "deepgram")
    if line is None:
        assert out is None
        return
    assert out is not None and line in out.split("\n")
    want = tomllib.loads(text)
    want.setdefault("stt", {})["service"] = "deepgram"
    assert tomllib.loads(out) == want


@pytest.mark.parametrize(("text", "section", "key", "expected"), _CONFIG_READ_VECTORS)
def test_read_app_config_value_matches_config_store_vectors(
    text: str, section: str, key: str, expected: str | None
):
    from onoats.effective import read_app_config_value

    assert read_app_config_value(text, section, key) == expected


def test_config_store_matches_the_shared_vectors(tmp_path: Path):
    """Run the real ``ConfigStore`` over the reader and writer vector tables."""
    if sys.platform != "darwin" or not shutil.which("swiftc"):
        pytest.skip("ConfigStore reader harness requires macOS swiftc")
    binary = tmp_path / "config-store-read"
    compile_result = subprocess.run(
        [
            "swiftc",
            "-parse-as-library",
            "-module-cache-path",
            str(tmp_path / "module-cache"),
            str(CONFIG_STORE),
            str(CONFIG_READ_HARNESS),
            "-o",
            str(binary),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert compile_result.returncode == 0, compile_result.stderr
    home = tmp_path / "home"
    home.mkdir()
    cases = tmp_path / "cases.json"
    cases.write_text(
        json.dumps(
            [{"text": t, "section": s, "key": k} for t, s, k, _ in _CONFIG_READ_VECTORS]
            + [
                {"text": t, "section": "stt", "key": "service", "value": "deepgram"}
                for t, _ in _SERVICE_WRITE_VECTORS
            ]
        ),
        encoding="utf-8",
    )
    from onoats import effective
    from onoats.config import config_toml_path

    expected = [e for _, _, _, e in _CONFIG_READ_VECTORS] + [
        _swift_write_value(t, "stt", "service", "deepgram")
        for t, _ in _SERVICE_WRITE_VECTORS
    ]
    texts = [v[0] for v in (*_CONFIG_READ_VECTORS, *_SERVICE_WRITE_VECTORS)]
    for raw in (None, " \t\n", str(home / "absolute"), "~/tilde", "relative"):
        env = {
            "PATH": "/usr/bin:/bin",
            "CFFIXED_USER_HOME": str(home),
            "HOME": str(home),
        }
        if raw is not None:
            env["XDG_CONFIG_HOME"] = raw
        result = subprocess.run(
            [str(binary), str(cases), str(home)],
            capture_output=True,
            text=True,
            env=env,
            cwd=home,
            timeout=60,
        )
        assert result.returncode == 0, (raw, result.stderr)
        swift = json.loads(result.stdout)
        mismatches = [
            (text, got, want)
            for text, got, want in zip(texts, swift, expected, strict=True)
            if got != want
        ]
        assert mismatches == []
        with effective.swapped_environ(env):
            python_config = home / config_toml_path()
        assert python_config.is_file()
        python_config.unlink()


# --- Settings: speech-to-text choices (SttLanguages / SttChoices) ---------------

STT_LANGUAGES = REPO / "native" / "onoats-menubar" / "Sources" / "SttLanguages.swift"
STT_CHOICES = REPO / "native" / "onoats-menubar" / "Sources" / "SttChoices.swift"
STT_CHOICES_MODEL = (
    REPO / "native" / "onoats-menubar" / "Sources" / "SttChoicesModel.swift"
)


def _swift_codes(block: str) -> list[str]:
    return re.findall(r'"([^"]+)"', block)


def test_swift_deepgram_language_table_matches_python():
    from onoats.stt.deepgram_models import DEEPGRAM_LANGUAGES

    text = STT_LANGUAGES.read_text(encoding="utf-8")
    body = re.search(
        r"static let deepgram: \[String: \[String\]\] = \[(.*?)\n    \]\n", text, re.S
    )
    assert body, "the Deepgram table was not found in SttLanguages.swift"
    swift: dict[str, list[str]] = {}
    for name, codes in re.findall(r'"([^"]+)":\s*\[([^\]]*)\]', body.group(1)):
        swift[name] = _swift_codes(codes)
    assert set(swift) == set(DEEPGRAM_LANGUAGES), (
        f"model families differ: {sorted(set(swift) ^ set(DEEPGRAM_LANGUAGES))}"
    )
    for name, codes in DEEPGRAM_LANGUAGES.items():
        assert set(swift[name]) == set(codes), f"{name}: language codes differ"
        assert len(swift[name]) == len(set(swift[name])), f"{name}: duplicate code"


def test_swift_whisper_language_table_and_cantonese_rule_match_python():
    from onoats.runtime import _WHISPER_LANGUAGES, _WHISPER_WITHOUT_CANTONESE

    text = STT_LANGUAGES.read_text(encoding="utf-8")
    codes = _swift_codes(
        _extract(r"static let whisperCodes: \[String\] = \[([^\]]*)\]", STT_LANGUAGES)
    )
    assert set(codes) == set(_WHISPER_LANGUAGES.values())
    assert len(codes) == len(set(codes))
    words = _swift_codes(
        _extract(r"static let whisperWithoutCantonese = \[([^\]]*)\]", STT_LANGUAGES)
    )
    for word in words:
        assert _WHISPER_WITHOUT_CANTONESE.search(word), word
    for name in (
        "tiny",
        "base",
        "small",
        "medium",
        "large-v1",
        "large-v2",
        "whisper-small-mlx",
    ):
        in_python = bool(_WHISPER_WITHOUT_CANTONESE.search(name))
        in_swift = any(re.search(rf"\b{re.escape(w)}\b", name) for w in words)
        assert in_python == in_swift, name
    for name in ("large-v3", "large-v3-turbo", "distil-large-v3"):
        assert not _WHISPER_WITHOUT_CANTONESE.search(name), name
        assert not any(re.search(rf"\b{re.escape(w)}\b", name) for w in words), name
    assert "yue" in text


def test_swift_defaults_and_locale_aliases_match_python():
    from onoats.runtime import _WHISPER_LANGUAGES
    from onoats.config import DEEPGRAM_DEFAULT_MODEL
    from onoats.stt.deepgram_models import DEEPGRAM_ANY_LANGUAGE

    assert (
        _extract(r'static let deepgramDefaultModel = "([^"]+)"', STT_LANGUAGES)
        == DEEPGRAM_DEFAULT_MODEL
    )
    raw = _extract(
        r"static let localeAliases: \[String: String\] = \[([^\]]*)\]", STT_LANGUAGES
    )
    aliases = dict(re.findall(r'"([^"]+)":\s*"([^"]+)"', raw))
    assert aliases
    for source, target in aliases.items():
        # Every alias lands on a code at least one service takes.
        assert target in DEEPGRAM_ANY_LANGUAGE or target in _WHISPER_LANGUAGES.values()
        # And the source is not itself a code of the service that would take it.
        assert source not in _WHISPER_LANGUAGES.values() or source == "nn"


def test_swift_model_names_match_python():
    """The published Whisper names and Deepgram families are the Python tables."""
    from onoats.config import _WHISPER_MODEL_NAMES
    from onoats.stt import deepgram_models

    block = _extract(
        r"static let whisperModelNames: Set<String> = \[((?:.|\n)*?)\n    \]",
        STT_LANGUAGES,
    )
    assert set(_swift_codes(block)) == set(_WHISPER_MODEL_NAMES)
    families = _swift_codes(
        _extract(r"static let deepgramFamilies = \[([^\]]*)\]", STT_LANGUAGES)
    )
    assert tuple(families) == deepgram_models._FAMILIES


_OWNER_NAMES = (
    "tiny large-v3 turbo distil-large-v3.5 base BASE nova-3 nova-3-general nova-2-meeting "
    "nova-3-medical nova-3-medical-general enhanced-general flux-general-en "
    "flux-general-multi-v1.2 flux-general flux-general-ct2 nova-3-ct2 large-v3-customer "
    "openai/whisper-large-v3 /models/x my-model mlx-community/whisper-tiny Nova-3 LARGE-V3"
).split()

_FILE_MODEL_CASES = [
    {"service": s, "stt": stt}
    for s in ("deepgram", "whisper")
    for stt in (
        {},
        {"model": "nova-3"},
        {"model": "large-v3"},
        {"model": "base"},
        {"model": "my-model"},
        {"model": "openai/whisper-large-v3"},
        {"model": "  nova-2  "},
        {"model": 7},
        {"model": "large-v3", "deepgram": {"model": "nova-3"}},
        {"model": "nova-3", "whisper": {"model": "turbo"}},
        {"deepgram": {"model": "nova-2"}, "whisper": {"model": ""}},
        {"model": "nova-3", "whisper": {"model": "   "}},
    )
]


def test_python_owner_and_file_model_cover_the_shared_vectors():
    """The vectors are meaningful: some names have an owner, some do not."""
    from onoats.config import stt_model_owner

    owners = {stt_model_owner(n) for n in _OWNER_NAMES}
    assert owners == {None, "whisper", "deepgram"}


def test_swift_model_ownership_matches_python(tmp_path: Path):
    """Run the app's `modelOwner` and `fileModel` over the same vectors as Python."""
    if sys.platform != "darwin" or not shutil.which("swiftc"):
        pytest.skip("model ownership harness requires macOS swiftc")
    from onoats.config import file_stt_model, stt_model_owner

    binary = tmp_path / "stt-model-owner"
    harness = (
        REPO / "native" / "onoats-menubar" / "Tests" / "SttModelOwnerHarness.swift"
    )
    compiled = subprocess.run(
        [
            "swiftc",
            "-parse-as-library",
            "-module-cache-path",
            str(tmp_path / "module-cache"),
            str(STT_LANGUAGES),
            str(harness),
            "-o",
            str(binary),
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert compiled.returncode == 0, compiled.stderr
    cases = [{"name": n} for n in _OWNER_NAMES] + _FILE_MODEL_CASES
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(cases), encoding="utf-8")
    result = subprocess.run(
        [str(binary), str(path)], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    swift = json.loads(result.stdout)
    want = [stt_model_owner(n) for n in _OWNER_NAMES] + [
        file_stt_model(c["stt"], c["service"]) for c in _FILE_MODEL_CASES
    ]
    mismatches = [
        (c, s, w) for c, s, w in zip(cases, swift, want, strict=True) if s != w
    ]
    assert mismatches == []


def test_swift_config_keys_match_the_python_readers():
    swift = STT_CHOICES.read_text(encoding="utf-8")
    for section, key in (
        ("stt", "service"),
        ("stt", "ws_host"),
        ("stt", "ws_port"),
        ("stt", "language"),
        ("stt", "diarization"),
    ):
        assert f'ConfigEdit(section: "{section}", key: "{key}"' in swift, (
            f"{section}.{key} not written"
        )
    from onoats.config import OnoatsConfig

    source = (REPO / "src" / "onoats" / "config" / "__init__.py").read_text(
        encoding="utf-8"
    )
    for key in ("ws_host", "ws_port", "language", "diarization", "service"):
        assert f'"{key}"' in source, f"[stt].{key} is no longer read"
    assert OnoatsConfig


def test_swift_true_words_match_python_diarization_values():
    from onoats.config import parse_diarization_value

    raw = _extract(r"static let trueWords = \[([^\]]*)\]", STT_CHOICES_MODEL)
    words = _swift_codes(raw)
    for word in words:
        assert parse_diarization_value(word) is True
        assert parse_diarization_value(word.upper()) is True
    for word in ("0", "false", "no", "off"):
        assert word not in words
        assert parse_diarization_value(word) is False
    assert set(words) == {"1", "true", "yes", "on"}


def test_swift_cli_commands_exist_in_the_python_parser():
    from onoats.cli import _build_parser

    parser = _build_parser()
    swift = STT_CHOICES.read_text(encoding="utf-8")
    # The top-level parser only names the commands; each subcommand parses its
    # own argv. The commands' own parsers are tested in their test files, so
    # here the names are checked against the registry and their help.
    assert {"deepgram-key", "diarizer"} <= set(
        parser._subparsers._group_actions[0].choices
    )
    from onoats import deepgram_key, diarizer_cmd

    for module, argv in (
        (deepgram_key, ["set"]),
        (deepgram_key, ["set", "--skip-check"]),
        (deepgram_key, ["status"]),
        (deepgram_key, ["remove"]),
        (diarizer_cmd, ["status", "--json"]),
        (diarizer_cmd, ["download"]),
    ):
        build = getattr(module, "build_parser", None) or getattr(module, "_parser")
        build().parse_args(argv)
    for literal in (
        '"deepgram-key", "set"',
        '"--skip-check"',
        '"deepgram-key", "remove"',
        '["deepgram-key", "status"]',
        '["diarizer", "status", "--json"]',
        '["diarizer", "download"]',
    ):
        assert literal in swift, literal


def test_swift_reads_every_key_of_the_diarizer_status_line(monkeypatch, capsys):
    """The app parses `schema`, `cached` and `extra_installed` by name."""
    import json

    from onoats import diarizer_cmd

    monkeypatch.setattr(
        "huggingface_hub.try_to_load_from_cache", lambda repo_id, filename: None
    )
    diarizer_cmd.main(["status", "--json"])
    line = json.loads(capsys.readouterr().out.strip())
    swift = STT_CHOICES.read_text(encoding="utf-8")
    for key in ("schema", "cached", "extra_installed"):
        assert key in line, key
        assert f'object["{key}"]' in swift, key


def test_swift_key_exit_codes_match_the_cli():
    from onoats import deepgram_key

    swift = STT_CHOICES.read_text(encoding="utf-8")
    pairs = {
        "exitRejected": getattr(deepgram_key, "EXIT_REJECTED", 3),
        "exitNotChecked": getattr(deepgram_key, "EXIT_UNCHECKED", 4),
        "exitUsage": getattr(deepgram_key, "EXIT_USAGE", 2),
    }
    for name, value in pairs.items():
        assert (
            int(_extract(rf"static let {name}: Int32 = (\d+)", STT_CHOICES)) == value
        ), name
    assert swift


def test_the_key_is_never_an_argument_or_an_environment_value_in_swift():
    swift = STT_CHOICES.read_text(encoding="utf-8")
    # The name appears only in comments and the doc line, never in code that
    # builds an environment or an argument.
    code = "\n".join(
        line for line in swift.splitlines() if not line.lstrip().startswith("//")
    )
    assert "DEEPGRAM_API_KEY" not in code.replace("`DEEPGRAM_API_KEY`", "")
    # The key is built into standard input and nowhere else.
    assert swift.count("secret + ") == 1
    assert "input: input" in swift


# --- the app's runtime installer ----------------------------------------------

RUNTIME_INSTALLER = (
    REPO / "native" / "onoats-menubar" / "Sources" / "RuntimeInstaller.swift"
)
UPDATE_MODEL = RECORDER_MODEL.with_name("UpdateModel.swift")
SPARKLE_UPDATER = RECORDER_MODEL.with_name("SparkleUpdater.swift")


@pytest.mark.parametrize(
    ("literal", "tracked"),
    [("consentHosts", "runtime-hosts.txt"), ("modelHosts", "model-hosts.txt")],
)
def test_consent_hosts_match_the_tracked_files(literal: str, tracked: str):
    raw = _extract(rf"static let {literal} = \[([^\]]+)\]", RUNTIME_INSTALLER)
    swift = re.findall(r'"([^"]+)"', raw)
    lines = (REPO / "native" / tracked).read_text(encoding="utf-8").splitlines()
    assert swift == lines
    assert lines and lines == sorted(set(lines))


def test_app_update_hosts_match_the_tracked_file():
    swift = re.findall(
        r'"([^"]+)"', _extract(r"static let hosts = \[([^\]]+)\]", UPDATE_MODEL)
    )
    tracked = (
        (REPO / "native" / "update-hosts.txt").read_text(encoding="utf-8").splitlines()
    )
    assert swift == tracked
    assert tracked == sorted(set(tracked))
    assert {"onoats.dev", "github.com", "release-assets.githubusercontent.com"} <= set(
        tracked
    )


def test_update_restart_lock_names_match_the_recorder():
    from onoats._vendor.session_queue import ACTIVE_DIR
    from onoats.runtime import LOCK_FILENAME

    assert (
        _extract(r'static let activeDirectoryName = "([^"]+)"', SESSION_PROCESS)
        == ACTIVE_DIR
    )
    assert (
        _extract(r'static let lockFileName = "([^"]+)"', SESSION_PROCESS)
        == LOCK_FILENAME
    )


def test_update_restart_lock_opens_descendants_through_directory_descriptors():
    acquire = _extract(
        r"(?ms)^    func acquire\((.*?)^    func revalidate\(", SESSION_PROCESS
    )
    flags = _extract(r"static let directoryFlags = (.+)", SESSION_PROCESS)
    assert flags == "O_SEARCH | O_NOFOLLOW | O_CLOEXEC"
    assert "let directoryFlags = Self.directoryFlags" in acquire
    operations = (
        "open(directory.path, directoryFlags)",
        "directoryIdentity(directoryFD)",
        "mkdirat(directoryFD, Self.activeDirectoryName,",
        "openat(directoryFD, Self.activeDirectoryName, directoryFlags)",
        "directoryIdentity(activeFD)",
        "openat(activeFD, Self.lockFileName,",
        "O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK",
        "fstat(fd, &record)",
        "Self.isCurrent(entry)",
    )
    positions = [acquire.index(operation) for operation in operations]
    assert positions == sorted(positions)


def test_update_restart_lock_flock_finishes_before_publishing_the_descriptor():
    acquire = _extract(
        r"(?ms)^    func acquire\((.*?)^    func revalidate\(", SESSION_PROCESS
    )
    publish = _extract(
        r"(?ms)^    private func retainWhileActive\((.*?)^    func release\(",
        SESSION_PROCESS,
    )
    assert "mutex." not in acquire
    assert "flock(" not in publish
    operations = (
        "defer { if !retainDescriptor { close(fd) } }",
        "guard flock(fd, LOCK_EX | LOCK_NB) == 0",
        "guard retainWhileActive(entry)",
        "retainDescriptor = true",
    )
    positions = [acquire.index(operation) for operation in operations]
    assert positions == sorted(positions)
    assert re.search(
        r"mutex\.withLock \{.*guard !released.*held\.append\(entry\)", publish, re.S
    )


def test_update_restart_resolves_folders_again_after_checking_legacy_pids():
    revalidate = _extract(
        r"(?ms)^    func revalidate\((.*?)^    private static func isCurrent\(",
        SESSION_PROCESS,
    )
    operations = (
        "Self.directories(paths)",
        "legacyBlocker(entry.directory)",
        "currentPaths = refreshPaths()",
        "guard let currentPaths else",
        "Self.directories(currentPaths)",
        "entries.allSatisfy(Self.isCurrent)",
    )
    positions = [revalidate.index(operation) for operation in operations]
    assert positions == sorted(positions)
    worker = _extract(
        r"(?ms)^    private func checkUpdateLocks\((.*?)^    nonisolated private static func legacyUpdateBlocker\(",
        RECORDER_MODEL,
    )
    operations = (
        "locks.revalidate(paths, refreshPaths: refreshPaths,",
        "let latest = blocker == nil ? resolve().verifiedURL : nil",
        "let failure = blocker ?? (latest == nil ? unknownFolder : nil)",
        "hop.submit",
        "let changed = configuredChanged ||",
    )
    positions = [worker.index(operation) for operation in operations]
    assert positions == sorted(positions)


def test_sparkle_adapter_owns_persisted_checks_and_disables_profile_before_start():
    source = SPARKLE_UPDATER.read_text(encoding="utf-8")
    assert re.search(r"\bstartingUpdater:\s*false\b", source)
    disable_profile = re.search(r"\.sendsSystemProfile\s*=\s*false\b", source)
    start_updater = re.search(r"\.startUpdater\(\)", source)
    assert (
        disable_profile
        and start_updater
        and disable_profile.end() < start_updater.start()
    )
    assert re.search(r"\.automaticallyChecksForUpdates\s*=", source)
    assert re.search(r"\.automaticallyChecksForUpdates\b(?!\s*=)", source)
    owners = {
        path.name
        for path in RECORDER_MODEL.parent.glob("*.swift")
        if re.search(r"(?m)^import Sparkle\b", path.read_text(encoding="utf-8"))
    }
    assert owners == {"SparkleUpdater.swift"}


def test_runtime_addons_match_services_groups_and_bundled_files():
    """Service -> `.addons` name -> requirements file -> dependency group."""
    from onoats.runtime import VALID_STT_SERVICES

    swift = RUNTIME_INSTALLER.read_text(encoding="utf-8")
    addons = _swift_string_enum_raw_values(swift, "RuntimeAddon")
    assert '"requirements-\\(rawValue).txt"' in swift
    assert "-> RuntimeAddon? { RuntimeAddon(rawValue: service) }" in swift
    assert addons == {"whisper"}
    assert addons < set(VALID_STT_SERVICES)

    groups = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))[
        "dependency-groups"
    ]
    default = {"runtime-base", "runtime-diarization"}
    assert {g for g in groups if g.startswith("runtime-")} == default | {
        f"runtime-{name}" for name in addons
    }
    exports = {p.name for p in (REPO / "native").glob("requirements-*.txt")}
    assert exports == {"requirements-runtime.txt"} | {
        f"requirements-{name}.txt" for name in addons
    }
    makefile = (REPO / "native" / "Makefile").read_text(encoding="utf-8")
    named = set(re.findall(r'"([\w-]+\.txt)"', swift)) | {
        f"requirements-{name}.txt" for name in addons
    }
    assert named == exports | {
        "runtime-build-constraints.txt",
        "runtime-sdist-allow.txt",
    }
    for name in named:
        assert name in makefile
    for name in addons:
        head = (REPO / "native" / f"requirements-{name}.txt").read_text()[:400]
        assert f"--only-group runtime-{name} " in head


def test_only_the_debug_build_asks_an_older_cli_for_its_model():
    swift = (
        REPO / "native" / "onoats-menubar" / "Sources" / "CommandLineChecks.swift"
    ).read_text(encoding="utf-8")
    assert re.findall(r"#if DEBUG_INSTALLER\n(.*?)#else\n(.*?)#endif", swift, re.S) == [
        tuple(
            f'    nonisolated static let modelCommandVersion = "{version}"\n    '
            for version in ("1.8.0", "1.9.0")
        )
    ]
    assert swift.count("static let modelCommandVersion") == 2


def test_only_the_debug_build_can_install_a_local_wheel():
    swift = RUNTIME_INSTALLER.read_text(encoding="utf-8")
    seam = re.search(r"#if DEBUG_INSTALLER\n(.*?)#endif", swift, re.DOTALL)
    assert seam is not None
    outside = swift.replace(seam.group(0), "")
    for word in ("--no-index", "--find-links", "ONOATS_INSTALL_FIND_LINKS"):
        assert word in seam.group(1)
        assert word not in outside


def test_the_folder_picker_knows_the_control_socket_limit():
    from onoats import control_socket

    source = (REPO / "native/onoats-menubar/Sources/RecorderModel.swift").read_text()
    place = re.search(r'controlSocketPath = "([^"]+)"', source)
    limit = re.search(r"maxSocketPathBytes = (\d+)", source)
    assert place and limit
    folder = Path("/x")
    assert str(control_socket.control_socket_path(folder)) == f"/x{place[1]}"
    assert int(limit[1]) == control_socket._DARWIN_SUN_PATH_BYTES
