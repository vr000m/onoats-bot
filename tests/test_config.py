"""Config loader: config.toml load + env-override precedence (env > file > default)."""

from __future__ import annotations

import textwrap

import pytest
from onoats.config import (
    OnoatsConfig,
    load_config,
    normalize_launchd_label,
    stt_model_owner,
)

_CONFIG = textwrap.dedent(
    """
    [devices]
    mic = "MacBook Pro Microphone"
    system = "BlackHole 2ch"

    [stt]
    service = "deepgram"
    model = "nova-2"

    [speakers]
    me = "Varun"
    them = "Caller"

    [categories]
    set = ["work", "personal"]

    [tuning]
    silence_timeout_sec = 120
    segment_hint_threshold = 45
    """
)


def _write_config(tmp_path) -> object:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(_CONFIG)
    return load_config(config_path=cfg_path, secrets_path=tmp_path / "secrets.env")


def test_missing_config_yields_defaults(tmp_path, monkeypatch):
    for var in ("STT_SERVICE", "STT_MODEL", "SILENCE_TIMEOUT_SEC", "ONOATS_CATEGORIES"):
        monkeypatch.delenv(var, raising=False)
    cfg = load_config(
        config_path=tmp_path / "absent.toml", secrets_path=tmp_path / "absent.env"
    )
    assert isinstance(cfg, OnoatsConfig)
    assert cfg.stt_service == "whisper"  # built-in default
    assert cfg.silence_timeout_sec == 300.0
    assert cfg.category_set == {"uncategorized"}


def test_config_file_values_load(tmp_path, monkeypatch):
    for var in ("STT_SERVICE", "STT_MODEL", "SILENCE_TIMEOUT_SEC", "MIC_INPUT_DEVICE"):
        monkeypatch.delenv(var, raising=False)
    cfg = _write_config(tmp_path)
    assert cfg.stt_service == "deepgram"
    assert cfg.stt_model == "nova-2"
    assert cfg.mic_device == "MacBook Pro Microphone"
    assert cfg.system_device == "BlackHole 2ch"
    assert cfg.silence_timeout_sec == 120.0
    assert cfg.segment_hint_threshold == 45.0
    assert cfg.category_set == {"work", "personal", "uncategorized"}


def test_env_overrides_file(tmp_path, monkeypatch):
    cfg = _write_config(tmp_path)
    # File says deepgram/nova-2; env must win.
    monkeypatch.setenv("STT_SERVICE", "whisper")
    monkeypatch.setenv("STT_MODEL", "large-v3")
    monkeypatch.setenv("SILENCE_TIMEOUT_SEC", "600")
    assert cfg.stt_service == "whisper"
    assert cfg.stt_model == "large-v3"
    assert cfg.silence_timeout_sec == 600.0


def test_secrets_env_precedence(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    (tmp_path / "secrets.env").write_text(
        "DEEPGRAM_API_KEY=from_file_xxxxxxxxxxxxxxxx\n"
    )
    cfg = load_config(
        config_path=tmp_path / "absent.toml", secrets_path=tmp_path / "secrets.env"
    )
    # File secret is read when env is absent.
    assert cfg.get_secret("DEEPGRAM_API_KEY") == "from_file_xxxxxxxxxxxxxxxx"
    # Process env wins when present.
    monkeypatch.setenv("DEEPGRAM_API_KEY", "from_env_yyyyyyyyyyyyyyyy")
    assert cfg.get_secret("DEEPGRAM_API_KEY") == "from_env_yyyyyyyyyyyyyyyy"


def test_normalize_launchd_label_shared_strip_empty_validate_sequence():
    """gauntlet round-4 finding 1: `OnoatsConfig.stt_launchd_label` and
    `onoats init`'s config-carry-over (`init.py`) both need the exact same
    strip -> empty-as-None -> allowlist-validate sequence for a *string*
    label; extracted to `normalize_launchd_label` so the two callers can't
    independently drift on "absent" vs "malformed" (they did, twice, in
    rounds 5 and 6)."""
    # Whitespace-padded but otherwise well-formed: strips, then validates.
    assert (
        normalize_launchd_label(" pipecat.stt-server.nemotron ")
        == "pipecat.stt-server.nemotron"
    )
    # Empty/whitespace-only normalizes to absent, not "malformed".
    assert normalize_launchd_label("") is None
    assert normalize_launchd_label("   ") is None
    assert normalize_launchd_label(None) is None
    # Well-formed but with an interior character the allowlist rejects.
    assert normalize_launchd_label("bad label;rm") is None


def test_blank_stt_launchd_label_env_var_disables_kickstart(tmp_path, monkeypatch):
    """Round-9 finding: `stt_launchd_label`'s docstring promises that an
    empty/whitespace-only value "from either source" normalizes to `None`, but
    `_env_or` reads a blank env var as *absent* and falls through to
    config.toml — so `STT_LAUNCHD_LABEL=` in a plist or shell wrapper silently
    kept kickstarting whatever label config.toml named, and there was no way
    to turn self-healing off from the environment at all. Presence, not
    truthiness, is the question an explicit override asks."""
    from onoats.config import OnoatsConfig

    cfg = OnoatsConfig(raw={"stt": {"launchd_label": "pipecat.stt-server"}})
    monkeypatch.delenv("STT_LAUNCHD_LABEL", raising=False)
    assert cfg.stt_launchd_label == "pipecat.stt-server"

    for blank in ("", "   ", "\t"):
        monkeypatch.setenv("STT_LAUNCHD_LABEL", blank)
        assert cfg.stt_launchd_label is None, blank

    # A real env value still wins over config.toml, unchanged.
    monkeypatch.setenv("STT_LAUNCHD_LABEL", "pipecat.stt-server.nemotron")
    assert cfg.stt_launchd_label == "pipecat.stt-server.nemotron"


def test_diarization_flag_resolution(monkeypatch):
    """env ONOATS_DIARIZATION > [stt].diarization > default False."""
    monkeypatch.delenv("ONOATS_DIARIZATION", raising=False)
    assert OnoatsConfig(raw={}).diarization is False
    assert OnoatsConfig(raw={"stt": {"diarization": True}}).diarization is True
    assert OnoatsConfig(raw={"stt": {"diarization": False}}).diarization is False
    assert OnoatsConfig(raw={"stt": {"diarization": "on"}}).diarization is True

    for truthy in ("1", "true", "TRUE", "yes", "On"):
        monkeypatch.setenv("ONOATS_DIARIZATION", truthy)
        assert OnoatsConfig(raw={}).diarization is True, truthy
    # env wins over the file in both directions
    monkeypatch.setenv("ONOATS_DIARIZATION", "0")
    assert OnoatsConfig(raw={"stt": {"diarization": True}}).diarization is False
    monkeypatch.setenv("ONOATS_DIARIZATION", "true")
    assert OnoatsConfig(raw={"stt": {"diarization": False}}).diarization is True
    # blank env falls through to the file
    monkeypatch.setenv("ONOATS_DIARIZATION", "  ")
    assert OnoatsConfig(raw={"stt": {"diarization": True}}).diarization is True


def test_diarization_flag_garbage_is_false_with_warning(monkeypatch):
    import onoats.config as cfgmod
    from loguru import logger

    monkeypatch.delenv("ONOATS_DIARIZATION", raising=False)
    monkeypatch.setattr(cfgmod, "_warned_diarization_values", set())
    records: list[str] = []
    sink = logger.add(lambda m: records.append(str(m)), level="WARNING")
    try:
        assert OnoatsConfig(raw={"stt": {"diarization": "maybe"}}).diarization is False
    finally:
        logger.remove(sink)
    assert len(records) == 1 and "diarization" in records[0]


def test_diarization_flag_garbage_warns_once_across_reads_and_configs(monkeypatch):
    """The flag is read at several startup sites (each often on its own config
    object): one WARNING per process per bad value, not one per read."""
    import onoats.config as cfgmod
    from loguru import logger

    monkeypatch.delenv("ONOATS_DIARIZATION", raising=False)
    monkeypatch.setattr(cfgmod, "_warned_diarization_values", set())
    records: list[str] = []
    sink = logger.add(lambda m: records.append(str(m)), level="WARNING")
    try:
        for _ in range(3):
            cfg = OnoatsConfig(raw={"stt": {"diarization": "ture"}})
            assert cfg.diarization is False
            assert cfg.diarization is False
        OnoatsConfig(raw={"stt": {"diarization": "tuer"}}).diarization  # new value
    finally:
        logger.remove(sink)
    assert len(records) == 2


# --- diarization flag: env ONOATS_DIARIZATION > [stt] diarization > False ---


def test_diarization_defaults_off(monkeypatch):
    monkeypatch.delenv("ONOATS_DIARIZATION", raising=False)
    assert OnoatsConfig(raw={}).diarization is False
    assert OnoatsConfig(raw={"stt": {"service": "websocket"}}).diarization is False


def test_diarization_from_toml(monkeypatch):
    monkeypatch.delenv("ONOATS_DIARIZATION", raising=False)
    assert OnoatsConfig(raw={"stt": {"diarization": True}}).diarization is True
    assert OnoatsConfig(raw={"stt": {"diarization": False}}).diarization is False


def test_diarization_env_on_beats_toml_off(monkeypatch):
    monkeypatch.setenv("ONOATS_DIARIZATION", "1")
    assert OnoatsConfig(raw={"stt": {"diarization": False}}).diarization is True


def test_diarization_env_off_beats_toml_on(monkeypatch):
    monkeypatch.setenv("ONOATS_DIARIZATION", "0")
    assert OnoatsConfig(raw={"stt": {"diarization": True}}).diarization is False


def test_diarization_env_only_no_toml(monkeypatch):
    monkeypatch.setenv("ONOATS_DIARIZATION", "true")
    assert OnoatsConfig(raw={}).diarization is True


def test_diarization_blank_env_falls_through_to_toml(monkeypatch):
    monkeypatch.setenv("ONOATS_DIARIZATION", "   ")
    assert OnoatsConfig(raw={"stt": {"diarization": True}}).diarization is True


def test_diarization_resolves_from_config_file(tmp_path, monkeypatch):
    monkeypatch.delenv("ONOATS_DIARIZATION", raising=False)
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        textwrap.dedent(
            """
            [stt]
            service = "websocket"
            diarization = true
            """
        )
    )
    cfg = load_config(config_path=cfg_path, secrets_path=tmp_path / "secrets.env")
    assert cfg.diarization is True


def test_diarization_idle_remint_sec_resolution(monkeypatch):
    monkeypatch.delenv("ONOATS_DIARIZATION_IDLE_REMINT_SEC", raising=False)
    monkeypatch.delenv("ONOATS_DIARIZATION_IDLE_REMINT_SEC_DEFAULT", raising=False)
    assert OnoatsConfig(raw={}).diarization_idle_remint_sec is None
    toml = {"stt": {"diarization_idle_remint_sec": 900}}
    assert OnoatsConfig(raw=toml).diarization_idle_remint_sec == 900.0
    monkeypatch.setenv("ONOATS_DIARIZATION_IDLE_REMINT_SEC", "1800")
    assert OnoatsConfig(raw=toml).diarization_idle_remint_sec == 1800.0
    monkeypatch.setenv("ONOATS_DIARIZATION_IDLE_REMINT_SEC", "  ")
    assert OnoatsConfig(raw=toml).diarization_idle_remint_sec == 900.0


def test_diarization_idle_remint_sec_default_env_only_fills_a_gap(monkeypatch):
    monkeypatch.delenv("ONOATS_DIARIZATION_IDLE_REMINT_SEC", raising=False)
    monkeypatch.setenv("ONOATS_DIARIZATION_IDLE_REMINT_SEC_DEFAULT", "3600")
    assert OnoatsConfig(raw={}).diarization_idle_remint_sec == 3600.0
    toml = {"stt": {"diarization_idle_remint_sec": 900}}
    assert OnoatsConfig(raw=toml).diarization_idle_remint_sec == 900.0
    monkeypatch.setenv("ONOATS_DIARIZATION_IDLE_REMINT_SEC", "1800")
    assert OnoatsConfig(raw={}).diarization_idle_remint_sec == 1800.0
    monkeypatch.delenv("ONOATS_DIARIZATION_IDLE_REMINT_SEC")
    monkeypatch.setenv("ONOATS_DIARIZATION_IDLE_REMINT_SEC_DEFAULT", "soon")
    assert OnoatsConfig(raw={}).diarization_idle_remint_sec is None
    # A blank config value is "unset" (as parse_idle_remint_sec reads it), so the
    # wrapper default still applies; an invalid explicit value does not fall
    # through to it.
    monkeypatch.setenv("ONOATS_DIARIZATION_IDLE_REMINT_SEC_DEFAULT", "3600")
    for blank in ("", "   "):
        toml = {"stt": {"diarization_idle_remint_sec": blank}}
        assert OnoatsConfig(raw=toml).diarization_idle_remint_sec == 3600.0
    toml = {"stt": {"diarization_idle_remint_sec": "soon"}}
    assert OnoatsConfig(raw=toml).diarization_idle_remint_sec is None


def test_diarization_idle_remint_sec_upper_bound_is_inclusive(monkeypatch):
    monkeypatch.delenv("ONOATS_DIARIZATION_IDLE_REMINT_SEC", raising=False)
    monkeypatch.delenv("ONOATS_DIARIZATION_IDLE_REMINT_SEC_DEFAULT", raising=False)
    at = {"stt": {"diarization_idle_remint_sec": "1e9"}}
    assert OnoatsConfig(raw=at).diarization_idle_remint_sec == 1e9
    over = {"stt": {"diarization_idle_remint_sec": "1000000001"}}
    assert OnoatsConfig(raw=over).diarization_idle_remint_sec is None


@pytest.mark.parametrize("bad", ["soon", "0", "-5", "inf", "nan", "1e305", True])
def test_diarization_idle_remint_sec_invalid_falls_back_to_default(monkeypatch, bad):
    monkeypatch.delenv("ONOATS_DIARIZATION_IDLE_REMINT_SEC", raising=False)
    monkeypatch.delenv("ONOATS_DIARIZATION_IDLE_REMINT_SEC_DEFAULT", raising=False)
    cfg = OnoatsConfig(raw={"stt": {"diarization_idle_remint_sec": bad}})
    assert cfg.diarization_idle_remint_sec is None


_INVALID_SEC = ["soon", 0, "0", -5, "inf", "nan", "1e400", 10**400, True, [1]]


@pytest.mark.parametrize("layer", ["env", "file", "default variable"])
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("  ", None),
        (0.25, 0.25),
        ("0.25", 0.25),
        (1, 1.0),
        (2.5, 2.5),  # above 1 s: turns the check off
        *((bad, None) for bad in _INVALID_SEC),
    ],
)
def test_diarization_other_speaker_sec_value_by_layer(
    monkeypatch, layer, value, expected
):
    import onoats.config as cfgmod
    from loguru import logger

    name = "ONOATS_DIARIZATION_OTHER_SPEAKER_SEC"
    monkeypatch.delenv(name, raising=False)
    # A lower layer, for a value that is unset or invalid.
    monkeypatch.setenv(f"{name}_DEFAULT", "0.7")
    monkeypatch.setattr(cfgmod, "_warned_diarization_values", set())
    stt: dict = {}
    if layer == "env":
        stt["diarization_other_speaker_sec"] = 0.6
        if value is not None:
            monkeypatch.setenv(name, str(value))
    elif layer == "file":
        if value is not None:
            stt["diarization_other_speaker_sec"] = value
    elif value is None:
        monkeypatch.delenv(f"{name}_DEFAULT")
    else:
        monkeypatch.setenv(f"{name}_DEFAULT", str(value))
    unset = value in (None, "  ")
    if unset:
        expected = {"env": 0.6, "file": 0.7, "default variable": None}[layer]

    records: list[str] = []
    sink = logger.add(lambda m: records.append(str(m)), level="WARNING")
    try:
        for _ in range(2):  # read at several startup sites
            cfg = OnoatsConfig(raw={"stt": stt})
            assert cfg.diarization_other_speaker_sec == expected
    finally:
        logger.remove(sink)
    invalid = not unset and expected is None
    assert len(records) == invalid
    assert all("diarization_other_speaker_sec" in record for record in records)


def test_parse_diarization_value_distinguishes_absent_off_and_garbage():
    """One owner of the absent-vs-off rule for both the runtime reader and
    `onoats init`: absent (None / blank) is None, off is False, garbage raises."""
    from onoats.config import parse_diarization_value

    for absent in (None, "", "   "):
        assert parse_diarization_value(absent) is None, absent
    for off in (False, 0, "0", "false", " OFF ", "no"):
        assert parse_diarization_value(off) is False, off
    for on in (True, 1, "1", "true", " Yes ", "on"):
        assert parse_diarization_value(on) is True, on
    for garbage in ("maybe", "ture", 2, 1.0):
        with pytest.raises(ValueError):
            parse_diarization_value(garbage)


@pytest.mark.parametrize(
    ("stt", "env", "expected"),
    [
        # Each service has its own model, and a default when it has none.
        ({"service": "deepgram"}, None, "nova-3-general"),
        ({"service": "whisper"}, None, ""),
        ({"service": "deepgram", "deepgram": {"model": "nova-2"}}, None, "nova-2"),
        ({"service": "whisper", "deepgram": {"model": "nova-2"}}, None, ""),
        # Its own table beats the older shared key; STT_MODEL beats both.
        (
            {"service": "deepgram", "model": "base", "deepgram": {"model": "nova-2"}},
            None,
            "nova-2",
        ),
        (
            {"service": "deepgram", "deepgram": {"model": "nova-2"}},
            "nova-3-medical",
            "nova-3-medical",
        ),
        # The shared key still works, unless it names the other service's model.
        ({"service": "deepgram", "model": "nova-2"}, None, "nova-2"),
        ({"service": "deepgram", "model": "base"}, None, "base"),
        ({"service": "deepgram", "model": "large-v3-turbo"}, None, "nova-3-general"),
        ({"service": "whisper", "model": "nova-3"}, None, ""),
        ({"service": "whisper", "model": "large-v3"}, None, "large-v3"),
        ({"service": "deepgram", "model": "base.en"}, None, "nova-3-general"),
        ({"service": "deepgram", "model": "turbo"}, None, "nova-3-general"),
        ({"service": "whisper", "model": "base-meeting"}, None, ""),
        # The websocket server picks its own model.
        ({"service": "websocket", "model": "base"}, None, ""),
        ({"service": "websocket", "websocket": {"model": "x"}}, "nova-3", ""),
        # Malformed tables read as unset.
        ({"service": "deepgram", "deepgram": "nova-2"}, None, "nova-3-general"),
        (
            {"service": "deepgram", "deepgram": {"model": 3}, "model": " "},
            None,
            "nova-3-general",
        ),
    ],
)
def test_stt_model_is_resolved_per_service(monkeypatch, stt, env, expected):
    for var in ("STT_SERVICE", "STT_MODEL"):
        monkeypatch.delenv(var, raising=False)
    if env:
        monkeypatch.setenv("STT_MODEL", env)
    assert OnoatsConfig(raw={"stt": stt}).stt_model == expected


@pytest.mark.parametrize(
    ("shared", "deepgram", "whisper"),
    [
        # Each service's model when only the older shared key is set.
        (None, "nova-3-general", ""),
        ("  ", "nova-3-general", ""),
        # Deepgram's names, any case.
        ("nova-2", "nova-2", ""),
        ("Enhanced-Phonecall", "Enhanced-Phonecall", ""),
        ("base-general", "base-general", ""),
        ("base-meeting", "base-meeting", ""),
        ("base-phonecall", "base-phonecall", ""),
        ("base-finance", "base-finance", ""),
        ("base-conversationalai", "base-conversationalai", ""),
        ("base-voicemail", "base-voicemail", ""),
        ("base-video", "base-video", ""),
        # Whisper's names and any path, even one that starts like Deepgram's.
        ("large-v3", "nova-3-general", "large-v3"),
        ("base.en", "nova-3-general", "base.en"),
        ("./base-ct2", "nova-3-general", "./base-ct2"),
        ("nova-lab/whisper-ct2", "nova-3-general", "nova-lab/whisper-ct2"),
        # Flux.
        ("flux-general-en", "flux-general-en", ""),
        # Unclear: `base` is both services'; the others can be a local Whisper
        # model directory or a custom Deepgram model.
        ("base", "base", "base"),
        ("base-ct2", "base-ct2", "base-ct2"),
        ("nova-whisper-ct2", "nova-whisper-ct2", "nova-whisper-ct2"),
        ("nova-3-ct2", "nova-3-ct2", "nova-3-ct2"),
        ("medium-calls", "medium-calls", "medium-calls"),
        # Not a string: unset, never its Python spelling.
        (["nova-3"], "nova-3-general", ""),
        ({"a": "nova-3"}, "nova-3-general", ""),
        (3, "nova-3-general", ""),
        (True, "nova-3-general", ""),
    ],
    ids=repr,
)
def test_shared_stt_model_reaches_only_a_service_it_fits(
    monkeypatch, shared, deepgram, whisper
):
    for var in ("STT_SERVICE", "STT_MODEL"):
        monkeypatch.delenv(var, raising=False)
    for service, expected in (("deepgram", deepgram), ("whisper", whisper)):
        stt = {"service": service} | ({} if shared is None else {"model": shared})
        assert OnoatsConfig(raw={"stt": stt}).stt_model == expected, service
        # A malformed own table changes nothing; a good one always wins.
        malformed = stt | {service: {"model": ["x"]}}
        assert OnoatsConfig(raw={"stt": malformed}).stt_model == expected, service
        own = stt | {service: {"model": "own"}}
        assert OnoatsConfig(raw={"stt": own}).stt_model == "own", service


@pytest.mark.parametrize(
    ("owner", "names"),
    [
        (
            "deepgram",
            """nova nova-general nova-phonecall nova-medical nova-2 nova-2-general
            nova-2-meeting nova-2-phonecall nova-2-voicemail nova-2-finance
            nova-2-conversationalai nova-2-video nova-2-medical nova-2-drivethru
            nova-2-automotive nova-2-atc nova-3 nova-3-general nova-3-medical
            nova-3-pharma enhanced enhanced-general enhanced-meeting
            enhanced-phonecall enhanced-finance base-general base-meeting
            base-phonecall base-voicemail base-finance base-conversationalai
            base-video flux-general-en flux-general-en-v1.0 flux-general-en-v1.5
            flux-general-multi flux-general-multi-v1.0 flux-general-multi-v1.5
            NOVA-3-Medical""",
        ),
        (
            "whisper",
            """tiny tiny.en base.en small small.en medium medium.en large large-v1
            large-v2 large-v3 large-v3-turbo large-v3-turbo-q4 turbo distil-small.en
            distil-medium.en distil-large-v2 distil-large-v3.5 Large-V3
            ./nova-3 ~/m/nova-3 openai/whisper-small""",
        ),
        (
            None,
            """base base-ct2 base-medical nova-whisper-ct2 nova-meeting nova-lab nova2
            nova- nova-2- nova-2-ct2 nova-3-ct2 nova-3-meeting nova-4 enhanced-ct2
            enhanced-video flux flux-ct2 flux-general flux-general-ct2
            tiny-ct2 small-calls medium-calls large-calls largest turbo-calls
            distil-calls large-v3-customer large-v4 distil-large-v9 base.english whisper-1 meeting-transcriber-ct2""",
        ),
    ],
)
def test_stt_model_owner_recognises_only_published_names(owner, names):
    """A loose match would make a service silently ignore its own custom model."""
    assert {n: stt_model_owner(n) for n in names.split()} == dict.fromkeys(
        names.split(), owner
    )


@pytest.mark.parametrize("devices", ["x", 5, True, ["x"], [{"mic": "x"}], None])
def test_devices_that_is_no_table_reads_as_unset(monkeypatch, devices):
    for var in ("MIC_INPUT_DEVICE", "SYSTEM_INPUT_DEVICE"):
        monkeypatch.delenv(var, raising=False)
    cfg = OnoatsConfig(raw={"devices": devices})
    assert (cfg.mic_device, cfg.system_device) == (None, None)
    assert (cfg.mic_device_source, cfg.system_device_source) == ("default", "default")
    monkeypatch.setenv("MIC_INPUT_DEVICE", "Env Mic")
    assert (cfg.mic_device, cfg.mic_device_source) == ("Env Mic", "from env")


def test_the_table_sections_and_the_audio_keys_are_what_the_settings_read(monkeypatch):
    """`onoats init` writes these back, so one that is missing is lost at a rerun."""
    from onoats.config import TABLE_SECTIONS
    from onoats.init import _AUDIO_KEYS

    monkeypatch.delenv("ONOATS_CATEGORIES", raising=False)
    read = {}

    class Section(dict):
        def __init__(self, name):
            self.keys_read = read.setdefault(name, set())

        def get(self, key, default=None):
            self.keys_read.add(key)
            return default

    class Raw(dict):
        def get(self, name, default=None):
            return Section(name)

    config = OnoatsConfig(raw=Raw())
    for name, member in vars(OnoatsConfig).items():
        if isinstance(member, property):
            getattr(config, name)
    # [devices] and [tuning] have readers of their own, which read a non-table as unset.
    assert set(read) - {"devices", "tuning"} == set(TABLE_SECTIONS)
    assert read["audio"] == set(_AUDIO_KEYS)


@pytest.mark.parametrize("name", ["devices", "tuning", "app", "sst"])
@pytest.mark.parametrize("raw", [{}, {"devices": {}, "tuning": 7, "app": {}}])
def test_table_takes_only_a_listed_section(raw, name):
    with pytest.raises(KeyError):
        OnoatsConfig(raw=raw).table(name)
