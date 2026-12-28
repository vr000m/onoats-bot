"""``onoats init`` — guided first-run setup.

Writes a consolidated ``$XDG_CONFIG_HOME/onoats/config.toml`` plus a
``0600 secrets.env`` (STT secrets only — never the repo). Idempotent: re-running
re-reads the existing config and offers the current values as defaults.

Interactive flow (a TTY with no scripted flags):
  1. Devices    — enumerate + pick Me (mic) and Them (system/loopback) input
                  devices, reusing ``onoats.config.audio_devices``. Validates
                  16 kHz support, rejects the same device for both, warns when
                  no loopback-looking device is present.
  2. STT        — choose **local vs hosted FIRST**, then configure:
                  local  → Whisper-MLX OR the stt_server websocket socket;
                  hosted → Deepgram + API key.
                  Then run the existing reachability/preflight.
  3. Categories — define the set (default ``uncategorized``).
  4. Speakers   — Me name / Them label (render-only display labels).
  5. Secrets    — capture STT secrets → ``0600 secrets.env`` (NO LLM keys).
  6. Dictionary — seed ``dictionary.txt`` (import existing or start empty).
  7. Write      — ``config.toml`` with [devices] [stt] [speakers] [categories]
                  [tuning].

Non-interactive flow (``--categories`` / ``--mic`` / ``--system`` / ``--stt`` /
``--me-name`` … supplied, or a non-TTY stdin) writes a valid config headlessly
and never blocks on input.

Env vars still override the written file at runtime (precedence unchanged):
process env > config.toml/secrets.env > built-in default.
"""

from __future__ import annotations

import argparse
import io
import os
import re
import shutil
import sys
import tempfile
import tomllib
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path

from onoats._install_advice import install_advice
from onoats.config import (
    ConfigError,
    ConfigTableError,
    KNOWN_STT_SERVICES,
    OnoatsConfig,
    _DEFAULTS,
    _read_secrets,
    DEEPGRAM_DEFAULT_MODEL,
    STT_MODEL_SERVICES,
    TABLE_SECTIONS,
    config_toml_path,
    file_stt_model,
    load_config,
    normalize_launchd_label,
    device_or_none,
    parse_diarization_value,
    parse_idle_remint_sec,
    parse_other_speaker_sec,
    secrets_env_path,
    shown_stt_service,
)

# --- STT backend identifiers written into config.toml [stt].service ---------
# "local" splits into "whisper" (MLX/CPU) or "websocket" (stt_server socket);
# "hosted" maps to "deepgram".
_LOCAL_WHISPER = "whisper"
_LOCAL_WEBSOCKET = "websocket"
_HOSTED_DEEPGRAM = "deepgram"

# [stt] keys in seconds that a rerun carries over, with the runtime reader's parser.
_CARRIED_DIARIZATION_SEC = {
    "diarization_idle_remint_sec": parse_idle_remint_sec,
    "diarization_other_speaker_sec": parse_other_speaker_sec,
}


# ---------------------------------------------------------------------------
# Small IO helpers (interactive) — all guarded by an explicit interactive flag
# ---------------------------------------------------------------------------


def _prompt(text: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default else ""
    try:
        raw = input(f"{text}{suffix}: ").strip()
    except (EOFError, KeyboardInterrupt):
        raw = ""
    return raw or (default or "")


def _confirm(text: str, default: bool = True) -> bool:
    d = "Y/n" if default else "y/N"
    raw = _prompt(f"{text} ({d})")
    if not raw:
        return default
    return raw.lower().startswith("y")


# ---------------------------------------------------------------------------
# Device enumeration (reuses onoats.config.audio_devices)
# ---------------------------------------------------------------------------


def _enumerate_inputs() -> list[tuple[int, str, int]]:
    """``[(index, name, default_rate), ...]`` for every input that can be recorded.

    Imported lazily so ``onoats init --help`` never imports pyaudio.
    """
    import pyaudio

    from onoats.config.audio_devices import _usable_inputs

    pa = pyaudio.PyAudio()
    try:
        return _usable_inputs(pa)
    finally:
        pa.terminate()


_LOOPBACK_HINTS = ("blackhole", "loopback", "soundflower", "aggregate", "vb-cable")


def _looks_like_loopback(name: str) -> bool:
    low = name.casefold()
    return any(h in low for h in _LOOPBACK_HINTS)


def _given_device(
    existing: OnoatsConfig, key: str, flag: str | int | None, *, use_env: bool
) -> tuple[str | int | None, str]:
    """The device given for ``key``, and the setting that gave it.

    A flag, else the environment (only with ``use_env``), else the config FILE. A name
    or an index is kept as written, an index as a number: the recorder reads both. The
    file can also hold a value of another type, which names no device and is dropped
    with a note.
    """
    from onoats.config.audio_devices import _device_setting

    if flag is not None:
        return flag, f"--{key}"
    value, source = existing.file_device(key), "from config"
    if use_env:
        value = getattr(existing, f"{key}_device")
        source = getattr(existing, f"{key}_device_source")
    device = device_or_none(value)
    if device is None and value is not None:
        print(
            f"  note: [devices].{key} is neither a device name nor an index, so it is "
            "not carried into the regenerated config.toml."
        )
    return device, _device_setting(key, source)


def _checked_device(
    key: str, device: str | int | None, setting: str
) -> tuple[str | int | None, int | None]:
    """``device`` and its index if it can be used; else neither, and a note."""
    if device is None:
        return None, None
    from onoats.config.audio_devices import validate_audio_device

    index = validate_audio_device(device, setting)
    if index is None:
        print(f"  note: [devices].{key} is left unset.")
        return None, None
    return device, index


def _same_device(mic_setting: str, system_setting: str, device: str | int) -> str:
    """The text that two settings name one device; it says which settings."""
    from onoats.config.audio_devices import _shown_name

    return f"{mic_setting} and {system_setting} are the same device ({_shown_name(device)})"


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------


def _pick_devices_interactive(
    inputs: list[tuple[int, str, int]],
    default_mic: str | int | None,
    default_system: str | int | None,
    mic_setting: str,
    system_setting: str,
) -> tuple[str | int | None, str | int | None]:
    """Interactive Me/Them device selection. Returns (mic, system), names or indexes.

    ``mic_setting`` and ``system_setting`` say what gave the defaults. A device that cannot be used now is written all the same, with a note: it may only
    be unplugged.
    """
    from onoats.config.audio_devices import (
        _coerce_device_query,
        _shown_name,
        name_leads_to,
        validate_audio_device,
    )

    print("\n--- Audio devices ---")
    for idx, name, rate in inputs:
        flag = " [loopback?]" if _looks_like_loopback(name) else ""
        print(f"  [{idx}] {_shown_name(name)} ({rate} Hz){flag}")

    if not any(_looks_like_loopback(n) for _, n, _ in inputs):
        # Device pickers configure the PortAudio path only; the native socket
        # path (macOS 14.4+) captures system audio without any loopback driver.
        print(
            "  NOTE: no system-loopback device detected (e.g. BlackHole). "
            "On the PortAudio path, 'Them' capture needs one. On macOS 14.4+ "
            "prefer the native capture path instead — AUDIO_SOURCE=socket, "
            "no loopback driver required (see native/README.md)."
        )

    def _ask(
        label: str, default: str | int | None, setting: str
    ) -> tuple[str | int | None, str]:
        """The device, and what gave it: ``setting`` if the default is kept."""
        shown = "" if default is None else _shown_name(default)
        suffix = f" [{shown}]" if shown else ""
        choice = _prompt(f"Select {label} device (index or name){suffix}")
        # The default's name as it is shown can be what finds another device.
        real = any(choice.casefold() in str(name).casefold() for _, name, _ in inputs)
        kept = not choice or (choice == shown and not real)
        device, given_by = (default, setting) if kept else (choice, label)
        index = _coerce_device_query(device)
        if not isinstance(index, int):
            return device, given_by
        for i, name, _ in inputs:
            if i == index:
                return (name if name_leads_to(inputs, i) else i), given_by
        if not kept:
            print(f"  invalid index {index}, keeping {shown or 'none'}")
        return default, setting

    def _pick(
        key: str, label: str, default: str | int | None, setting: str
    ) -> tuple[str | int | None, str | int | None]:
        """The device to write, and its index; one that has none now stands for itself."""
        device, given_by = _ask(label, default, setting)
        if device is None:
            return None, None
        index = validate_audio_device(device, given_by)
        if index is None:
            print(f"  note: it is written to [devices].{key} all the same.")
            return device, _coerce_device_query(device)
        return device, index

    mic, mic_index = _pick("mic", "Me (microphone)", default_mic, mic_setting)
    system, system_index = _pick(
        "system", "Them (system/loopback)", default_system, system_setting
    )
    while system is not None and mic_index == system_index:
        print(
            f"  ERROR: Me and Them resolved to the same device ({_shown_name(mic)}). "
            "Choose separate devices."
        )
        system, system_index = _pick(
            "system", "Them (system/loopback) — pick a DIFFERENT device", None, ""
        )
    for device in (mic, system):
        if any(i == device for i, _, _ in inputs):
            print(
                f"  note: the name of [{device}] does not lead to this device alone, so "
                "its number is saved. The number can change when a device is connected "
                "or removed."
            )
    return mic, system


def _configure_stt_interactive(
    existing: dict, models: dict[str, str]
) -> tuple[dict, dict]:
    """Interactive STT setup. Returns (stt_table, secrets_to_write)."""
    print("\n--- Speech-to-text ---")
    local = _confirm(
        "Use LOCAL speech-to-text (no cloud)? Yes = Whisper/stt_server, No = hosted Deepgram",
        default=True,
    )
    stt: dict = {}
    secrets: dict = {}
    if local:
        use_ws = _confirm(
            "Use the local stt_server websocket (vs in-process Whisper-MLX)?",
            default=False,
        )
        if use_ws:
            stt["service"] = _LOCAL_WEBSOCKET
            sock = _prompt(
                "stt_server Unix socket path (blank = ws_host/ws_port or STT_WS_* env, else "
                "a live legacy stt.sock, else 127.0.0.1:9565)",
                existing.get("ws_socket"),
            )
            if sock:
                stt["ws_socket"] = sock
        else:
            stt["service"] = _LOCAL_WHISPER
            model = _prompt(
                "Whisper model (blank = large-v3-turbo on MLX / base on CPU)",
                models.get(_LOCAL_WHISPER),
            )
            if model:
                stt[_LOCAL_WHISPER] = {"model": model}
        # Every backend uses the language, but only the `local` branch prompts.
        lang = _prompt(
            "STT language (blank = en, 'auto' = detect)",
            existing.get("language"),
        )
        if lang:
            stt["language"] = lang
    else:
        stt["service"] = _HOSTED_DEEPGRAM
        model = _prompt(
            f"Deepgram model (blank = {DEEPGRAM_DEFAULT_MODEL})",
            models.get(_HOSTED_DEEPGRAM),
        )
        if model:
            stt[_HOSTED_DEEPGRAM] = {"model": model}
        key = _prompt("Deepgram API key (stored 0600 in secrets.env)")
        if key:
            secrets["DEEPGRAM_API_KEY"] = key
        # Not prompted for here: carry an existing value forward so a rerun or
        # a backend switch doesn't silently drop it.
        if existing.get("language"):
            stt["language"] = existing["language"]
    return stt, secrets


def _run_preflight(stt: dict, secrets: dict) -> None:
    """Run the existing STT reachability/preflight (best-effort, non-fatal).

    Only the websocket backend is probed here; whisper and deepgram are checked at
    each Start (``runtime.check_stt_at_start``). A preflight failure is reported but does not
    abort init — the user can fix the endpoint and re-run.
    """
    service = stt.get("service")
    if service != _LOCAL_WEBSOCKET:
        return
    import asyncio

    from onoats.runtime import (
        SttPreflightError,
        _display_target,
        _preflight_stt_ws,
        _resolve_stt_ws_target,
    )

    env = dict(os.environ)
    if stt.get("ws_socket"):
        env["STT_WS_SOCKET"] = stt["ws_socket"]
    if stt.get("ws_host") and stt.get("ws_port"):
        env["STT_WS_HOST"] = stt["ws_host"]
        env["STT_WS_PORT"] = str(stt["ws_port"])
    try:
        kwargs = _resolve_stt_ws_target(env)
    except ConfigError as exc:
        print(f"  preflight: FAILED — {exc}", file=sys.stderr)
        return
    target = _display_target(kwargs)
    print(f"  preflight: probing stt_server at {target} …")
    try:
        asyncio.run(_preflight_stt_ws(kwargs, target))
        print("  preflight: OK")
    except SttPreflightError as exc:
        print(f"  preflight: FAILED — {exc}", file=sys.stderr)


def _seed_dictionary(import_path: str | None) -> Path:
    """Seed ``dictionary.txt`` — import an existing file or create empty."""
    from onoats._vendor.dictionary import Dictionary, resolve_dictionary_path

    dest = resolve_dictionary_path()
    if dest.exists():
        return dest
    if import_path:
        src = Path(import_path).expanduser()
        if src.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            return dest
    Dictionary(path=dest).ensure_exists()
    return dest


# ---------------------------------------------------------------------------
# config.toml / secrets.env writers
# ---------------------------------------------------------------------------


_TOML_CONTROL_ESCAPES = {
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
}


def _toml_escape(value: str) -> str:
    """Escape ``value`` for embedding in a TOML basic (quoted) string.

    Must escape every character TOML's basic-string grammar forbids literal,
    not just backslash and quote: `tomllib` hands back an *actual* control
    character (e.g. a real newline) for any TOML string that itself used a
    `\\n`/`\\t`/etc. escape. Round-tripping that character back out unescaped
    (the previous behavior here) emits a raw newline into `config.toml`,
    producing a file `tomllib` then refuses to parse on the next load —
    silently losing the user's settings. Escape backslash first so later
    replacements don't double-escape the backslashes they introduce, then
    quote, then the named single-character TOML escapes, then any remaining
    control character as `\\uXXXX` (covers e.g. NUL, ESC — TOML forbids them
    literal but has no dedicated short escape).
    """
    out = value.replace("\\", "\\\\").replace('"', '\\"')
    for ch, escape in _TOML_CONTROL_ESCAPES.items():
        out = out.replace(ch, escape)
    # TOML's basic-string grammar forbids U+0000-U+0008, U+000A-U+001F, AND
    # U+007F (DEL) literal — not just the < 0x20 range. A DEL byte slipping
    # through here round-trips into a `config.toml` `tomllib` then refuses to
    # parse, the exact silent-settings-loss failure this helper exists to
    # prevent, just for one more code point than the range check below names.
    return "".join(
        f"\\u{ord(c):04x}" if ord(c) < 0x20 or ord(c) == 0x7F else c for c in out
    )


# Captures the bracket interior so a header's *name* can be compared with
# surrounding whitespace ignored — both TOML (`tomllib.loads("[ app ]\n...")`
# parses fine) and the Swift `ConfigStore` reader (`readValue`/`writeValue`
# in native/onoats-menubar/Sources/ConfigStore.swift both
# `.trimmingCharacters` the bracket interior, comment: "tolerate hand-edited
# [ stt ]") accept a hand-edited `[ app ]`. An exact-string header match
# here disagreed with both and silently treated such a file as having no
# `[app]` section at all, dropping the block (including `launch_at_login`)
# on the next `onoats init` regeneration.
_SECTION_HEADER_NAME_RE = re.compile(r"^\[\s*([^\]]*?)\s*\]\s*(#.*)?$")


def _section_header_name(line: str) -> str | None:
    """Return a stripped line's section name if it is a ``[...]`` header.

    Whitespace-tolerant around the name (``[ app ]`` -> ``"app"``), matching
    ``ConfigStore``'s own header parsing. A trailing comment is allowed, as in
    TOML. Returns ``None`` for a non-header line.
    """
    m = _SECTION_HEADER_NAME_RE.match(line)
    return m.group(1) if m else None


def _extract_raw_section(text: str, section: str) -> str | None:
    """Return ``[section]``'s literal source lines from ``text`` verbatim
    (header through the line before the next ``[...]`` header, or EOF), or
    ``None`` if the section is absent.

    Used for ``[app]`` (deep-review finding): it is Swift-only, and Python
    re-rendering it from the parsed dict had to reason about
    ``ConfigStore.readValue``'s (the Swift reader) exact quote- and
    whitespace-trimming semantics to avoid corrupting a value Python does
    not own — two independent parsers sharing an unversioned contract with
    no shared schema. Round-tripping the original text instead removes that
    cross-language coupling entirely: whatever the user's file said, byte
    for byte (including any key besides ``launch_at_login`` a future Swift
    version adds), survives every ``onoats init`` regeneration.

    The section ends at the first line starting with ``[`` where the text so far
    is complete TOML. Such a line can only be a header, however it is spelled
    (``[stt.deepgram] # note``, ``[[x]]``), so no other table is ever included:
    the renderer writes those itself, and a table defined twice makes the whole
    file unreadable. A line inside a multi-line value leaves the text incomplete,
    so it does not end the section.
    """

    def is_toml(part: list[str]) -> bool:
        try:
            tomllib.loads("\n".join(part))
        except tomllib.TOMLDecodeError:
            return False
        return True

    lines = text.split("\n")
    starts = [
        i for i, x in enumerate(lines) if _section_header_name(x.strip()) == section
    ]
    if not starts:
        return None
    # A look-alike inside a multi-line value is not the section.
    start = next((i for i in starts if is_toml(lines[:i])), None)
    if start is None:
        if is_toml(lines):
            return None
        # The file is broken before the section: take the first.
        start = starts[0]
    ends = [j for j in range(start + 1, len(lines)) if lines[j].lstrip()[:1] == "["]
    for end in [*ends, len(lines)]:
        if is_toml(lines[start:end]):
            # The caller adds its own blank line after every section.
            return "\n".join(lines[start:end]).rstrip()
    # Not TOML that can be copied: treat the section as absent.
    return None


def _without_broken_sections(existing: OnoatsConfig) -> OnoatsConfig:
    """``existing`` without the sections that are not tables, each with a note.

    The recorder refuses such a file. This command writes a valid one in its place.
    """
    raw = dict(existing.raw)
    for name in TABLE_SECTIONS:
        try:
            existing.table(name)
        except ConfigTableError as exc:
            del raw[name]
            print(f"  note: {exc}, so it is replaced with the defaults.")
    return replace(existing, raw=raw)


#: What the recorder reads from ``[audio]``. Never prompted for, so carried over.
_AUDIO_KEYS = ("source", "mic_socket", "system_socket", "capturer_nonce")


def _saved_audio(existing: OnoatsConfig) -> dict[str, str]:
    """``[audio]`` of the config FILE, to write back; never the environment's.

    Text is kept as it is, so that the recorder reads the same after a rerun. A name
    that is no audio source is refused at the next Start; without it another source
    would record. An empty ``capturer_nonce`` is one that the capturer must send;
    without it the recorder checks none.
    """
    saved = {}
    for key in _AUDIO_KEYS:
        value = existing.table("audio").get(key)
        if isinstance(value, str):
            saved[key] = value
        elif value is not None:
            print(
                f"  note: [audio].{key} is not text, so it is not carried into the "
                "regenerated config.toml."
            )
    return saved


def _next_step(written: OnoatsConfig, *, has_portaudio: bool) -> str:
    """How to record next: can ``onoats bot`` open the audio source it will read?

    That source is AUDIO_SOURCE, else the one in ``written``, the file just written.
    This says nothing about speech to text, permissions or devices. The Onoats app
    passes a source and a capturer of its own, so it can record where that fails.
    """
    # As the supervisor starts it: a path, or a name on PATH.
    capturer = shutil.which(os.environ.get("ONOATS_CAPTURER_BIN", "").strip())
    # What each source needs, and whether it is here. The recorder refuses any other.
    needs = {
        "portaudio": ("PyAudio here", has_portaudio),
        "socket": (
            "ONOATS_CAPTURER_BIN to name the native capturer",
            capturer is not None,
        ),
    }
    names = " or ".join(f'"{name}"' for name in needs)
    # Never the value itself: a secret can be pasted there.
    refused = (f"AUDIO_SOURCE or [audio].source to be {names}", False)
    need, is_here = needs.get(written.audio_source, refused)
    if is_here:
        return "`onoats bot` to record"
    return f"record with the Onoats app (`onoats bot` needs {need})"


def _device_line(key: str, value: object) -> str:
    """The ``[devices]`` line for a name or an index; anything else is left unset."""
    device = device_or_none(value)
    if device is None:
        return f'# {key} = "..."'
    if isinstance(device, str):
        return f'{key} = "{_toml_escape(device)}"'
    return f"{key} = {device}"


def _render_config_toml(
    *,
    mic: str | int | None,
    system: str | int | None,
    stt: dict,
    speakers: dict,
    categories: list[str],
    tuning: dict,
    data_dir: str | None = None,
    audio: dict[str, str] | None = None,
    app_raw_block: str | None = None,
) -> str:
    lines: list[str] = [
        "# onoats configuration — written by `onoats init`.",
        "# Env vars override these values at runtime (process env > config.toml > default).",
        "",
    ]
    if data_dir:
        lines.append("[storage]")
        lines.append(f'data_dir = "{_toml_escape(data_dir)}"')
        lines.append("")
    if audio:
        lines.append("[audio]")
        lines.extend(f'{key} = "{_toml_escape(audio[key])}"' for key in audio)
        lines.append("")
    lines.append("[devices]")
    lines.append(_device_line("mic", mic))
    lines.append(_device_line("system", system))
    lines.append("")
    lines.append("[stt]")
    lines.append(f'service = "{_toml_escape(stt.get("service", "whisper"))}"')
    if stt.get("ws_socket"):
        lines.append(f'ws_socket = "{_toml_escape(stt["ws_socket"])}"')
    if stt.get("ws_host") and stt.get("ws_port"):
        lines.append(f'ws_host = "{_toml_escape(stt["ws_host"])}"')
        lines.append(f"ws_port = {int(stt['ws_port'])}")
    if stt.get("language"):
        lines.append(f'language = "{_toml_escape(stt["language"])}"')
    if stt.get("launchd_label"):
        lines.append(f'launchd_label = "{_toml_escape(stt["launchd_label"])}"')
    if isinstance(stt.get("diarization"), bool):
        lines.append(f"diarization = {'true' if stt['diarization'] else 'false'}")
    for key in _CARRIED_DIARIZATION_SEC:
        if isinstance(stt.get(key), float):
            lines.append(f"{key} = {stt[key]!r}")
    lines.append("")
    for name in STT_MODEL_SERVICES:
        if stt.get(name):
            lines.append(f"[stt.{name}]")
            lines.append(f'model = "{_toml_escape(stt[name]["model"])}"')
            lines.append("")
    # `[app]` is Swift-only (the Python config reader never reads it), but it
    # still has to survive a regeneration — see the carry-over in `main()`,
    # which extracts it via `_extract_raw_section`. Preserved as the
    # original source text verbatim rather than re-rendered from a parsed
    # dict: re-rendering used to require Python to model
    # `ConfigStore.readValue`'s (the Swift reader) exact quote- and
    # whitespace-trimming semantics, which is exactly the two-parsers-one-
    # unversioned-contract coupling that once silently RE-ENABLED a login
    # item the user had explicitly disabled (a `launch_at_login = "false"`
    # spelling `tomllib` hands back as the string `"false"`, which an
    # `isinstance(..., bool)` check rejected, dropping the whole section).
    # Round-tripping the literal text needs no such model at all.
    if app_raw_block is not None:
        lines.extend(app_raw_block.split("\n"))
        lines.append("")
    lines.append("[speakers]")
    lines.append(f'me = "{_toml_escape(speakers.get("me", "Me"))}"')
    lines.append(f'them = "{_toml_escape(speakers.get("them", "Them"))}"')
    lines.append("")
    lines.append("[categories]")
    rendered = ", ".join(f'"{_toml_escape(c)}"' for c in categories)
    lines.append(f"set = [{rendered}]")
    lines.append("")
    lines.append("[tuning]")
    for key in ("silence_timeout_sec", "segment_hint_threshold", "audio_heartbeat_sec"):
        lines.append(f"{key} = {float(tuning[key])}")
    return "\n".join(lines).rstrip() + "\n"


def _file_heartbeat_sec(existing) -> float:
    """The heartbeat value in the config FILE, never the environment's.

    The recorder reads ``audio_heartbeat_sec`` (it was inert before), so baking
    a value from ``ONOATS_AUDIO_HEARTBEAT_SEC`` in the init-time environment into
    ``config.toml`` would silently change every later Start. ``0.0`` is the
    shipped value and means "use the default".
    """
    tuning = existing.raw.get("tuning", {})
    value = tuning.get("audio_heartbeat_sec") if isinstance(tuning, dict) else None
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _file_tuning_seconds(existing, key: str) -> float:
    """A ``[tuning]`` number from the config FILE, never the environment's.

    The recorder reads ``silence_timeout_sec`` and ``segment_hint_threshold``
    from ``[tuning]`` (both were inert before), so baking the init-time
    ``SILENCE_TIMEOUT_SEC`` / ``SEGMENT_HINT_THRESHOLD`` into ``config.toml``
    would silently change every later Start. A missing or unparseable value is
    the shipped default.
    """
    default = float(_DEFAULTS["tuning"][key])
    tuning = existing.raw.get("tuning", {})
    value = tuning.get(key) if isinstance(tuning, dict) else None
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _file_silence_timeout_sec(existing) -> float:
    return _file_tuning_seconds(existing, "silence_timeout_sec")


def _file_segment_hint_threshold(existing) -> float:
    return _file_tuning_seconds(existing, "segment_hint_threshold")


def _write_config_toml(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


# A POSIX-shell-safe env var name. A key is a bare, unquotable token on the
# left of the `=`, so unlike a value it cannot be escaped into safety —
# anything that is not a well-formed name is dropped rather than written.
_ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def _env_quote(value: str) -> str:
    """Render `value` as a dotenv double-quoted literal.

    The writer below emits a ``KEY=value`` line per secret but never checked
    that the value could *be* one. A secret carrying a newline — an argv
    value (``--deepgram-key $'a\\nEVIL=1'``) or a mispaste — was written raw,
    so the next :func:`dotenv_values` read of the 0600 file saw a second,
    attacker-chosen ``KEY=value`` pair that no prompt ever accepted. Values
    with an unquoted ``" #"`` were silently truncated at the comment marker
    for the same reason: the value was assumed to be line-safe rather than
    made so.

    Double quotes, because that is the one dotenv form with escapes: both
    readers of this file (``config._load_secrets`` and this module's own
    merge step) go through ``dotenv_values``, which decodes ``\\n``, ``\\r``,
    ``\\\\`` and ``\\"`` inside them, so every value round-trips byte-for-byte.
    """
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


def _write_secrets_env(
    path: Path,
    secrets: dict,
    *,
    merge_existing: bool,
    remove: Iterable[str] = (),
) -> None:
    """Write ``secrets.env`` with mode 0600. Merges with existing values.

    ``remove`` names entries to drop after the merge, so this stays the only
    writer of the file (``onoats deepgram-key remove`` calls it). Every other
    entry survives. A name in both ``secrets`` and ``remove`` is removed.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    merged = _read_secrets(path) if merge_existing else {}
    merged.update({k: v for k, v in secrets.items() if v})
    for name in remove:
        merged.pop(name, None)
    # The file is always (re)created below with 0600 perms, even when empty,
    # so the path exists with correct perms for later edits.
    writable = {k: v for k, v in merged.items() if _ENV_KEY_RE.match(k)}
    lines = [
        "# onoats STT secrets — 0600. NEVER commit. STT secrets only, NO LLM keys.",
        *[f"{k}={_env_quote(v)}" for k, v in writable.items()],
    ]
    body = "\n".join(lines).rstrip() + "\n"
    _assert_secrets_round_trip(body, writable)
    _replace_secrets_file(path, body.encode("utf-8"))


def _replace_secrets_file(path: Path, data: bytes) -> None:
    """Replace ``path`` with ``data`` (mode 0600) so a kill never leaves it empty.

    The bytes go to a ``0600`` temp file beside the file, are synced, and are moved
    into place with ``os.replace``: a reader and a killed writer see the whole old
    file or the whole new one. A symlinked ``secrets.env`` (a dotfile manager) is
    written through to its target, as ``ConfigStore`` does for ``config.toml``;
    replacing the link itself would detach it.
    """
    target = Path(os.path.realpath(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    try:
        try:
            # mkstemp already requests owner-only permissions on POSIX.
            # Restore owner access under a restrictive umask where supported.
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _assert_secrets_round_trip(body: str, expected: dict[str, str]) -> None:
    """Refuse to write a ``secrets.env`` the reader cannot read back.

    :func:`_env_quote` has been the sole guarantee that a rendered line is
    parseable, and it is the wrong shape of guarantee: it is a *claim* about
    an escaping function, re-argued from scratch every time a new hostile
    character is found, while the property that actually matters is a
    property of the whole rendered file. The blast radius of being wrong once
    is total and silent — ``dotenv_values`` abandons the file on a line it
    cannot parse, so ``config._load_secrets`` returns ``{}``, every STT
    credential vanishes at runtime with no error, and the next
    ``onoats init`` merge reads the same ``{}`` and rewrites the file
    *without* them, making the loss permanent.

    So the invariant is checked rather than asserted: parse the bytes we are
    about to write, with the same function and the same ``interpolate=False``
    both readers use, and require every key and value back verbatim. A
    mismatch raises before the 0600 file is truncated, which leaves the
    existing secrets intact and turns a silent total loss into a loud one.
    """
    from dotenv import dotenv_values

    parsed = dotenv_values(stream=io.StringIO(body), interpolate=False)
    if dict(parsed) != expected:
        missing = sorted(set(expected) - set(parsed))
        wrong = sorted(k for k in expected if k in parsed and parsed[k] != expected[k])
        extra = sorted(set(parsed) - set(expected))
        raise RuntimeError(
            "refusing to write secrets.env: the rendered file does not read "
            "back as written and would silently lose every secret in it "
            f"(unreadable keys: {missing}, corrupted: {wrong}, "
            f"fabricated: {extra}). This is a bug in _env_quote; the "
            "existing file has been left untouched."
        )


# ---------------------------------------------------------------------------
# argparse
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="onoats init",
        description="Guided first-run setup: writes config.toml + 0600 secrets.env.",
    )
    parser.add_argument(
        "--categories",
        default=None,
        help="Comma-separated category set (non-interactive). e.g. work,personal",
    )
    parser.add_argument(
        "--mic", default=None, help="Me (microphone) device name (non-interactive)."
    )
    parser.add_argument(
        "--system",
        default=None,
        help="Them (system/loopback) device name (non-interactive).",
    )
    parser.add_argument(
        "--stt",
        default=None,
        choices=["local", "hosted", "whisper", "websocket", "deepgram"],
        help="STT backend (non-interactive). local|whisper, websocket, hosted|deepgram.",
    )
    parser.add_argument(
        "--stt-model",
        default=None,
        help=(
            "Model to set (non-interactive), for the service named by --stt, else "
            "by STT_SERVICE, else in the file. Ignored for websocket, whose "
            "server picks its own model."
        ),
    )
    parser.add_argument(
        "--ws-socket", default=None, help="stt_server websocket socket path."
    )
    parser.add_argument(
        "--deepgram-key",
        default=None,
        help="Deepgram API key → secrets.env (non-interactive).",
    )
    parser.add_argument(
        "--me-name", default=None, help="Render-only display label for 'me'."
    )
    parser.add_argument(
        "--them-name", default=None, help="Render-only display label for 'them'."
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help=(
            "Recorder data root (non-interactive). Point at e.g. ~/koda-data so a "
            "downstream worker drains the same queue. Default: XDG "
            "($XDG_DATA_HOME/onoats)."
        ),
    )
    parser.add_argument(
        "--import-dictionary",
        default=None,
        help="Seed dictionary.txt from this existing file.",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Never prompt; write a valid config from flags + defaults only.",
    )
    parser.add_argument(
        "--config-path", default=None, help="Override config.toml path (testing)."
    )
    parser.add_argument(
        "--secrets-path", default=None, help="Override secrets.env path (testing)."
    )
    parser.add_argument(
        "--no-preflight",
        action="store_true",
        help="Skip the STT reachability preflight.",
    )
    return parser


def _normalize_stt_flag(flag: str | None) -> str | None:
    if flag is None:
        return None
    mapping = {
        "local": _LOCAL_WHISPER,
        "whisper": _LOCAL_WHISPER,
        "websocket": _LOCAL_WEBSOCKET,
        "hosted": _HOSTED_DEEPGRAM,
        "deepgram": _HOSTED_DEEPGRAM,
    }
    return mapping.get(flag, flag)


def _any_scripted_flag(args: argparse.Namespace) -> bool:
    return any(
        v is not None
        for v in (
            args.categories,
            args.mic,
            args.system,
            args.stt,
            args.me_name,
            args.them_name,
            args.deepgram_key,
            args.stt_model,
            args.ws_socket,
            args.data_dir,
        )
    )


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    config_path = Path(args.config_path) if args.config_path else config_toml_path()
    secrets_path = Path(args.secrets_path) if args.secrets_path else secrets_env_path()

    # Load any existing config so re-running is idempotent (offer current values).
    existing = _without_broken_sections(
        load_config(config_path=config_path, secrets_path=secrets_path)
    )

    # Interactive only when on a TTY AND no scripted flags AND not forced off.
    interactive = (
        not args.non_interactive and not _any_scripted_flag(args) and sys.stdin.isatty()
    )

    if interactive:
        print("onoats init — guided setup\n")

    # ---- 1. devices ----
    # A flag's text, "0" too; a blank one is no flag.
    mic_flag, system_flag = device_or_none(args.mic), device_or_none(args.system)
    from onoats.config.audio_devices import portaudio_available

    has_portaudio = portaudio_available()
    if not has_portaudio and (
        interactive
        or any(
            device_or_none(device) is not None
            for device in (
                mic_flag,
                system_flag,
                existing.mic_device,
                existing.system_device,
            )
        )
    ):
        # One line, then on: devices matter only to the PortAudio path, and a
        # missing extra must not stop the config from being written.
        print(
            "  note: PyAudio is not available, so the device step is skipped and device "
            "names are not checked. The native capturer needs no PyAudio; to pick a "
            f"device, install it. {install_advice('portaudio', repair=True)}"
        )
    inputs = _enumerate_inputs() if interactive and has_portaudio else []
    if interactive and has_portaudio and not inputs:
        print("  note: no input device was found, so device names are not checked.")
    # Without a terminal each device is looked up by itself, so an empty list is no matter.
    can_check = has_portaudio and (not interactive or bool(inputs))
    for key, flag in (("mic", mic_flag), ("system", system_flag)):
        chosen_here = flag is not None or (interactive and can_check)
        if chosen_here and getattr(existing, f"{key}_device_source") == "from env":
            print(
                f"  note: {key.upper()}_INPUT_DEVICE is set, so `onoats bot` reads it "
                f"before [devices].{key} until you unset it."
            )
    # What is written unchecked is never a device that only MIC_INPUT_DEVICE or
    # SYSTEM_INPUT_DEVICE gives: it goes before the file at every Start anyway, and
    # written here it would replace the saved one.
    mic, mic_setting = _given_device(existing, "mic", mic_flag, use_env=can_check)
    system, system_setting = _given_device(
        existing, "system", system_flag, use_env=can_check
    )
    if not can_check:
        # A saved index is a number and is not compared, not even with the same one as
        # text: only a device list says what it means. The recorder refuses equal ones.
        if isinstance(mic, str) and mic == system:
            same = _same_device(mic_setting, system_setting, mic)
            if mic_flag or system_flag:
                print(f"Error: {same}.", file=sys.stderr)
                return 1
            # Both are saved names, and there is no picker to change them in.
            print(f"  note: {same}, so Them is left unset.")
            system = None
    elif interactive:
        mic, system = _pick_devices_interactive(
            inputs, mic, system, mic_setting, system_setting
        )
    else:
        mic, mic_index = _checked_device("mic", mic, mic_setting)
        system, system_index = _checked_device("system", system, system_setting)
        # By what they resolve to: 0, "0" and the device's name are one device.
        if mic is not None and mic_index == system_index:
            same = _same_device(mic_setting, system_setting, mic)
            print(f"Error: {same}.", file=sys.stderr)
            return 1

    # ---- 2. STT (local vs hosted FIRST) ----
    existing_stt = existing.table("stt")
    # The model each service reads from the file today, the older shared key included.
    models = {
        name: model
        for name in STT_MODEL_SERVICES
        if (model := file_stt_model(existing_stt, name))
    }
    secrets: dict = {}
    if interactive:
        stt, secrets = _configure_stt_interactive(existing_stt, models)
    else:
        # Normalised like `OnoatsConfig.stt_service`, which accepts "Deepgram".
        flag_service = _normalize_stt_flag(args.stt)
        service = flag_service or (
            str(existing_stt.get("service") or "").strip().lower() or _LOCAL_WHISPER
        )
        stt = {"service": service}
        if args.stt_model:
            # STT_SERVICE can make another service run than the file names. The
            # model follows it; the service written to the file does not.
            runs = flag_service or existing.stt_service or _LOCAL_WHISPER
            if runs in STT_MODEL_SERVICES:
                stt[runs] = {"model": args.stt_model}
            else:
                print(
                    "  note: ignoring --stt-model: "
                    + (
                        f"the {runs} server picks its own model."
                        if runs in KNOWN_STT_SERVICES
                        else "the configured STT service is unknown."
                    )
                )
        ws_socket = args.ws_socket or existing_stt.get("ws_socket")
        if ws_socket:
            stt["ws_socket"] = ws_socket
        language = existing_stt.get("language")
        if language:
            stt["language"] = language
        if args.deepgram_key:
            secrets["DEEPGRAM_API_KEY"] = args.deepgram_key

    # Keep every service's model, not only the selected one's, so switching
    # service and back loses nothing. This also replaces the older shared
    # `[stt].model`, which is never written back.
    for name, model in models.items():
        stt.setdefault(name, {"model": model})

    # Carry over config.toml keys `onoats init` never prompts for. The
    # renderer rebuilds the file from scratch out of the prompted field set
    # only, so re-running `onoats init` on an already-configured install used
    # to silently DROP `[stt].launchd_label`, `[stt].diarization` and the
    # whole `[app]` section — disabling STT self-healing, them-channel
    # diarization and launch-at-login for a user who had set them up by
    # hand. Applies to both the interactive and flag paths, neither
    # of which offers these keys.
    #
    # Two carry-over mechanisms coexist here on purpose, not by accident.
    # `[app]` (below) is copied as opaque raw text because Python never
    # manages any key inside that section — Swift/`ConfigStore` owns it
    # entirely, so this run never produces a "prompted" `[app]` value to
    # merge against, and verbatim byte-for-byte round-tripping is both safe
    # and the simplest correct thing (see `_extract_raw_section`'s
    # docstring). `[stt]` is deliberately NOT copied the same way: Python
    # actively re-renders several of its keys every run (`service`, `model`,
    # `ws_socket`, `language`) from this run's prompts/flags, so a
    # whole-section raw copy would silently discard those answers. Only
    # `launchd_label`, `diarization` and the keys of `_CARRIED_DIARIZATION_SEC` — the
    # `[stt]` keys `onoats init` never prompts for — need a carry-over, and they have to merge into the
    # freshly-built `stt` dict below rather than overwrite the section, which
    # the generic raw-block mechanism has no per-key granularity to do. So the
    # generic mechanism cannot subsume this bespoke one; both stay.
    #
    # The carried value is re-validated, not copied blind: the runtime reader
    # (`OnoatsConfig.stt_launchd_label`) already runs every label through
    # `normalize_launchd_label` (strip -> empty-as-None -> allowlist-validate)
    # and treats a non-conforming one as absent, so a schema-invalid value
    # stored in config.toml is *already* inert at runtime. Copying it through
    # unchecked let it reach `_toml_escape` (TypeError on a non-string — a
    # TOML integer or array) or, for a string carrying a raw newline, corrupt
    # the regenerated config.toml by breaking out of its own line. Calling
    # the SAME shared helper the runtime reader uses (rather than hand-
    # rolling the strip/empty/validate sequence here again) is what keeps
    # this path from disagreeing with the runtime reader on "absent" vs
    # "malformed" — the two independently drifted on that twice before
    # (review-gauntlet rounds 5 and 6 on this branch).
    carried_label = existing_stt.get("launchd_label")
    if carried_label is not None and not stt.get("launchd_label"):
        carried_str = carried_label if isinstance(carried_label, str) else None
        validated_label = normalize_launchd_label(carried_str)
        if validated_label:
            stt["launchd_label"] = validated_label
        elif not isinstance(carried_label, str) or carried_label.strip():
            # Guarded on `carried_label` (what the user actually wrote), not
            # on `carried_str` (the string-only projection above, which is
            # `None` for exactly the typed-TOML case this note's own comment
            # cites as its motivating example). A `launchd_label = true` or
            # `= 42` therefore disappeared in silence — the one shape where
            # the user is most likely to think self-healing is configured and
            # be wrong. Only a genuinely blank string stays quiet: that is
            # "absent", not "malformed".
            # Never the value, here and in the notes below: a secret can be pasted there.
            print(
                "  note: ignoring malformed [stt].launchd_label — it is already "
                "inert at runtime and is not carried into the regenerated "
                "config.toml."
            )
    # `diarization`: parsed with the runtime reader's own helper
    # (`parse_diarization_value`, shared with `OnoatsConfig.diarization`, which
    # also owns what counts as absent) and rendered back as a TOML bool. Absent
    # (missing or blank) stays quiet; an unrecognised value already resolves
    # to off at runtime, so it is dropped with a note rather than carried
    # (mirrors `launchd_label` above).
    carried_diar = existing_stt.get("diarization")
    if "diarization" not in stt:
        try:
            parsed_diar = parse_diarization_value(carried_diar)
        except ValueError:
            print(
                "  note: ignoring unrecognised [stt].diarization (expected "
                "true/false) — it already resolves to off at runtime and is not "
                "carried into the regenerated config.toml."
            )
        else:
            if parsed_diar is not None:
                stt["diarization"] = parsed_diar
    # Same shape, validated by the runtime reader's own helper; a malformed value
    # is already ignored at runtime, so it is dropped with a note.
    for key, parse in _CARRIED_DIARIZATION_SEC.items():
        carried_sec = existing_stt.get(key)
        try:
            parsed_sec = parse(carried_sec)
        except ValueError:
            print(
                f"  note: ignoring invalid [stt].{key} (expected a positive "
                "number of seconds) — it already falls back to the default at "
                "runtime and is not carried into the regenerated config.toml."
            )
        else:
            if parsed_sec is not None:
                stt[key] = parsed_sec
    # `ws_host` / `ws_port` (loopback TCP endpoint): never prompted, so carried
    # over like the keys above. Both or neither: the resolver needs the pair, and
    # a lone half would be inert at runtime. Validated rather than copied blind
    # (host a non-blank string, port an int in 1..65535) so a hand-edited bad
    # value cannot reach `_toml_escape`/`int()` in the renderer.
    carried_host = existing_stt.get("ws_host")
    carried_port = existing_stt.get("ws_port")
    if carried_host is not None or carried_port is not None:
        host_ok = isinstance(carried_host, str) and carried_host.strip()
        port_val: int | None = None
        if isinstance(carried_port, int) and not isinstance(carried_port, bool):
            port_val = carried_port
        elif (
            isinstance(carried_port, str)
            and carried_port.strip().isascii()  # '²'.isdigit() is True; int('²') raises
            and carried_port.strip().isdigit()
        ):
            port_val = int(carried_port.strip())
        if host_ok and port_val is not None and 1 <= port_val <= 65535:
            stt["ws_host"] = carried_host.strip()
            stt["ws_port"] = port_val
        else:
            print(
                "  note: ignoring invalid [stt].ws_host/ws_port — both must be set "
                "(host string, port 1-65535); not carried into the regenerated "
                "config.toml."
            )
    if stt.get("ws_socket") and stt.get("ws_host"):
        print(
            "  note: [stt].ws_socket is set alongside ws_host/ws_port and "
            "outranks them — remove ws_socket to use the TCP endpoint."
        )
    # Verbatim, not re-rendered from `existing.raw["app"]` — see
    # `_extract_raw_section`'s docstring, `_render_config_toml`'s `[app]`
    # handling, and the comment above for why this section uses a different
    # carry-over mechanism than `launchd_label`.
    app_raw_block: str | None = None
    if config_path.exists():
        try:
            app_raw_block = _extract_raw_section(
                config_path.read_text(encoding="utf-8"), "app"
            )
        except OSError:
            pass

    if not args.no_preflight:
        _run_preflight(stt, secrets)

    # ---- 3. categories (default uncategorized) ----
    if args.categories is not None:
        cats = [c.strip().lower() for c in args.categories.split(",") if c.strip()]
    elif interactive:
        existing_cats = sorted(existing.category_set - {"uncategorized"})
        raw = _prompt(
            "Categories (comma-separated; 'uncategorized' always included)",
            ",".join(existing_cats) or None,
        )
        cats = [c.strip().lower() for c in raw.split(",") if c.strip()]
    else:
        cats = sorted(existing.category_set - {"uncategorized"})
    categories = sorted({*cats, "uncategorized"})

    # ---- 4. speaker identity (render-only) ----
    if interactive:
        me = _prompt("Your display name ('me' label)", existing.speaker_label_me)
        them = _prompt(
            "Their display label ('them' label)", existing.speaker_label_them
        )
    else:
        me = args.me_name or existing.speaker_label_me
        them = args.them_name or existing.speaker_label_them
    speakers = {"me": me, "them": them}

    # ---- storage (optional non-default data root) ----
    existing_data_dir = existing.table("storage").get("data_dir")
    if args.data_dir is not None:
        data_dir = args.data_dir.strip() or None
    elif interactive:
        data_dir = (
            _prompt(
                "Data dir (recordings + queue; blank = default ~/.local/share/onoats; "
                "set ~/koda-data to feed koda)",
                existing_data_dir,
            ).strip()
            or None
        )
    else:
        data_dir = existing_data_dir

    # ---- 5/6. tuning + dictionary ----
    tuning = {
        "silence_timeout_sec": _file_silence_timeout_sec(existing),
        "segment_hint_threshold": _file_segment_hint_threshold(existing),
        "audio_heartbeat_sec": _file_heartbeat_sec(existing),
    }
    dict_path = _seed_dictionary(args.import_dictionary)

    # ---- 7. write config.toml + secrets.env ----
    audio = _saved_audio(existing)
    content = _render_config_toml(
        mic=mic,
        system=system,
        stt=stt,
        speakers=speakers,
        categories=categories,
        tuning=tuning,
        data_dir=data_dir,
        audio=audio,
        app_raw_block=app_raw_block,
    )
    _write_config_toml(config_path, content)
    _write_secrets_env(secrets_path, secrets, merge_existing=True)

    print(f"\nWrote {config_path}")
    print(f"Wrote {secrets_path} (0600)")
    print(f"Dictionary: {dict_path}")
    print(f"STT backend: {shown_stt_service(stt.get('service'))}")
    print(f"Categories: {', '.join(categories)}")
    print(f"Speakers: me={me!r} them={them!r}")
    if data_dir:
        print(f"Data dir: {data_dir}  (recordings + queue; a worker here drains it)")
    record = _next_step(OnoatsConfig(raw={"audio": audio}), has_portaudio=has_portaudio)
    print(f"\nNext: {record}, `onoats convert` to render transcripts.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
