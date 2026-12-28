"""Audio device selection and validation for local transport.

Provides interactive device picker with last-used memory, env var
overrides, and device validation.

onoats is a silent recorder — it only needs input devices.

Usage::

    from onoats.config.audio_devices import select_input_device

    mic = select_input_device(input_device_env=os.getenv("INPUT_DEVICE"))
"""

import contextlib
import io
import os
import re
import sys
from pathlib import Path

from loguru import logger

from onoats._install_advice import install_advice
from onoats.config import ConfigError, device_or_none


def _device_state_dir() -> Path:
    """Last-used device files live under the XDG config dir, not the repo."""
    raw = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(raw).expanduser() if raw else Path.home() / ".config"
    return base / "onoats"


class PortAudioMissingError(RuntimeError):
    """PyAudio (the ``portaudio`` extra) is absent or cannot be loaded.

    A dedicated type so the entrypoints print one line, not a traceback, and so
    ``StartRecord.settle_exception`` can store ``STATUS_TEXT`` (fixed text, never
    the text of the import error, which a library controls).
    """

    STATUS_TEXT = (
        "PyAudio is not available; install onoats[portaudio] "
        "(the run log has the details)"
    )


def require_portaudio() -> None:
    """Raise a loud, actionable error if PyAudio (the ``portaudio`` extra) is absent.

    Called before anything imports pipecat's local audio transport, whose own error
    ("Missing module") does not say which extra to install. Only a missing ``pyaudio``
    module reads as "not installed"; any other import failure (typically the system
    PortAudio library) says so, with the exception's type and not its text.
    """
    try:
        # A PyAudio that cannot load its C module prints a line of its own first.
        with contextlib.redirect_stdout(io.StringIO()):
            import pyaudio  # noqa: F401
    except ImportError as exc:
        absent = isinstance(exc, ModuleNotFoundError) and exc.name == "pyaudio"
        cause = (
            "is not installed"
            if absent
            else f"is installed but cannot be loaded ({type(exc).__name__}; usually "
            "the system PortAudio library is missing or broken)"
        )
        raise PortAudioMissingError(
            f"PyAudio {cause}, so the PortAudio capture path cannot run. The native "
            "capturer (AUDIO_SOURCE=socket) needs no PortAudio. "
            f"{install_advice('portaudio', repair=not absent)}"
        ) from None


def portaudio_available() -> bool:
    """Whether PyAudio imports, for callers that can carry on without it."""
    try:
        require_portaudio()
    except PortAudioMissingError:
        return False
    return True


# Resolved when used, not at import: the recorder imports this module for the error
# type alone, and an unknown ``~user`` in ``XDG_CONFIG_HOME`` cannot be expanded.
def _last_device_file() -> Path:
    return _device_state_dir() / ".last_audio_devices"


def _last_dual_device_file() -> Path:
    return _device_state_dir() / ".last_dual_audio_devices"


# Pipeline sample rate — 16kHz for Silero VAD compatibility.
# Silero VAD requires 8kHz or 16kHz. All tested devices support 16kHz.
PIPELINE_SAMPLE_RATE = 16000


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _coerce_device_query(device_query):
    """Normalize a device query into ``int`` index, ``str`` name, or ``None``."""
    device = device_or_none(device_query)
    if not isinstance(device, str):
        return device
    raw = device.strip()
    try:
        return int(raw)
    except ValueError:
        return raw


def _shown_name(name) -> str:
    """A device's name for a message, which is one line; elsewhere the name stays as is."""
    return " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(name)).split())


def _device_supports_sample_rate(pa, device_index) -> bool:
    import pyaudio

    try:
        pa.is_format_supported(
            PIPELINE_SAMPLE_RATE,
            input_device=device_index,
            input_channels=1,
            input_format=pyaudio.paInt16,
        )
    except ValueError:
        return False
    return True


def _find_device_by_name(pa, query: str) -> int | None:
    query_norm = query.casefold()
    exact_matches: list[int] = []
    partial_matches: list[int] = []
    for i in range(pa.get_device_count()):
        info = pa.get_device_info_by_index(i)
        if info["maxInputChannels"] == 0:
            continue
        if not _device_supports_sample_rate(pa, i):
            continue
        name = str(info["name"])
        name_norm = name.casefold()
        if name_norm == query_norm:
            exact_matches.append(i)
        elif query_norm in name_norm:
            partial_matches.append(i)

    matches = exact_matches or partial_matches
    if not matches:
        return None
    if len(matches) > 1:
        names = ", ".join(
            _shown_name(pa.get_device_info_by_index(idx)["name"]) for idx in matches[:5]
        )
        logger.warning(
            f"Device query '{_shown_name(query)}' matched multiple devices for "
            f"input selection: {names}. Using [{matches[0]}]."
        )
    return matches[0]


def name_leads_to(inputs: list[tuple[int, str, int]], index: int) -> bool:
    """Whether the name of this input, read back, is this input.

    ``inputs`` are the :func:`_usable_inputs`, which the lookup looks among. Not if it is blank or a number, or if an input before it has the same name.
    """
    names = {i: str(name).casefold() for i, name, _ in inputs}
    query = _coerce_device_query(names.get(index))
    if not isinstance(query, str):
        return False
    exact = [i for i, name in names.items() if name == query]
    return (exact or [i for i, name in names.items() if query in name])[0] == index


def validate_audio_device(device_query, label, *, show_name=False) -> int | None:
    """The index of the input device that ``device_query`` names, or None.

    It must take the pipeline's sample rate.

    A warning says only that the device is not used: what takes its place is the
    caller's choice. ``label`` says where the device came from. A name that matches
    nothing is shown only with ``show_name``, for names that onoats saved itself; one
    from a setting can be a secret pasted into the wrong place.

    ``device_query`` may be:
    - an integer device index
    - a numeric string device index
    - a case-insensitive exact or substring device name
    """
    query = _coerce_device_query(device_query)
    if query is None:
        if device_query is not None and not isinstance(device_query, str):
            logger.warning(
                f"{label} is neither a device name nor an index, so it is not used"
            )
        return None
    require_portaudio()
    import pyaudio

    pa = pyaudio.PyAudio()
    try:
        if isinstance(query, int):
            device_index = query
            if not 0 <= device_index < pa.get_device_count():
                logger.warning(
                    f"{label} ({device_index}) is not the index of a device, "
                    "so it is not used"
                )
                return None
        else:
            device_index = _find_device_by_name(pa, query)
            if device_index is None:
                shown = f"{label} ({_shown_name(query)})" if show_name else label
                logger.warning(
                    f"{shown} matches no input device that works at "
                    f"{PIPELINE_SAMPLE_RATE}Hz, so it is not used"
                )
                return None

        info = pa.get_device_info_by_index(device_index)
        if info["maxInputChannels"] == 0:
            logger.warning(
                f"{label} ([{device_index}] {_shown_name(info['name'])}) has no "
                "input channels, so it is not used"
            )
            return None

        if not _device_supports_sample_rate(pa, device_index):
            logger.warning(
                f"{label} ([{device_index}] {_shown_name(info['name'])}) does not support "
                f"{PIPELINE_SAMPLE_RATE}Hz, so it is not used"
            )
            return None
        return device_index
    finally:
        pa.terminate()


# ---------------------------------------------------------------------------
# Silent listener mode — input only
# ---------------------------------------------------------------------------


def _default_input_index(pa, settings: str) -> int:
    """The default microphone; ``settings`` names what can choose one instead."""
    try:
        return int(pa.get_default_input_device_info()["index"])
    except OSError:
        raise ConfigError(
            f"There is no default microphone. Connect one, or set {settings}."
        ) from None


def select_input_device(input_device_env=None, *, source="from env"):
    """Select an audio input (mic) device. No output device required.

    Use this in silent recorder mode. onoats only needs a mic.

    Args:
        input_device_env: INPUT_DEVICE env var value (int or None).
        source: Provenance label for ``input_device_env`` (e.g. "from env",
            "from config"), used only for the log line. The single-input
            recorder consults only the INPUT_DEVICE env var today, so the
            default is accurate; the param keeps the label honest if a
            config-derived value is ever threaded in.

    Returns:
        Input device index (int), or None for system default.
    """
    import pyaudio

    pa = pyaudio.PyAudio()
    try:
        # Check env var override
        env_in = validate_audio_device(input_device_env, "INPUT_DEVICE")
        if env_in is not None:
            in_info = pa.get_device_info_by_index(env_in)
            logger.info(
                f"Audio input:  [{env_in}] {_shown_name(in_info['name'])} ({source})"
            )
            return env_in

        # Build input device list
        inputs = _enumerate_input_devices(pa)

        # Load last-used input device
        last_in = _load_last_input()
        last_in = validate_audio_device(
            last_in, "The last used microphone", show_name=True
        )

        # Interactive or non-interactive selection
        if sys.stdin.isatty():
            picked_in = _pick_input_device(inputs, last_in)
        else:
            picked_in = last_in

        input_dev = picked_in

        # Fall back to system default
        if input_dev is None:
            input_dev = _default_input_index(pa, "INPUT_DEVICE")

        # Validate default supports PIPELINE_SAMPLE_RATE
        if not _device_supports_sample_rate(pa, input_dev):
            dev_name = _shown_name(pa.get_device_info_by_index(input_dev)["name"])
            raise ConfigError(
                f"Audio input device [{input_dev}] {dev_name} does not support "
                f"{PIPELINE_SAMPLE_RATE}Hz. Set INPUT_DEVICE to a compatible device."
            )

        in_info = pa.get_device_info_by_index(input_dev)
        logger.info(f"Audio input:  [{input_dev}] {_shown_name(in_info['name'])}")

        # Save for next time (input only)
        _save_last_input(input_dev)

        return input_dev
    finally:
        pa.terminate()


def _device_setting(key: str, source: str) -> str:
    """The setting that gave the ``mic`` or ``system`` device, for a warning.

    ``source`` is ``OnoatsConfig.mic_device_source`` or ``.system_device_source``.
    """
    if source == "from config":
        return f"[devices].{key}"
    return f"{key.upper()}_INPUT_DEVICE"


def select_dual_input_devices(
    mic_input_env=None,
    system_input_env=None,
    *,
    mic_source: str,
    system_source: str,
):
    """Select separate microphone and system-loopback input devices.

    ``mic_input_env`` and ``system_input_env`` may be indices or stable device
    names. The dual-input picker persists the last-used device names so the
    selection remains stable across host-side PortAudio reindexing.

    ``mic_source`` / ``system_source`` are required provenance labels (e.g.
    "from env", "from config") describing where each resolved value came from,
    used only for what is shown: the log/picker line, and which setting a warning
    names. They are mandatory — rather than defaulting to "from env" — so a
    caller passing a config-derived value can never silently mislabel it.
    """
    import pyaudio

    pa = pyaudio.PyAudio()
    try:
        env_mic = validate_audio_device(
            mic_input_env, _device_setting("mic", mic_source)
        )
        env_system = validate_audio_device(
            system_input_env, _device_setting("system", system_source)
        )
        if env_mic is not None and env_system is not None:
            _ensure_distinct_dual_inputs(env_mic, env_system, pa)
            _log_dual_inputs(
                pa,
                env_mic,
                env_system,
                mic_label=mic_source,
                system_label=system_source,
            )
            return env_mic, env_system

        inputs = _enumerate_input_devices(pa)

        last_mic_name, last_system_name = _load_last_dual_inputs()
        last_mic = validate_audio_device(
            last_mic_name, "The last used microphone", show_name=True
        )
        last_system = validate_audio_device(
            last_system_name, "The last used system input", show_name=True
        )

        if sys.stdin.isatty():
            picked_mic, picked_system = _pick_dual_input_devices(
                inputs,
                env_mic if env_mic is not None else last_mic,
                env_system if env_system is not None else last_system,
                skip_mic=env_mic is not None,
                skip_system=env_system is not None,
                mic_source=mic_source,
                system_source=system_source,
            )
        else:
            picked_mic = env_mic if env_mic is not None else last_mic
            picked_system = env_system if env_system is not None else last_system

        mic_dev = env_mic if env_mic is not None else picked_mic
        system_dev = env_system if env_system is not None else picked_system

        if system_dev is None:
            raise ConfigError(
                "No system loopback input selected. Set SYSTEM_INPUT_DEVICE or "
                "[devices].system in config.toml, or run `onoats bot` in an "
                "interactive terminal to choose one."
            )
        if mic_dev is None:
            mic_dev = _default_input_index(
                pa, "MIC_INPUT_DEVICE or [devices].mic in config.toml"
            )

        for dev_idx, label in [
            (mic_dev, "microphone"),
            (system_dev, "system"),
        ]:
            if not _device_supports_sample_rate(pa, dev_idx):
                dev_name = _shown_name(pa.get_device_info_by_index(dev_idx)["name"])
                raise ConfigError(
                    f"Audio {label} device [{dev_idx}] {dev_name} does not support "
                    f"{PIPELINE_SAMPLE_RATE}Hz. Set MIC_INPUT_DEVICE/SYSTEM_INPUT_DEVICE "
                    f"or [devices] in config.toml to compatible devices."
                )

        _ensure_distinct_dual_inputs(mic_dev, system_dev, pa)
        _log_dual_inputs(pa, mic_dev, system_dev)
        _save_last_dual_inputs(pa, mic_dev, system_dev)
        return mic_dev, system_dev
    finally:
        pa.terminate()


def _enumerate_input_devices(pa) -> list[tuple[int, str, int]]:
    """Return ``[(index, name, default_sample_rate), ...]`` for every input device."""
    inputs: list[tuple[int, str, int]] = []
    for i in range(pa.get_device_count()):
        d = pa.get_device_info_by_index(i)
        if d["maxInputChannels"] > 0:
            inputs.append((i, d["name"], int(d["defaultSampleRate"])))
    return inputs


def _usable_inputs(pa) -> list[tuple[int, str, int]]:
    """The input devices that take the pipeline's rate, so that can be recorded."""
    return [
        device
        for device in _enumerate_input_devices(pa)
        if _device_supports_sample_rate(pa, device[0])
    ]


# ---------------------------------------------------------------------------
# Persistence helpers
# ---------------------------------------------------------------------------


def _load_last_input():
    """Read the last-used input device index from disk."""
    path = _last_device_file()
    if not path.exists():
        return None
    try:
        parts = path.read_text().strip().split("\n")
        # An older version wrote an output device on a second line.
        if parts[0].strip():
            return int(parts[0])
    except (OSError, ValueError):
        pass
    return None


def _save_last_input(input_dev):
    """Write the last-used input device index to disk."""
    path = _last_device_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{input_dev}\n")
    except OSError:
        pass


def _load_last_dual_inputs():
    """Read last-used dual-input device names from disk."""
    path = _last_dual_device_file()
    if not path.exists():
        return None, None
    try:
        parts = path.read_text().strip().split("\n")
        # More lines: a name holds a line break, and which part is whose is unknown.
        if len(parts) == 2:
            mic = parts[0].strip() or None
            system = parts[1].strip() or None
            return mic, system
    except (OSError, ValueError):
        pass
    return None, None


def _save_last_dual_inputs(pa, mic_dev, system_dev):
    """Persist dual-input device names so selection survives index drift.

    Nothing is remembered if a name does not lead back to its device. Its index is no
    substitute: at the next Start it can be another microphone's, unnoticed.
    """
    path = _last_dual_device_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        inputs = _usable_inputs(pa)
        if not all(name_leads_to(inputs, dev) for dev in (mic_dev, system_dev)):
            path.write_text("")
            return
        mic_name = str(pa.get_device_info_by_index(mic_dev)["name"]).strip()
        system_name = str(pa.get_device_info_by_index(system_dev)["name"]).strip()
        path.write_text(f"{mic_name}\n{system_name}\n")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Interactive pickers
# ---------------------------------------------------------------------------


def _pick_input_device(inputs, last_in):
    """Interactive input-only device picker."""
    last_in_name = (
        next((n for i, n, _ in inputs if i == last_in), None)
        if last_in is not None
        else None
    )

    print("\n--- Mic Device Selection ---")
    if last_in_name:
        print(f"Last used: IN=[{last_in}] {_shown_name(last_in_name)}")
        print("Press Enter to reuse, or pick a new device.\n")

    print("Input devices:")
    for idx, name, rate in inputs:
        marker = " *" if idx == last_in else ""
        print(f"  [{idx}] {_shown_name(name)}{marker}")

    try:
        default_label = f" [{last_in}]" if last_in is not None else ""
        choice = input(f"Select input device{default_label}: ").strip()
        if choice:
            input_dev = int(choice)
            if not any(d[0] == input_dev for d in inputs):
                print(f"  Invalid device {input_dev}, using last/default")
                input_dev = last_in
        else:
            input_dev = last_in
    except (ValueError, EOFError, KeyboardInterrupt):
        input_dev = last_in

    print()
    return input_dev


def _pick_dual_input_devices(
    inputs,
    last_mic,
    last_system,
    *,
    skip_mic: bool = False,
    skip_system: bool = False,
    mic_source: str = "from env",
    system_source: str = "from env",
):
    """Interactive picker for separate mic and loopback input devices."""

    def _pick(label, default_idx, *, skip: bool = False, source: str = "from env"):
        if skip:
            name = next((n for i, n, _ in inputs if i == default_idx), "?")
            print(f"{label}: [{default_idx}] {_shown_name(name)} ({source})")
            return default_idx

        print(f"{label} input devices:")
        for idx, name, _rate in inputs:
            marker = " *" if idx == default_idx else ""
            print(f"  [{idx}] {_shown_name(name)}{marker}")
        try:
            default_label = f" [{default_idx}]" if default_idx is not None else ""
            choice = input(
                f"Select {label.lower()} input device{default_label}: "
            ).strip()
            if choice:
                picked = int(choice)
                if not any(d[0] == picked for d in inputs):
                    print(f"  Invalid device {picked}, using last/default")
                    return default_idx
                return picked
            return default_idx
        except (ValueError, EOFError, KeyboardInterrupt):
            return default_idx

    print("\n--- Dual Input Device Selection ---")
    # One that is skipped comes from a setting, and is shown with its source below.
    offer_mic = last_mic is not None and not skip_mic
    offer_system = last_system is not None and not skip_system
    if offer_mic:
        mic_name = next((n for i, n, _ in inputs if i == last_mic), None)
        if mic_name:
            print(f"Last microphone: [{last_mic}] {_shown_name(mic_name)}")
    if offer_system:
        system_name = next((n for i, n, _ in inputs if i == last_system), None)
        if system_name:
            print(f"Last system:     [{last_system}] {_shown_name(system_name)}")
    if offer_mic or offer_system:
        print("Press Enter to reuse a highlighted device.\n")

    mic_dev = _pick("Microphone", last_mic, skip=skip_mic, source=mic_source)
    print()
    system_dev = _pick("System", last_system, skip=skip_system, source=system_source)
    print()
    return mic_dev, system_dev


def _ensure_distinct_dual_inputs(mic_dev: int, system_dev: int, pa) -> None:
    if mic_dev == system_dev:
        name = _shown_name(pa.get_device_info_by_index(mic_dev)["name"])
        raise ConfigError(
            "The microphone and system inputs (MIC_INPUT_DEVICE/SYSTEM_INPUT_DEVICE "
            "or [devices] in config.toml) resolved to the same input device "
            f"[{mic_dev}] {name}. Choose separate devices for bot-dual."
        )


def _log_dual_inputs(
    pa,
    mic_dev: int,
    system_dev: int,
    *,
    mic_label: str | None = None,
    system_label: str | None = None,
) -> None:
    mic_info = pa.get_device_info_by_index(mic_dev)
    system_info = pa.get_device_info_by_index(system_dev)
    mic_suffix = f" ({mic_label})" if mic_label else ""
    system_suffix = f" ({system_label})" if system_label else ""
    logger.info(
        f"Mic input:    [{mic_dev}] {_shown_name(mic_info['name'])}{mic_suffix}"
    )
    logger.info(
        f"System input: [{system_dev}] {_shown_name(system_info['name'])}{system_suffix}"
    )
