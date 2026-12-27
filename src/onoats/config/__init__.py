"""Consolidated configuration loader for the onoats recorder.

Replaces the scattered ``.env`` + ``.last_dual_audio_devices`` reads with a
single ``$XDG_CONFIG_HOME/onoats/config.toml`` plus a ``0600 secrets.env`` for
STT secrets only (Deepgram key / websocket token — NO LLM keys).

Precedence (highest first):
    process env var  >  config.toml / secrets.env  >  built-in default

So an automation / driver mode that env-injects ``ONOATS_DATA_DIR``,
``STT_SERVICE`` etc. overrides the file without edits, and CI can override
anything. A missing ``config.toml`` is not an error — sensible defaults apply.

``config.toml`` sections::

    [storage]   data_dir = "..."                       # recorder data root (else XDG)
    [devices]   mic = "...", system = "..."           # by stable device name
    [stt]       service = "...", language = "en"|"auto"|<code>,
                ws_socket/ws_host/ws_port/ws_uri = "..."
    [stt.deepgram] / [stt.whisper]   model = "..."     # one model per service
    [speakers]  me = "Me", them = "Them"               # RENDER-ONLY display labels
    [categories] set = ["uncategorized", ...]
    [tuning]    silence_timeout_sec / segment_hint_threshold / audio_heartbeat_sec

The ``[speakers]`` labels are consumed ONLY at render time by the converter
(Phase 3); the JSONL ``source`` field stays the canonical ``me``/``them`` enum
(the frozen wire contract). See ``processors/source_tagger.py``.

``audio_devices`` (the device picker) is a submodule of this package:
``from onoats.config.audio_devices import select_input_device``.
"""

from __future__ import annotations

import logging
import math
import os
import re
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import dotenv_values, load_dotenv
from loguru import logger

from onoats.stt.deepgram_models import is_published_deepgram_model
from onoats.stt.whisper_model import CPU_REPO_IDS, MLX_REPO_IDS

# ---------------------------------------------------------------------------
# Secret validators / helpers (vendored from koda shared/config.py)
# ---------------------------------------------------------------------------


def looks_like_bearer_token(v: str) -> bool:
    """Validator: 20+ characters, all legal in a bearer token (RFC 6750).

    The characters matter to log masking: an invisible one pasted with the key
    is printed as an escape, and the masked text would no longer match.
    """
    return re.fullmatch(r"[A-Za-z0-9._~+/-]{20,}=*", v.strip()) is not None


# launchd labels are reverse-DNS-ish identifiers. Validate against an explicit
# allowlist at resolution time (``OnoatsConfig.stt_launchd_label``) because the
# value is env/config-sourced and lands in two places where stray characters
# are load-bearing:
#   * the ``gui/<uid>/<label>`` service target — a ``/`` would redirect the
#     kickstart at a different job (or domain) in the same user's session;
#   * the recovery warning message, which ``status.set_warning_branch`` merges
#     into a ``"; "``-joined, ``": "``-keyed string — a label containing either
#     delimiter forges extra pseudo-branch entries on the next parse.
# A NUL byte would additionally reach ``subprocess.run`` and raise ValueError.
# Non-conforming values are treated as absent (``None``), i.e. "self-healing
# not configured", which is the plan's documented no-op default.
#
# Lives here, not in ``onoats.stt.launchd``: this is config-value validation
# and its sole caller is the config resolver below. Importing the STT
# subsystem from the module that *configures* it inverted the dependency
# direction for no reason (no cycle ever forced it).
_LAUNCHD_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def validate_launchd_label(value: str | None) -> str | None:
    """Return ``value`` if it is a well-formed launchd label, else ``None``.

    Called once at config-resolution time (``OnoatsConfig.stt_launchd_label``)
    so every downstream consumer — the ``gui/<uid>/<label>`` service target,
    the recovery warning message merged into the status ``warning`` string —
    can trust the value. See :data:`_LAUNCHD_LABEL_RE` for why each rejected
    character class matters. A non-conforming value is logged once and treated
    as absent (self-healing off) rather than rejected loudly: an unusable
    label must never be more disruptive than not configuring one at all.

    Uses ``fullmatch``, not ``match`` with a ``$`` anchor: Python's ``$``
    also matches immediately before a trailing newline, so ``"label\\n"`` would
    pass an otherwise-identical ``match`` check. This validator documents
    itself as a self-sufficient trust boundary, so it must not depend on every
    caller stripping first.
    """
    if value is None:
        return None
    if _LAUNCHD_LABEL_RE.fullmatch(value):
        return value
    logger.warning(
        f"STT: ignoring malformed launchd label {value!r} — expected "
        "[A-Za-z0-9][A-Za-z0-9._-]{0,127}; self-healing kickstart disabled"
    )
    return None


def normalize_launchd_label(value: str | None) -> str | None:
    """Strip, treat empty-as-absent, then allowlist-validate a launchd label.

    This is the exact strip -> empty-as-None -> validate sequence both the
    runtime resolver (``OnoatsConfig.stt_launchd_label``, below) and
    ``onoats init``'s config-carry-over path (``init.py``) need to apply to a
    *string* label, extracted here so the two can't independently drift on
    what counts as "absent" vs "malformed" for the same value (they did,
    twice, in review-gauntlet rounds 5 and 6 on this branch). Callers that
    must also reject a non-string raw value (e.g. a TOML `true`/`42`) do that
    typecheck themselves before calling this — it only handles ``str | None``.
    """
    if value is None:
        return None
    stripped = value.strip()
    return validate_launchd_label(stripped) if stripped else None


#: Upper bound (about 31 years) so ``int(sec * sample_rate)`` in the timeline can
#: never overflow; far beyond any real idle window.
_MAX_IDLE_REMINT_SEC = 1e9


def _parse_sec(key: str, value: Any, most: float) -> float | None:
    """Map a raw value of *key* to seconds; ``None`` if absent.

    Absent is ``None`` or a blank string. A positive number (or numeric string) up
    to *most* is returned as a float; anything else (including a TOML bool, zero, a
    negative, ``inf``/``nan`` or text) raises ``ValueError``. Shared by the runtime
    reader and ``onoats init``'s carry-over so they cannot disagree.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        sec = math.nan if isinstance(value, bool) else float(value)
    except (TypeError, ValueError, OverflowError):
        sec = math.nan
    if not 0 < sec <= most:
        raise ValueError(f"invalid {key} {value!r}")
    return sec


def parse_idle_remint_sec(value: Any) -> float | None:
    """``diarization_idle_remint_sec``, at most ``_MAX_IDLE_REMINT_SEC``."""
    return _parse_sec("diarization_idle_remint_sec", value, _MAX_IDLE_REMINT_SEC)


def parse_other_speaker_sec(value: Any) -> float | None:
    """``diarization_other_speaker_sec``, any finite number above 0."""
    return _parse_sec("diarization_other_speaker_sec", value, sys.float_info.max)


def parse_diarization_value(value: Any) -> bool | None:
    """Map a raw ``diarization`` value to a bool; ``None`` if absent.

    Absent is ``None`` or a blank/whitespace-only string; each caller decides
    what absent means (the runtime reader: off; ``onoats init``: nothing to
    carry). Accepts a TOML bool, or a string/int in the truthy/falsy
    vocabulary (``1/true/yes/on`` / ``0/false/no/off``, case-insensitive);
    anything else raises ``ValueError``. Shared by the runtime reader
    (``OnoatsConfig.diarization``) and ``onoats init``'s carry-over so the two
    cannot drift on which values count as absent, on, off, or garbage.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if not text:
        return None
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"unrecognised diarization value {value!r}")


def _config_home() -> Path:
    raw = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(raw).expanduser() if raw else Path.home() / ".config"
    return base / "onoats"


def config_toml_path() -> Path:
    return _config_home() / "config.toml"


def secrets_env_path() -> Path:
    return _config_home() / "secrets.env"


#: ``src/.env`` of a development checkout. An installed package has none.
_DEV_ENV_PATH = Path(__file__).parents[2] / ".env"


def load_dev_env() -> None:
    """Put the values of a checkout's ``src/.env`` in the environment, if it has one.

    The recorder does this when ``onoats.dual`` or ``onoats.__main__`` is imported. A
    command that answers for the recorder does it too, before it reads the config. A
    variable that is already set wins.
    """
    # Match the `dotenv_values` readers below: a `$VAR` or `${VAR}` inside a value is
    # a literal, not an interpolation. `.env` is dev-only (`secrets.env` is the real
    # boundary), but one reader silently rewriting values another reader passes
    # through is a divergence worth not having.
    load_dotenv(_DEV_ENV_PATH, override=False, interpolate=False)


def load_dev_env_for_command() -> None:
    """:func:`load_dev_env` for a command whose failure is one line.

    Raises ``ValueError`` with that line's reason if the file cannot be read.
    """
    # python-dotenv skips a line it cannot parse, for the recorder too, and logs that.
    # Here it would be a second line beside the command's own.
    dotenv_log = logging.getLogger("dotenv.main")
    was_disabled, dotenv_log.disabled = dotenv_log.disabled, True
    try:
        load_dev_env()
    except (OSError, ValueError) as exc:
        # The type only: the text can quote the file.
        raise ValueError(f"src/.env cannot be read ({type(exc).__name__})") from None
    finally:
        dotenv_log.disabled = was_disabled


# ---------------------------------------------------------------------------
# Built-in defaults
# ---------------------------------------------------------------------------

_DEFAULTS: dict[str, dict[str, Any]] = {
    "audio": {"source": "portaudio"},
    "stt": {"service": "whisper", "language": "en"},
    "speakers": {"me": "Me", "them": "Them"},
    "categories": {"set": ["uncategorized"]},
    "tuning": {
        "silence_timeout_sec": 300.0,
        "segment_hint_threshold": 120.0,
        "audio_heartbeat_sec": 0.0,
    },
}


def _env_or_with_source(env_name: str, file_value: Any) -> tuple[Any, str]:
    """Resolve a value and its provenance in one place.

    Encodes the precedence (env var > config.toml > default) exactly once so
    the resolved value and the "where did this come from" label can never
    drift apart. Returns ``(value, label)`` where ``label`` is one of
    "from env" / "from config" / "default".
    """
    env = os.environ.get(env_name, "")
    if env.strip():
        return env, "from env"
    if file_value not in (None, ""):
        return file_value, "from config"
    # file_value is None or "" here — caller falls through to a built-in default.
    return file_value, "default"


def _env_or(env_name: str, file_value: Any) -> Any:
    """Process env var wins; else the config.toml value; else None."""
    return _env_or_with_source(env_name, file_value)[0]


def _source_of(env_name: str, file_value: Any) -> str:
    """Provenance label for the value :func:`_env_or` would return."""
    return _env_or_with_source(env_name, file_value)[1]


#: The services that pick their own model. The websocket server pins its own.
STT_MODEL_SERVICES = ("deepgram", "whisper")
#: Every value of `[stt].service` the recorder accepts.
KNOWN_STT_SERVICES = ("whisper", "websocket", "deepgram")

#: Sent explicitly so a pipecat update cannot change the model.
DEEPGRAM_DEFAULT_MODEL = "nova-3-general"

# Whisper's published names, exactly: a local directory or a custom Deepgram model
# can have any other name, ``nova-3-ct2`` and ``large-v3-support`` included. ``base``
# is left out because both services have it.
_WHISPER_MODEL_NAMES = frozenset({*CPU_REPO_IDS, *MLX_REPO_IDS}) - {"base"}


def stt_model_owner(name: str) -> str | None:
    """The service a model name clearly belongs to, or ``None`` if unclear.

    A path or Hugging Face id is always Whisper's: Deepgram names have no ``/``.
    """
    if name.lower() == "base":
        return None
    if "/" in name or name.lower() in _WHISPER_MODEL_NAMES:
        return "whisper"
    return "deepgram" if is_published_deepgram_model(name) else None


def stt_model_name(table: Any) -> str:
    """``table["model"]`` from config.toml, or ``""`` unless it is a string."""
    value = table.get("model") if isinstance(table, dict) else None
    return value.strip() if isinstance(value, str) else ""


def file_stt_model(stt: dict[str, Any], service: str) -> str:
    """``service``'s model in a config.toml ``[stt]`` table, or ``""``.

    ``[stt.<service>].model`` wins. The older ``[stt].model`` is shared by every
    service, and the menu bar changes only ``service``, so it is skipped when its
    name belongs to a different one. ``onoats init`` writes what this returns to
    each service's table, so replacing the shared key changes no service's model.
    """
    own = stt_model_name(stt.get(service))
    if own:
        return own
    shared = stt_model_name(stt)
    return shared if stt_model_owner(shared) in (None, service) else ""


#: Unrecognised ``diarization`` values already warned about (warn-once dedupe).
_warned_diarization_values: set[str] = set()


def _diarization_sec(
    key: str, parse: Callable[[Any], float | None], val: Any, default: Any
) -> float | None:
    """*val*, or the wrapper's *default* if *val* is unset; ``None`` if unusable."""
    origin = ""
    # "Unset" is whatever *parse* calls absent (None or a blank string), so a
    # whitespace-only config value still lets the wrapper default apply.
    if val is None or (isinstance(val, str) and not val.strip()):
        val = default
        origin = f" from ONOATS_{key.upper()}_DEFAULT"
    try:
        return parse(val)
    except ValueError:
        pass
    text = f"{key}:{val}"
    if text not in _warned_diarization_values:
        _warned_diarization_values.add(text)
        logger.warning(
            f"STT: ignoring invalid {key} {val!r}{origin} "
            "(expected a positive number of seconds); using the default"
        )
    return None


# ---------------------------------------------------------------------------
# Built-in defaults
# ---------------------------------------------------------------------------

_DEFAULTS: dict[str, dict[str, Any]] = {
    "audio": {"source": "portaudio"},
    "stt": {"service": "whisper", "language": "en"},
    "speakers": {"me": "Me", "them": "Them"},
    "categories": {"set": ["uncategorized"]},
    "tuning": {
        "silence_timeout_sec": 300.0,
        "segment_hint_threshold": 120.0,
        "audio_heartbeat_sec": 0.0,
    },
}


def _env_or_with_source(env_name: str, file_value: Any) -> tuple[Any, str]:
    """Resolve a value and its provenance in one place.

    Encodes the precedence (env var > config.toml > default) exactly once so
    the resolved value and the "where did this come from" label can never
    drift apart. Returns ``(value, label)`` where ``label`` is one of
    "from env" / "from config" / "default".
    """
    env = os.environ.get(env_name, "")
    if env.strip():
        return env, "from env"
    if file_value not in (None, ""):
        return file_value, "from config"
    # file_value is None or "" here — caller falls through to a built-in default.
    return file_value, "default"


def _env_or(env_name: str, file_value: Any) -> Any:
    """Process env var wins; else the config.toml value; else None."""
    return _env_or_with_source(env_name, file_value)[0]


def _source_of(env_name: str, file_value: Any) -> str:
    """Provenance label for the value :func:`_env_or` would return."""
    return _env_or_with_source(env_name, file_value)[1]


#: The services that pick their own model. The websocket server pins its own.
STT_MODEL_SERVICES = ("deepgram", "whisper")
#: Every value of `[stt].service` the recorder accepts.
KNOWN_STT_SERVICES = ("whisper", "websocket", "deepgram")

#: Sent explicitly so a pipecat update cannot change the model.
DEEPGRAM_DEFAULT_MODEL = "nova-3-general"

# Whisper's published names, exactly: a local directory or a custom Deepgram model
# can have any other name, ``nova-3-ct2`` and ``large-v3-support`` included. ``base``
# is left out because both services have it.
_WHISPER_MODEL_NAMES = frozenset({*CPU_REPO_IDS, *MLX_REPO_IDS}) - {"base"}


def stt_model_owner(name: str) -> str | None:
    """The service a model name clearly belongs to, or ``None`` if unclear.

    A path or Hugging Face id is always Whisper's: Deepgram names have no ``/``.
    """
    if name.lower() == "base":
        return None
    if "/" in name or name.lower() in _WHISPER_MODEL_NAMES:
        return "whisper"
    return "deepgram" if is_published_deepgram_model(name) else None


def stt_model_name(table: Any) -> str:
    """``table["model"]`` from config.toml, or ``""`` unless it is a string."""
    value = table.get("model") if isinstance(table, dict) else None
    return value.strip() if isinstance(value, str) else ""


def file_stt_model(stt: dict[str, Any], service: str) -> str:
    """``service``'s model in a config.toml ``[stt]`` table, or ``""``.

    ``[stt.<service>].model`` wins. The older ``[stt].model`` is shared by every
    service, and the menu bar changes only ``service``, so it is skipped when its
    name belongs to a different one. ``onoats init`` writes what this returns to
    each service's table, so replacing the shared key changes no service's model.
    """
    own = stt_model_name(stt.get(service))
    if own:
        return own
    shared = stt_model_name(stt)
    return shared if stt_model_owner(shared) in (None, service) else ""


#: Unrecognised ``diarization`` values already warned about (warn-once dedupe).
_warned_diarization_values: set[str] = set()


def _diarization_sec(
    key: str, parse: Callable[[Any], float | None], val: Any, default: Any
) -> float | None:
    """*val*, or the wrapper's *default* if *val* is unset; ``None`` if unusable."""
    origin = ""
    # "Unset" is whatever *parse* calls absent (None or a blank string), so a
    # whitespace-only config value still lets the wrapper default apply.
    if val is None or (isinstance(val, str) and not val.strip()):
        val = default
        origin = f" from ONOATS_{key.upper()}_DEFAULT"
    try:
        return parse(val)
    except ValueError:
        pass
    text = f"{key}:{val}"
    if text not in _warned_diarization_values:
        _warned_diarization_values.add(text)
        logger.warning(
            f"STT: ignoring invalid {key} {val!r}{origin} "
            "(expected a positive number of seconds); using the default"
        )
    return None


@dataclass(frozen=True)
class OnoatsConfig:
    """Resolved configuration, env-overridden over config.toml over defaults."""

    raw: dict[str, Any] = field(default_factory=dict)
    secrets: dict[str, str] = field(default_factory=dict)

    # ---- devices ----
    def file_device(self, key: str) -> Any:
        """``[devices].<key>`` as written, of any type; None if there is no such table."""
        devices = self.raw.get("devices")
        return devices.get(key) if isinstance(devices, dict) else None

    @property
    def mic_device(self) -> str | None:
        return _env_or("MIC_INPUT_DEVICE", self.file_device("mic"))

    @property
    def system_device(self) -> str | None:
        return _env_or("SYSTEM_INPUT_DEVICE", self.file_device("system"))

    @property
    def mic_device_source(self) -> str:
        """Where ``mic_device`` resolved from: "from env" / "from config" / "default"."""
        return _source_of("MIC_INPUT_DEVICE", self.file_device("mic"))

    @property
    def system_device_source(self) -> str:
        """Where ``system_device`` resolved from: "from env" / "from config" / "default"."""
        return _source_of("SYSTEM_INPUT_DEVICE", self.file_device("system"))

    # ---- audio source ----
    @property
    def audio_source(self) -> str:
        """Capture backend: ``portaudio`` (default) or ``socket``.

        env ``AUDIO_SOURCE`` > config.toml ``[audio].source`` > default
        ``portaudio``. ``socket`` reads framed PCM16 from the per-branch unix
        sockets (``mic_socket`` / ``system_socket``) instead of PortAudio
        devices; the default keeps today's PortAudio path unchanged.
        """
        return (
            str(
                _env_or("AUDIO_SOURCE", self.raw.get("audio", {}).get("source"))
                or _DEFAULTS["audio"]["source"]
            )
            .lower()
            .strip()
        )

    @property
    def mic_socket(self) -> str | None:
        """Unix socket path for the ``me`` / mic branch under ``AUDIO_SOURCE=socket``.

        env ``ONOATS_MIC_SOCKET`` > config.toml ``[audio].mic_socket``. ``None``
        when neither set — socket mode then refuses to start without a path.
        """
        return _env_or("ONOATS_MIC_SOCKET", self.raw.get("audio", {}).get("mic_socket"))

    @property
    def system_socket(self) -> str | None:
        """Unix socket path for the ``them`` / system branch under ``AUDIO_SOURCE=socket``.

        env ``ONOATS_SYSTEM_SOCKET`` > config.toml ``[audio].system_socket``.
        ``None`` when neither set — socket mode then refuses to start.
        """
        return _env_or(
            "ONOATS_SYSTEM_SOCKET", self.raw.get("audio", {}).get("system_socket")
        )

    @property
    def capturer_nonce(self) -> str | None:
        """Generation nonce the capturer must echo in its handshake (socket mode).

        env ``ONOATS_CAPTURER_NONCE`` (set by the Phase-3 supervisor per launch)
        > config.toml ``[audio].capturer_nonce``. ``None`` when unset — the
        transport then does not gate on the nonce (e.g. socket mode driven
        without the supervisor). When the supervisor exports it, a capturer that
        handshakes with a missing or stale nonce is rejected.
        """
        return _env_or(
            "ONOATS_CAPTURER_NONCE", self.raw.get("audio", {}).get("capturer_nonce")
        )

    # ---- storage ----
    @property
    def data_dir(self) -> str | None:
        """Recorder data root: env ``ONOATS_DATA_DIR`` > config.toml ``[storage].data_dir``.

        ``None`` falls through to the XDG default in ``_vendor/store.py``.
        Setting this lets onoats write its queue into another tree (e.g.
        ``~/koda-data``) so a downstream worker drains the same ``sessions/``.
        """
        return _env_or("ONOATS_DATA_DIR", self.raw.get("storage", {}).get("data_dir"))

    # ---- stt ----
    @property
    def stt_service(self) -> str:
        return (
            str(
                _env_or("STT_SERVICE", self.raw.get("stt", {}).get("service"))
                or _DEFAULTS["stt"]["service"]
            )
            .lower()
            .strip()
        )

    @property
    def stt_model(self) -> str:
        """Model for the selected service; ``""`` means that backend's default.

        Always ``""`` for the websocket service, whose server picks the model.

        env ``STT_MODEL`` > ``[stt.<service>].model`` > ``[stt].model`` (shared,
        see :func:`file_stt_model`) > built-in default.
        """
        service = self.stt_service
        if service not in STT_MODEL_SERVICES:
            return ""
        model = _env_or("STT_MODEL", file_stt_model(self.raw.get("stt", {}), service))
        if not model and service == "deepgram":
            return DEEPGRAM_DEFAULT_MODEL
        return str(model or "").strip()

    @property
    def stt_language(self) -> str:
        """Decode language for every STT backend.

        env ``STT_LANGUAGE`` > env ``STT_WS_LANGUAGE`` (legacy alias) >
        config.toml ``[stt].language`` > ``"en"``. The bare name matches the
        other cross-backend vars (``STT_SERVICE`` / ``STT_MODEL``); the
        ``STT_WS_``-prefixed alias predates the key applying beyond the
        websocket backend and is kept for backward compatibility.
        ``"auto"`` (any case) means auto-detect — the runtime maps it to
        ``None`` for the backend, never the literal string (whisper rejects
        a literal "auto"). Deepgram streaming cannot detect a language, so
        there the runtime sends ``multi`` on models that support it.
        """
        # strip-then-default: a whitespace-only file value must fall back to
        # "en", not reach the backend as language="" (env values are already
        # strip-guarded inside _env_or).
        val = str(
            _env_or(
                "STT_LANGUAGE",
                _env_or("STT_WS_LANGUAGE", self.raw.get("stt", {}).get("language")),
            )
            or ""
        ).strip()
        return val or _DEFAULTS["stt"]["language"]

    # websocket endpoint (env wins; else config.toml [stt].ws_*). None when
    # neither set — the runtime then falls back to its built-in default endpoint
    # (loopback TCP, or STT_WS_DEFAULT_SOCKET).
    @property
    def stt_ws_socket(self) -> str | None:
        return _env_or("STT_WS_SOCKET", self.raw.get("stt", {}).get("ws_socket"))

    @property
    def stt_ws_host(self) -> str | None:
        return _env_or("STT_WS_HOST", self.raw.get("stt", {}).get("ws_host"))

    @property
    def stt_ws_port(self) -> str | None:
        return _env_or("STT_WS_PORT", self.raw.get("stt", {}).get("ws_port"))

    @property
    def stt_ws_uri(self) -> str | None:
        return _env_or("STT_WS_URI", self.raw.get("stt", {}).get("ws_uri"))

    @property
    def stt_launchd_label(self) -> str | None:
        """launchd label to kickstart on preflight/reconnect failure.

        env ``STT_LAUNCHD_LABEL`` > config.toml ``[stt].launchd_label`` >
        ``None``. Absent, or an empty/whitespace-only value from either
        source, normalizes to ``None`` (chosen behavior — unlike
        ``stt_ws_socket``, callers treat "no label configured" as an exact
        ``is None`` skip condition, so a stray `launchd_label = ""` in
        config.toml must not be mistaken for a configured-but-empty label).
        Absent means self-healing kickstart is skipped entirely — today's
        plain-failure behavior is unchanged. No inference from socket path
        or backend name: the two shipped plists
        (``pipecat.stt-server.nemotron`` vs. ``pipecat.stt-server`` for a
        bare ``mlx`` backend) prove no reliable derivation rule exists.
        """
        if "STT_LAUNCHD_LABEL" in os.environ:
            # `_env_or` reads a blank env var as *absent* and falls through to
            # config.toml. That is the right rule for every setting whose
            # empty value means "use the default" — and the wrong one here,
            # where this property's own docstring promises that an empty value
            # "from either source" disables self-healing, and where disabling
            # it is the only reason a user would export the variable empty in
            # the first place. `STT_LAUNCHD_LABEL=` in a launchd plist or a
            # shell wrapper silently kept kickstarting whatever label
            # config.toml named. Presence, not truthiness, is the question an
            # explicit override asks.
            return normalize_launchd_label(os.environ["STT_LAUNCHD_LABEL"])
        val = _env_or("STT_LAUNCHD_LABEL", self.raw.get("stt", {}).get("launchd_label"))
        if val is not None and not isinstance(val, str):
            # A typed config.toml value (bool `true`, int `42`, ...) must not
            # be coerced into a string via `str(val)` — that would turn e.g.
            # `launchd_label = true` into the string "True", which passes
            # `_LAUNCHD_LABEL_RE` and silently enables kickstart against a
            # value the user never intended as a label. Env vars are always
            # strings already, so this branch only fires for config.toml.
            logger.warning(
                f"STT: ignoring non-string [stt].launchd_label {val!r} "
                "(expected a TOML string); self-healing kickstart disabled"
            )
            val = None
        # Allowlist-validate once, here, at the single resolution point: the
        # label is interpolated into launchctl's `gui/<uid>/<label>` service
        # target AND embedded in a status warning message whose merge format
        # is delimiter-sensitive. A non-conforming value normalizes to None
        # (self-healing off) — see `normalize_launchd_label`/`validate_launchd_label`.
        return normalize_launchd_label(val)

    @property
    def diarization(self) -> bool:
        """Live "them"-channel speaker diarization flag (default off).

        env ``ONOATS_DIARIZATION`` > config.toml ``[stt].diarization`` >
        ``False``. Accepts a TOML bool, or a string/int in the usual
        truthy/falsy vocabulary (``1/true/yes/on`` / ``0/false/no/off``,
        case-insensitive). An unrecognised value logs a WARNING and resolves
        to ``False`` (the flag gates a heavyweight optional feature; guessing
        "on" from garbage would fail loud at startup for a typo).
        """
        val = _env_or("ONOATS_DIARIZATION", self.raw.get("stt", {}).get("diarization"))
        try:
            return bool(parse_diarization_value(val))  # absent (None) is off
        except ValueError:
            pass
        text = str(val).strip().lower()
        # The property is read at several startup sites, each often on its own
        # OnoatsConfig; warn once per process per value, not once per read.
        if text not in _warned_diarization_values:
            _warned_diarization_values.add(text)
            logger.warning(
                f"STT: ignoring unrecognised diarization value {val!r} "
                "(expected true/false); diarization disabled"
            )
        return False

    @property
    def diarization_idle_remint_sec(self) -> float | None:
        """Seconds a diarizer slot may sit idle before it is given a new label.

        env ``ONOATS_DIARIZATION_IDLE_REMINT_SEC`` > config.toml
        ``[stt].diarization_idle_remint_sec`` > env
        ``ONOATS_DIARIZATION_IDLE_REMINT_SEC_DEFAULT`` (a wrapper's
        "only if unset" default, so it need not parse config.toml) > ``None``
        (the timeline's own default). A non-positive, non-finite or
        non-numeric value logs one WARNING and falls back to the timeline's
        default (an invalid explicit value does not fall through to the
        ``_DEFAULT`` env), so a typo can never disable re-minting or make
        every utterance a new speaker.
        """
        return _diarization_sec(
            "diarization_idle_remint_sec",
            parse_idle_remint_sec,
            _env_or(
                "ONOATS_DIARIZATION_IDLE_REMINT_SEC",
                self.raw.get("stt", {}).get("diarization_idle_remint_sec"),
            ),
            _env_or("ONOATS_DIARIZATION_IDLE_REMINT_SEC_DEFAULT", None),
        )

    @property
    def diarization_other_speaker_sec(self) -> float | None:
        """How long somebody else may be heard just before a line that keeps its label.

        The layers and the rule for an invalid value are those of
        :attr:`diarization_idle_remint_sec`. The policy is
        ``DiarizationTimeline.label_for_reason``'s. It looks at no more than 1 s
        before a line, so a value above 1 turns the check off.
        """
        return _diarization_sec(
            "diarization_other_speaker_sec",
            parse_other_speaker_sec,
            _env_or(
                "ONOATS_DIARIZATION_OTHER_SPEAKER_SEC",
                self.raw.get("stt", {}).get("diarization_other_speaker_sec"),
            ),
            _env_or("ONOATS_DIARIZATION_OTHER_SPEAKER_SEC_DEFAULT", None),
        )

    # ---- speakers (render-only display labels) ----
    @property
    def speaker_label_me(self) -> str:
        return str(
            _env_or("ONOATS_SPEAKER_ME", self.raw.get("speakers", {}).get("me"))
            or _DEFAULTS["speakers"]["me"]
        )

    @property
    def speaker_label_them(self) -> str:
        return str(
            _env_or("ONOATS_SPEAKER_THEM", self.raw.get("speakers", {}).get("them"))
            or _DEFAULTS["speakers"]["them"]
        )

    def speaker_labels(self) -> dict[str, str]:
        """Map the canonical ``me``/``them`` source enum to display labels.

        RENDER-ONLY — never written into the queue. The converter (Phase 3)
        consumes this; the JSONL ``source`` field stays ``me``/``them``.
        """
        return {"me": self.speaker_label_me, "them": self.speaker_label_them}

    # ---- categories ----
    @property
    def category_set(self) -> set[str]:
        env = os.environ.get("ONOATS_CATEGORIES", "").strip()
        if env:
            cats = [c.strip().lower() for c in env.split(",") if c.strip()]
        else:
            raw = self.raw.get("categories", {}).get("set")
            cats = (
                [str(c).strip().lower() for c in raw if str(c).strip()]
                if isinstance(raw, list)
                else []
            )
        result = set(cats) if cats else set(_DEFAULTS["categories"]["set"])
        result.add("uncategorized")
        return result

    # ---- tuning ----
    # Note: the shutdown timers (SHUTDOWN_DRAIN_TIMEOUT_SEC /
    # SHUTDOWN_CANCEL_TIMEOUT_SEC) are intentionally NOT exposed here — they are
    # env-only operator escape hatches read raw in ``onoats.runtime`` (which
    # never loads config). The silence timeout and the segment-hint gap are NOT
    # env-only: the recorder reads them through
    # ``runtime.resolve_silence_timeout_sec`` / ``resolve_segment_hint_threshold``.
    # Don't add ``_tuning_float`` accessors for them without also routing the
    # runtime reads through config, or you create a second config path.
    def _tuning_float(self, key: str, env_name: str) -> float:
        # A ``[tuning]`` that is not a table, a boolean (``float(True)`` is 1.0)
        # and an integer too large for a float all read as "unset", never as a
        # crash or a 1 s timeout: the recorder now reads this on every Start.
        tuning = self.raw.get("tuning", {})
        file_value = tuning.get(key) if isinstance(tuning, dict) else None
        val = _env_or(env_name, file_value)
        if val is None or isinstance(val, bool):
            return float(_DEFAULTS["tuning"][key])
        try:
            return float(val)
        except (TypeError, ValueError, OverflowError):
            return float(_DEFAULTS["tuning"][key])

    @property
    def silence_timeout_sec(self) -> float:
        return self._tuning_float("silence_timeout_sec", "SILENCE_TIMEOUT_SEC")

    @property
    def segment_hint_threshold(self) -> float:
        return self._tuning_float("segment_hint_threshold", "SEGMENT_HINT_THRESHOLD")

    # The recorder does NOT read this property: ``runtime.resolve_heartbeat_sec``
    # owns every layer (``ONOATS_AUDIO_HEARTBEAT_SEC`` > ``AUDIO_HEARTBEAT_SEC`` >
    # ``[tuning].audio_heartbeat_sec`` > 120 s). ``0`` (what ``onoats init`` writes)
    # means "use the default" and never disables the heartbeat. Keep it anyway:
    # ``app_view.derive_allowlist`` scans only this module, so this read is what
    # puts ``ONOATS_AUDIO_HEARTBEAT_SEC`` on the menu bar's launchctl allowlist.
    @property
    def audio_heartbeat_sec(self) -> float:
        return self._tuning_float("audio_heartbeat_sec", "ONOATS_AUDIO_HEARTBEAT_SEC")

    # ---- secrets ----
    def get_secret(self, name: str, default: str | None = None) -> str | None:
        """Return a secret: process env wins, then secrets.env, else default."""
        env_val = os.getenv(name, "")
        if env_val.strip():
            return env_val
        file_val = (self.secrets.get(name) or "").strip()
        return file_val or default

    def require_secret(
        self,
        name: str,
        *,
        validate: Callable[[str], bool] | None = None,
        hint: str | None = None,
    ) -> str:
        """Return a secret or raise RuntimeError if missing/invalid.

        Resolves through the env > secrets.env precedence so onoats reads STT
        secrets from the consolidated ``secrets.env``.
        """
        val = (self.get_secret(name) or "").strip()
        if not val:
            msg = f"Missing required secret: {name}"
            if hint:
                msg += f" — {hint}"
            raise RuntimeError(msg)
        if validate and not validate(val):
            raise RuntimeError(
                f"Secret {name} is set but looks invalid (failed validation)"
            )
        return val


def _load_toml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        logger.warning(f"config: could not parse {path}: {exc} — using defaults")
        return {}


def _read_secrets(path: Path) -> dict[str, str]:
    """Read literal dotenv values. Only a missing file counts as empty."""
    try:
        with path.open(encoding="utf-8") as stream:
            # The writer quotes literal values, including any ${VAR} references.
            values = dotenv_values(stream=stream, interpolate=False)
    except FileNotFoundError:
        return {}
    return {k: v for k, v in values.items() if v is not None}


def _load_secrets(path: Path) -> dict[str, str]:
    try:
        return _read_secrets(path)
    except OSError as exc:
        logger.warning(f"config: could not read {path}: {exc}")
        return {}


def load_config(
    *,
    config_path: Path | None = None,
    secrets_path: Path | None = None,
) -> OnoatsConfig:
    """Load ``config.toml`` + ``secrets.env`` into an :class:`OnoatsConfig`.

    A missing config.toml yields defaults (no crash). Env vars override the
    file at access time via the property accessors.
    """
    cfg = _load_toml(config_path or config_toml_path())
    secrets = _load_secrets(secrets_path or secrets_env_path())
    return OnoatsConfig(raw=cfg, secrets=secrets)
