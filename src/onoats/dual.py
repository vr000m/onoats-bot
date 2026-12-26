"""Dual-input onoats recorder.

Runs separate microphone and loopback capture branches, keeps them isolated
through VAD and STT, tags final transcription frames as `me` / `them`, and
writes a single chronological session file to the pending/ queue.

Run::

    onoats bot
    onoats bot --live-terminal

Config:
    MIC_INPUT_DEVICE     - Microphone input device index or stable name
    SYSTEM_INPUT_DEVICE  - Loopback input device index or stable name
    SHUTDOWN_DRAIN_TIMEOUT_SEC - Max seconds to drain the pipeline on Ctrl+C so a
                           final in-flight transcript lands before flush (default 8.0)
    SHUTDOWN_CANCEL_TIMEOUT_SEC - Hard-cancel grace (s) if the drain stalls;
                           caps pipecat's 20s default so exit isn't slow (default 2.0)

Notes:
    - INPUT_DEVICE is ignored by the dual-input recorder.
    - The legacy mic-only path remains available as `onoats bot-single`.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Awaitable
from pathlib import Path

from dotenv import load_dotenv
from loguru import logger

# Load project-local development values before capturing RecorderSessionConfig.
# onoats's consolidated config (config.toml + secrets.env) remains the source of
# truth and environment values still override it.
load_dotenv(
    os.path.join(os.path.dirname(__file__), "..", ".env"),
    override=False,
    # Match the `dotenv_values` readers in `onoats.config`: a `$VAR`
    # or `${VAR}` inside a value is a literal, not an interpolation.
    # `.env` is dev-only (`secrets.env` is the real boundary), but one
    # reader silently rewriting values another reader passes through is
    # a divergence worth not having.
    interpolate=False,
)

from onoats._event_loop import run_in_own_thread  # noqa: E402
from onoats.config.audio_devices import PortAudioMissingError  # noqa: E402
from onoats.runtime import (  # noqa: E402
    BOT_NAME,
    PIPELINE_SAMPLE_RATE,
    SHUTDOWN_CANCEL_TIMEOUT_SEC,
    RecorderAlreadyRunningError,
    SttPreflightError,
    _acquire_instance_lock,
    _build_pid_record,
    _create_stt_service,
    _initial_stt_state,
    _install_signal_handlers,
    _mask_log_text,
    _mark_graceful_shutdown_requested,
    _mark_status_rotation,
    _mint_start_epoch,
    _pipeline_ended_by_error,
    _remove_pid_file,
    _restore_terminal,
    _start_keypress_reader,
    _topic_pipeline_tasks,
    _write_pid_file,
    _write_status_running,
    _write_status_stopped,
    flush_and_rotate,
    log_stt_server_rss,
    run_crash_recovery,
    run_recorder_event_loop,
    stop_pipeline_for_shutdown,
    stt_banner,
    wait_or_force,
)
from onoats.stt import diarization_model  # noqa: E402


def _finalize_shutdown_status(
    data_dir: Path,
    pid_path: Path,
    *,
    ended_by_error: bool,
    old_terminal_settings: object | None = None,
    telemetry_cleanup=None,
    owner_record=None,
    status_published: bool = True,
) -> None:
    """Single-writer shutdown tail: write status-stopped BEFORE removing the pid.

    Write ordering (status-file contract): status-stopped FIRST, then the pid is
    removed — so ``onoats status`` (the pid backstop) never observes pid-gone
    while the status file still claims running, and the menu bar's external-stop
    polling never sees an inconsistent half-torn-down state. ``ended_by_error``
    (set in ``run_onoats_dual``'s outer run body) distinguishes a fatal-ErrorFrame
    self-end from a graceful shutdown; the specific cause (capturer-crash vs the
    recorder's own ErrorFrame, mic/system-audio denial) is enriched by the socket
    supervisor, which alone knows the final rc.

    Extracted module-level (rather than left inline in ``_run_shutdown``) so the
    write ordering is exercisable at runtime without booting the recorder stack —
    see ``test_socket_supervisor.py``. Terminal restore + pid removal live here
    too; this runs exactly once per session (the ``_on_shutdown`` de-dup guard
    via ``shutdown_started``/``shutdown_complete`` serialises the two call sites —
    ``_shutdown_watcher`` and the outer ``finally`` block), so it does not need to
    be internally idempotent.
    """
    if status_published and ended_by_error:
        _write_status_stopped(
            data_dir,
            exit_reason="fatal_error_frame",
            last_error=(
                "dual pipeline ended on a fatal ErrorFrame (capture branch "
                "EOF / read-idle / framing failure)"
            ),
        )
    elif status_published:
        _write_status_stopped(data_dir, exit_reason="graceful")
    if telemetry_cleanup is not None:
        try:
            telemetry_cleanup()
        except Exception as exc:
            logger.warning(f"Could not clean up UI telemetry: {exc}")
    _restore_terminal(old_terminal_settings)
    if owner_record is not None:
        _remove_pid_file(pid_path, owner_record=owner_record)
    else:
        _remove_pid_file(pid_path, owner_pid=os.getpid())
    # The single-instance lock is intentionally NOT released here: it is held for
    # the whole process lifetime and the kernel frees it on exit. Releasing now
    # would free the slot while the socket supervisor is still tearing down its
    # capturer (see runtime._release_instance_lock).


async def _shutdown_stt_service(stt_service, label: str) -> None:
    """Best-effort drain for STT services used by the dual-input path.

    The dual pipeline instantiates two Whisper services in one process. When
    shutdown is abrupt, MLX can still have GPU work in flight. Explicitly
    stopping and cleaning up each service gives Pipecat a chance to tear down
    those resources before interpreter exit.
    """

    from pipecat.frames.frames import EndFrame

    stop = getattr(stt_service, "stop", None)
    cleanup = getattr(stt_service, "cleanup", None)

    if stop is not None:
        try:
            await stop(EndFrame())
        except Exception as exc:
            logger.warning(
                f"Shutdown: failed to stop {label} STT service cleanly: {exc}"
            )

    if cleanup is not None:
        try:
            await cleanup()
        except Exception as exc:
            logger.warning(f"Shutdown: failed to clean up {label} STT service: {exc}")


async def _stop_telemetry_publisher(publisher, *, force_exit_event) -> None:
    """Use the publisher's sole lifecycle policy at the production boundary."""
    try:
        await publisher.stop(
            timeout=0.5, force_exit_event=force_exit_event, cleanup=False
        )
    except Exception as exc:
        logger.warning(f"Could not stop UI telemetry publisher: {exc}")


def _generate_call_id() -> str:
    """Return a per-session id for shadow + dump output joining.

    Timestamp at second granularity plus a 6-hex-char suffix so two
    pipelines built within the same wall-clock second do not collide
    (the audio_dump processor opens with append mode — collision would
    silently interleave bytes).
    """
    import secrets
    import time as _time

    return f"{_time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"


def _build_dual_pipeline(
    mic_transport,
    system_transport,
    mic_vad,
    system_vad,
    mic_stt,
    system_stt,
    transcript_buffer,
    silence_detector,
    *,
    live_terminal: bool = False,
    call_id: str | None = None,
    diarization: bool = False,
    diarizer_factory=None,
    idle_remint_sec: float | None = None,
    other_speaker_sec: float | None = None,
):
    from pipecat.pipeline.parallel_pipeline import ParallelPipeline
    from pipecat.pipeline.pipeline import Pipeline

    from onoats.processors.audio_dump import (
        RawAudioDumpProcessor,
        audio_dump_enabled,
        resolve_dump_dir,
    )
    from onoats.processors.live_terminal import LiveTerminalRenderer
    from onoats.processors.smart_turn_shadow import (
        SmartTurnShadowObserver,
        resolve_verdict_dir,
        smart_turn_shadow_enabled,
    )
    from onoats.processors.source_tagger import SourceTagger

    if call_id is None:
        call_id = _generate_call_id()

    mic_arm: list = [mic_transport.input(), mic_vad]
    system_arm: list = [system_transport.input(), system_vad]

    dump_on = audio_dump_enabled()
    shadow_on = smart_turn_shadow_enabled()
    if dump_on and not shadow_on:
        # The dump's stated purpose is offline replay against shadow
        # verdicts joined by call_id — flag the unjoined-output case so
        # an operator who set only one flag notices.
        logger.warning(
            "ONOATS_AUDIO_DUMP=1 but ONOATS_SMART_TURN_SHADOW is unset — "
            "PCM will not be joinable with shadow verdicts."
        )

    if dump_on:
        # PCM dump runs *before* the shadow observer in the arm so the
        # file captures exactly what the analyser sees. Lossless,
        # append-only — see bot/processors/audio_dump.py for format and
        # safety details (O_NOFOLLOW, mode 0o600, size cap).
        dump_dir = resolve_dump_dir()
        logger.info(f"Audio dump enabled (call_id={call_id}, dir={dump_dir})")
        mic_arm.append(
            RawAudioDumpProcessor(source="me", call_id=call_id, dump_dir=dump_dir)
        )
        system_arm.append(
            RawAudioDumpProcessor(source="them", call_id=call_id, dump_dir=dump_dir)
        )

    if shadow_on:
        # `me` validated on 2026-05-04 (303 verdicts in one real call, 54 %
        # reduction in Whisper decodes if commits were SmartTurn-gated).
        # Mirroring to `them` to characterise the model's behaviour on
        # loopback audio (codec-compressed remote speech, occasional
        # music/notifications) before considering the commit-gate flip.
        verdict_dir = resolve_verdict_dir()
        logger.info(
            f"SmartTurn shadow enabled on `me` and `them` (call_id={call_id}, "
            f"verdicts -> {verdict_dir})"
        )
        mic_arm.append(
            SmartTurnShadowObserver(
                source="me",
                sample_rate=PIPELINE_SAMPLE_RATE,
                call_id=call_id,
                verdict_dir=verdict_dir,
            )
        )
        system_arm.append(
            SmartTurnShadowObserver(
                source="them",
                sample_rate=PIPELINE_SAMPLE_RATE,
                call_id=call_id,
                verdict_dir=verdict_dir,
            )
        )

    mic_arm.extend([mic_stt, SourceTagger(source="me", source_order=0)])
    if diarization:
        # Them-arm only. Function-local imports keep `import onoats.dual`
        # free of mlx_audio (the production factory imports it lazily on the
        # worker thread). One timeline per session, shared by feeder
        # (+ its worker) and labeler. The feeder sits IMMEDIATELY before
        # system_stt so nothing between it and the STT can drop/re-chunk
        # audio (shared sample-clock premise); the labeler goes after the
        # SourceTagger.
        from onoats.processors.diarization_feeder import DiarizationFeeder
        from onoats.processors.diarization_labeler import DiarizationLabeler
        from onoats.stt.diarization_timeline import DiarizationTimeline

        timeline = DiarizationTimeline(
            idle_remint_sec=idle_remint_sec, other_speaker_sec=other_speaker_sec
        )
        system_arm.extend(
            [
                DiarizationFeeder(timeline, diarizer_factory),
                system_stt,
                SourceTagger(source="them", source_order=1),
                DiarizationLabeler(timeline),
            ]
        )
    else:
        system_arm.extend([system_stt, SourceTagger(source="them", source_order=1)])

    processors = [
        ParallelPipeline(mic_arm, system_arm),
        transcript_buffer,
    ]
    if live_terminal:
        processors.append(LiveTerminalRenderer())
    processors.append(silence_detector)

    return Pipeline(processors)


def _build_portaudio_transports(cfg):
    """Build the two ``LocalAudioTransport`` branches (today's default path).

    This is the ONLY site that resolves PortAudio devices: it calls
    ``select_dual_input_devices`` (which enumerates PyAudio devices) and
    constructs ``LocalAudioTransport``. The ``socket`` branch never reaches
    here, so socket mode never imports or invokes the PyAudio path.

    Returns ``(mic_transport, system_transport, mic_dev, system_dev)`` where
    ``mic_dev`` / ``system_dev`` are the resolved device indices (logged in the
    startup banner).
    """
    from onoats.config.audio_devices import require_portaudio

    require_portaudio()

    from pipecat.transports.local.audio import (
        LocalAudioTransport,
        LocalAudioTransportParams,
    )

    from onoats.config.audio_devices import select_dual_input_devices

    if os.getenv("INPUT_DEVICE", "").strip():
        logger.info(
            "Dual-input bot ignores INPUT_DEVICE; use MIC_INPUT_DEVICE and SYSTEM_INPUT_DEVICE"
        )

    # Resolve devices through the config loader: env (MIC_INPUT_DEVICE /
    # SYSTEM_INPUT_DEVICE) wins, else config.toml [devices] mic/system written
    # by `onoats init`. Without this the recorder ignored the saved config and
    # re-prompted on every launch.
    mic_input = cfg.mic_device or None
    system_input = cfg.system_device or None
    mic_dev, system_dev = select_dual_input_devices(
        mic_input_env=mic_input,
        system_input_env=system_input,
        mic_source=cfg.mic_device_source,
        system_source=cfg.system_device_source,
    )

    mic_transport = LocalAudioTransport(
        LocalAudioTransportParams(
            audio_in_enabled=True,
            audio_out_enabled=False,
            audio_in_sample_rate=PIPELINE_SAMPLE_RATE,
            input_device_index=mic_dev,
        )
    )
    system_transport = LocalAudioTransport(
        LocalAudioTransportParams(
            audio_in_enabled=True,
            audio_out_enabled=False,
            audio_in_sample_rate=PIPELINE_SAMPLE_RATE,
            input_device_index=system_dev,
        )
    )
    return mic_transport, system_transport, mic_dev, system_dev


def _build_socket_transports(cfg, *, on_mic_level=None, on_system_level=None):
    """Build the two ``UnixSocketAudioTransport`` branches (``AUDIO_SOURCE=socket``).

    Reads the per-branch socket paths from the config loader (``ONOATS_MIC_SOCKET``
    / ``ONOATS_SYSTEM_SOCKET`` env, else ``[audio] mic_socket/system_socket``).
    Imports no PortAudio code and never enumerates PyAudio devices — that is the
    "no PortAudio on the socket path" invariant.

    Never-mix guard: refuses to start if the two sockets resolve to the same
    path. The comparison is on ``Path.expanduser().resolve()``, not raw strings,
    so a symlink or relative-path alias cannot collapse both branches onto one
    socket (which would silently destroy ``me``/``them`` speaker attribution).

    Returns ``(mic_transport, system_transport, mic_label, system_label)`` where
    the labels are the socket paths (logged in the startup banner).
    """

    from onoats.transports.socket_audio import UnixSocketAudioTransport

    mic_socket = cfg.mic_socket
    system_socket = cfg.system_socket
    if not mic_socket or not system_socket:
        raise ValueError(
            "AUDIO_SOURCE=socket requires both mic and system socket paths "
            "(ONOATS_MIC_SOCKET / ONOATS_SYSTEM_SOCKET, or [audio] "
            "mic_socket/system_socket in config.toml); "
            f"got mic_socket={mic_socket!r} system_socket={system_socket!r}"
        )

    # Expand ~ once: asyncio.open_unix_connection does NOT expand ~, so a config
    # path like ~/onoats/mic.sock must be expanded before it reaches the
    # transport or it silently fails to connect. (Supervisor paths are already
    # absolute, so this is a no-op there.)
    mic_path = Path(mic_socket).expanduser()
    system_path = Path(system_socket).expanduser()

    # Never-mix guard: compare RESOLVED paths so a symlink / relative-path alias
    # can't slip two branches onto one socket. Refuse before the pipeline runs.
    mic_resolved = mic_path.resolve()
    system_resolved = system_path.resolve()
    if mic_resolved == system_resolved:
        raise ValueError(
            "AUDIO_SOURCE=socket: mic and system sockets resolve to the SAME path "
            f"({mic_resolved}) — the two branches must never share a socket or "
            "`me`/`them` speaker attribution collapses. mic_socket="
            f"{mic_socket!r}, system_socket={system_socket!r}."
        )

    # Generation nonce (Phase-3 supervisor mints one per launch and exports
    # ONOATS_CAPTURER_NONCE). Threading it into the transports enforces the
    # stale/foreign-generation handshake check: a capturer presenting a missing
    # or wrong nonce on these supervisor-created paths is rejected. None when no
    # supervisor set it (socket mode driven manually) — then no nonce gating.
    expected_nonce = cfg.capturer_nonce

    # Pass the EXPANDED paths to the transports (so ~ actually connects); the
    # returned labels stay fully resolved for the startup banner.
    mic_transport = UnixSocketAudioTransport(
        str(mic_path),
        sample_rate=PIPELINE_SAMPLE_RATE,
        expected_nonce=expected_nonce,
        on_level=on_mic_level,
    )
    system_transport = UnixSocketAudioTransport(
        str(system_path),
        sample_rate=PIPELINE_SAMPLE_RATE,
        expected_nonce=expected_nonce,
        on_level=on_system_level,
    )
    return mic_transport, system_transport, str(mic_resolved), str(system_resolved)


async def run_onoats_dual(
    *,
    live_terminal: bool = False,
    locked_category: str | None = None,
    data_dir: Path | None = None,
    session_config=None,
    config=None,
) -> int:
    from onoats._vendor.store import onoats_data_dir

    # One canonical derivation per session: the socket supervisor resolves the
    # data dir once and passes it in, so its failure stamps and the recorder's
    # own status/pid writes can never target different directories. Standalone
    # callers (the PortAudio path) resolve here as before.
    data_dir = data_dir if data_dir is not None else onoats_data_dir()

    # Claim the single-instance slot BEFORE any capture side effect (PortAudio
    # device open below / socket-transport build). In socket mode the supervisor
    # already holds it (acquired before spawning the capturer), so this is an
    # idempotent no-op; in the PortAudio path this is the early gate. A losing
    # concurrent start raises RecorderAlreadyRunningError here, before it touches
    # an audio device. Held for the process lifetime (kernel releases on exit).
    def acquire_lock() -> None:
        _acquire_instance_lock(data_dir / ".active")

    def record(session_config) -> Awaitable[int]:
        return _record_dual(
            session_config,
            data_dir,
            live_terminal=live_terminal,
            locked_category=locked_category,
        )

    if session_config is not None:
        # From the socket supervisor, whose Start this is: it has checked the config.
        acquire_lock()
        return await record(session_config)

    from onoats import runtime
    from onoats.config import load_config
    from onoats.start_record import run_start

    async def start(start_record) -> int:
        session_config = runtime.RecorderSessionConfig.capture(
            config if config is not None else load_config()
        )
        start_record.audio_source = session_config.audio_source
        if session_config.audio_source == "portaudio":
            # Before the STT check, which can download a model: a bare install
            # that cannot capture must be refused first.
            from onoats.config.audio_devices import require_portaudio

            require_portaudio()
        if session_config.diarization:
            await runtime._preflight_diarization(session_config)
        await start_record.check_stt(session_config)
        return await record(session_config)

    return await run_start(
        start, data_dir, audio_source="portaudio", acquire_lock=acquire_lock
    )


async def _record_dual(
    session_config,
    data_dir: Path,
    *,
    live_terminal: bool,
    locked_category: str | None,
) -> int:
    """Record the session, with the lock held and its STT service checked."""
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.pipeline.runner import PipelineRunner
    from pipecat.pipeline.task import PipelineParams, PipelineTask

    from onoats.processors.dual_silence_detector import DualSilenceDetector
    from onoats.processors.recorder_vad import RecorderVADProcessor
    from onoats.processors.transcript_buffer import TranscriptBuffer

    cfg = session_config
    audio_source = cfg.audio_source
    start_epoch = _mint_start_epoch()
    # One run-wide display-publication gate.  Initial running-status failure
    # disables every later status mutation and telemetry publication without
    # affecting recorder/control/transcript authority.
    status_publication_enabled = [True]

    # Mint the durable transcript identity before display telemetry so the
    # schema-v2 snapshot can attest the exact run written into every JSONL
    # session header. The callback resolves ``telemetry_state`` at delivery
    # time, after socket-mode state has been constructed below.
    telemetry_state = None

    def _publish_transcript(
        text: str, source: str | None, speakers: tuple[str, ...], overlap: bool
    ) -> None:
        if telemetry_state is not None:
            from onoats.display_labels import compose_speaker_label

            speaker_label = None
            if source:
                speaker_label = compose_speaker_label(
                    {"me": "Me", "them": "Them"}.get(source, source),
                    speakers,
                    overlap,
                )
            telemetry_state.set_transcript(text, source, speaker_label)

    effective_remint_sec: float | None = None
    if cfg.diarization:
        # Lazy: pulls numpy, which only diarized runs need here.
        from onoats.stt.diarization_timeline import effective_idle_remint_sec

        # The timeline's own rule, so the header can never name a window the
        # timeline was not built with.
        effective_remint_sec = effective_idle_remint_sec(
            cfg.diarization_idle_remint_sec
        )

    transcript_buffer = TranscriptBuffer(
        data_dir=data_dir,
        segment_hint_threshold=cfg.segment_hint_threshold,
        track_vad_gaps=True,
        use_frame_source=True,
        locked_category=locked_category,
        # Provenance for the session_meta header: what the run was configured
        # with. A runtime degrade does not change it; per-utterance `speakers`
        # is the truth about whether a line was labelled.
        diarization_meta=(diarization_model.provenance() if cfg.diarization else None),
        # Effective window (config/env, else the timeline default) so a
        # consumer never has to re-derive it from private config.
        diarization_idle_remint_sec=effective_remint_sec,
        on_transcript=_publish_transcript if audio_source == "socket" else None,
    )

    # Resolved once, for the STT arms and `_build_dual_pipeline`. Only the system
    # ("them") arm stamps VAD spans; the mic arm never does.
    diarization_on = bool(cfg.diarization)

    # Display-only state exists before transports/services so every callback has
    # a target, but no publisher (and therefore no file) exists until PID and
    # running status publication both succeed below.
    if audio_source == "socket":
        from onoats.ui_telemetry import UITelemetryState

        recorder_pid = os.getpid()
        telemetry_state = UITelemetryState(
            recorder_pid,
            start_epoch,
            transcript_buffer.run_id,
            locked_category=locked_category,
        )
        telemetry_state.set_stt_state("me", _initial_stt_state(cfg.stt_service))
        telemetry_state.set_stt_state(
            "them",
            _initial_stt_state(cfg.stt_service, stamp_segment_samples=diarization_on),
        )

    # Build the two capture-branch transports. The branch is the AUDIO_SOURCE
    # swap seam: `portaudio` keeps today's LocalAudioTransport path verbatim;
    # `socket` reads framed PCM16 from per-branch unix sockets. The socket
    # branch MUST short-circuit PortAudio device resolution entirely — it must
    # neither import nor invoke the PyAudio device-enumeration path
    # (select_dual_input_devices), or socket mode would still touch PortAudio.
    # The last two tuple elements are the source-appropriate input identifier
    # for the startup banner: a PortAudio device index in portaudio mode, a
    # resolved socket path in socket mode. Name them source-neutrally here.
    if audio_source == "socket":
        mic_transport, system_transport, mic_input_label, system_input_label = (
            _build_socket_transports(
                cfg,
                on_mic_level=lambda level: telemetry_state.observe_level("me", level),
                on_system_level=lambda level: telemetry_state.observe_level(
                    "them", level
                ),
            )
        )
    elif audio_source == "portaudio":
        mic_transport, system_transport, mic_input_label, system_input_label = (
            # It asks for a device on a terminal, and waits for macOS: a stop must
            # not have to wait for either.
            await run_in_own_thread(_build_portaudio_transports, cfg)
        )
    else:
        raise ValueError(
            f"Unknown AUDIO_SOURCE {audio_source!r}: expected 'portaudio' or 'socket'"
        )

    # Zero SQLite: the recorder opens no database. It emits files only —
    # a downstream consumer drains the pending/ queue.

    crash_recovery_task = asyncio.create_task(
        run_crash_recovery(data_dir=data_dir, locked_category=locked_category),
        name="dual_crash_recovery",
    )

    # Source-aware gap tracking: TranscriptBuffer only advances its
    # ``last_vad_stop`` when every branch is idle, so cross-branch
    # overlapping speech won't produce spurious silence_gap entries.
    # Enabling this restores Segmenter's ability to split short sessions
    # (segmenter fast-skips no-gap buffers with <=10 utterances).
    async def _rotate_flush(reason: str, continue_session: bool) -> bool:
        """Flush the dual buffer and rotate the session file into pending/.

        The bot no longer runs post-processing inline — a cron worker drains
        the queue. ``continue_session`` distinguishes a continuation flush
        (silence-timeout / Ctrl+T / SIGUSR1 — opens a fresh .active/ session)
        from a terminal flush (EndFrame / shutdown).
        """
        completed = await flush_and_rotate(
            transcript_buffer,
            reason,
            continue_session=continue_session,
            data_dir=data_dir,
            locked_category=locked_category,
        )
        # Stamp last-rotation on the status file after a successful rotation
        # (terminal or continuation) so the menu bar / `onoats status` can show
        # when the session last rolled over.
        if completed and status_publication_enabled[0]:
            _mark_status_rotation(data_dir)
        return completed

    from onoats.recorder_lifecycle import (
        LifecycleRotationError,
        LifecycleStoppingError,
        RecorderLifecycleController,
    )

    lifecycle = RecorderLifecycleController(
        _rotate_flush, mark_graceful=_mark_graceful_shutdown_requested
    )

    async def _flush_continuation(reason: str) -> bool:
        """Continuation-flush entry point for Ctrl+T / SIGUSR1 / silence.

        Signal and keypress handlers call this with a single ``reason``
        string; it always rotates with ``continue_session=True`` so the
        ongoing recording gets a fresh .active/ session.
        """
        try:
            await lifecycle.flush(reason)
        except (LifecycleStoppingError, LifecycleRotationError):
            return False
        return True

    async def on_silence_timeout() -> None:
        await _flush_continuation("Dual silence timeout fired")

    silence_timeout_sec = cfg.silence_timeout_sec
    silence_detector = DualSilenceDetector(
        on_silence_timeout=on_silence_timeout,
        silence_timeout=silence_timeout_sec,
        heartbeat_threshold=cfg.heartbeat_sec,
    )

    mic_vad = RecorderVADProcessor(
        vad_analyzer=SileroVADAnalyzer(sample_rate=PIPELINE_SAMPLE_RATE)
    )
    system_vad = RecorderVADProcessor(
        vad_analyzer=SileroVADAnalyzer(sample_rate=PIPELINE_SAMPLE_RATE)
    )

    # Recovery message capture: only the *first* call's preflight actually
    # probes the endpoint (the second is a `_preflight_cache` hit for the
    # same resolved kwargs — see `_preflight_stt_ws`'s docstring), so at
    # most one of the two calls returns a non-None message. Both calls read
    # the SAME memoized outcome, though: `_preflight_cache` stores the
    # recovery message (not just "a probe ran"), and a cache-hit call
    # replays it into its own `on_recovery`, so neither call needs to be
    # told about the other's result — no `preflight_recovered` relay here.
    # `branch_instance` scopes each instance's LIVE-session status-warning
    # branch (`stt-mic` / `stt-system`) so mic's and system's independent
    # kickstart recoveries can't clear each other's still-unconfirmed
    # warning. The startup preflight's own recovery stays on the shared
    # `stt` branch (one probe, one server), so whichever instance's first
    # transcript event lands first clears it — a system-audio-only session
    # (no mic transcript ever) still clears the shared warning.
    def _stt_callbacks(branch: str) -> dict:
        if telemetry_state is None:
            return {}
        return {
            "on_ready": lambda: telemetry_state.set_stt_state(branch, "ready"),
            "on_recovering": lambda: telemetry_state.set_stt_state(
                branch, "recovering"
            ),
            "on_failed": lambda detail: telemetry_state.set_stt_state(
                branch, "failed", detail
            ),
        }

    mic_result = await _create_stt_service(
        config=session_config,
        data_dir=data_dir,
        branch_instance="mic",
        status_publication_enabled=lambda: status_publication_enabled[0],
        **_stt_callbacks("me"),
    )
    mic_stt = mic_result.service
    system_result = await _create_stt_service(
        config=session_config,
        data_dir=data_dir,
        branch_instance="system",
        stamp_segment_samples=diarization_on,
        status_publication_enabled=lambda: status_publication_enabled[0],
        **_stt_callbacks("them"),
    )
    system_stt = system_result.service
    preflight_recovery_warning = (
        mic_result.preflight_recovery_message
        or system_result.preflight_recovery_message
    )
    # RSS baseline for the stt_server at bot start. Pair with the
    # ``shutdown`` entry logged from `_run_shutdown` to get a free
    # soak datapoint out of every real-world session — no dedicated
    # harness needed.
    await log_stt_server_rss("startup", config=session_config)

    call_id = _generate_call_id()
    logger.info(f"Dual pipeline session call_id={call_id}")

    pipeline = _build_dual_pipeline(
        mic_transport,
        system_transport,
        mic_vad,
        system_vad,
        mic_stt,
        system_stt,
        transcript_buffer,
        silence_detector,
        live_terminal=live_terminal,
        call_id=call_id,
        diarization=diarization_on,
        idle_remint_sec=cfg.diarization_idle_remint_sec,
        other_speaker_sec=cfg.diarization_other_speaker_sec,
    )

    task = PipelineTask(
        pipeline,
        params=PipelineParams(enable_metrics=True, enable_usage_metrics=True),
        idle_timeout_secs=None,
        cancel_timeout_secs=SHUTDOWN_CANCEL_TIMEOUT_SEC,
    )

    await silence_detector.start_monitoring()

    loop = asyncio.get_running_loop()
    shutdown_event = lifecycle.shutdown_event
    force_exit_event = lifecycle.force_exit_event
    # SIGUSR1 is a continuation flush — wired to _flush_continuation.
    _install_signal_handlers(
        shutdown_event,
        force_exit_event,
        _flush_continuation,
        silence_detector,
        loop,
        lifecycle_controller=lifecycle,
    )
    from onoats._atomic_fs import (
        rename_noreplace,
        rename_noreplace_available,
    )
    from onoats.control_socket import ControlServer

    pid_record = _build_pid_record(start_epoch=start_epoch)

    async def _control_flush() -> bool:
        try:
            return await lifecycle.flush("Control socket flush")
        except LifecycleStoppingError:
            return False

    async def _control_stop() -> None:
        await lifecycle.stop("Control socket stop")

    control_server = ControlServer(
        data_dir,
        pid_record,
        on_flush=_control_flush,
        on_stop=_control_stop,
        rename_noreplace=rename_noreplace,
    )
    await control_server.start()
    try:
        pid_path = _write_pid_file(data_dir, start_epoch=start_epoch, record=pid_record)
    except BaseException:
        await control_server.close(force_exit_event=force_exit_event)
        raise
    # Write ordering (status-file contract): pid file FIRST, then status. So a
    # reader that catches us mid-start sees pid-alive (backstop) before the rich
    # status record exists, never the reverse.
    status_published = _write_status_running(
        data_dir,
        audio_source=audio_source,
        stt_label=stt_banner(session_config),
        start_epoch=start_epoch,
        warning=preflight_recovery_warning,
    )
    status_publication_enabled[0] = status_published
    telemetry_publisher = None
    if telemetry_state is not None and status_published:
        from onoats.ui_telemetry import UITelemetryPublisher

        telemetry_publisher = UITelemetryPublisher(
            data_dir,
            telemetry_state,
            rename_noreplace=rename_noreplace,
            rename_noreplace_available=rename_noreplace_available,
        )
        telemetry_publisher.start()

    shutdown_started = False
    shutdown_complete = asyncio.Event()
    old_terminal_settings: object | None = None

    async def _drain_tasks(tasks: set[asyncio.Task], label: str) -> None:
        if not tasks:
            return
        logger.info(f"Shutdown: waiting for {len(tasks)} {label}")
        await wait_or_force(
            asyncio.gather(*tasks, return_exceptions=True),
            label,
            force_exit_event=force_exit_event,
        )

    async def _on_shutdown() -> None:
        nonlocal shutdown_started
        if shutdown_started:
            # Second caller: wait for the first to finish so we don't
            # return early and let the event loop tear down in-flight
            # post-processing tasks.
            await shutdown_complete.wait()
            return
        shutdown_started = True
        try:
            await _run_shutdown()
        finally:
            shutdown_complete.set()

    async def _run_shutdown() -> None:
        nonlocal ended_by_error
        logger.info(
            "Shutdown: graceful dual-input shutdown started. Press Ctrl+C again to force."
        )
        await silence_detector.stop_monitoring()

        if crash_recovery_task and not crash_recovery_task.done():
            logger.info("Shutdown: waiting for crash recovery to finish")
            await wait_or_force(
                crash_recovery_task,
                "crash recovery",
                force_exit_event=force_exit_event,
            )

        if force_exit_event.is_set():
            logger.warning("Shutdown: force exit — skipping flush")
        else:
            # Terminal flush: rotate the final buffer into pending/ for the
            # cron worker. The bot no longer runs post-processing inline.
            try:
                await lifecycle.terminal_rotation("Shutdown")
            except Exception as exc:
                ended_by_error = True
                logger.error(
                    f"Shutdown: flush rotation failed ({exc}). "
                    "See the preceding Flush errors for what reached disk; a "
                    "session file left in .active/ is recovered on the next start."
                )
            # _topic_pipeline_tasks is no longer populated by the bot, but
            # drain it defensively in case a legacy task is still pending.
            await _drain_tasks(_topic_pipeline_tasks, "topic pipeline task(s)")

        logger.info("Shutdown: draining dual STT services")
        await _shutdown_stt_service(mic_stt, "mic")
        await _shutdown_stt_service(system_stt, "system")
        await log_stt_server_rss("shutdown", config=session_config)

        # Display telemetry is not allowed to delay the recorder's force-exit
        # path. Its bounded stop cancels a task that owns no durable data.
        if telemetry_publisher is not None:
            await _stop_telemetry_publisher(
                telemetry_publisher, force_exit_event=force_exit_event
            )

        # Revoke command acceptance and remove only this generation's socket
        # before publishing stopped state or removing its exact PID record.
        await control_server.close(force_exit_event=force_exit_event)

        # Single-writer shutdown tail: status-stopped BEFORE pid removal, plus
        # terminal restore. Extracted to a module-level helper so the write
        # ordering is exercisable at runtime without booting the recorder stack
        # (see test_socket_supervisor.py); ``ended_by_error`` (set in the outer
        # run body) selects the failure detail.
        _finalize_shutdown_status(
            data_dir,
            pid_path,
            ended_by_error=ended_by_error,
            old_terminal_settings=old_terminal_settings,
            telemetry_cleanup=(
                telemetry_publisher.cleanup if telemetry_publisher is not None else None
            ),
            owner_record=pid_record,
            status_published=status_published,
        )
        logger.info("Shutdown: complete")

    async def _shutdown_watcher() -> None:
        await shutdown_event.wait()
        # Graceful drain first (EndFrame) so an in-flight transcription reaches
        # TranscriptBuffer before the flush; hard-cancel fallback on stall/force.
        logger.info("Shutdown: draining dual pipeline (Ctrl+C again to force)")
        await stop_pipeline_for_shutdown(
            task,
            force_exit_event,
            # Only diarized Deepgram has it.
            on_force=getattr(system_stt, "end_requests_now", None),
        )

    asyncio.create_task(_shutdown_watcher(), name="shutdown_watcher_dual")

    logger.info(f"--- {BOT_NAME} dual-input starting ---")
    if locked_category:
        logger.info(f"  Category:         {locked_category} (locked via --category)")
    logger.info(f"  Data dir:         {data_dir}")
    logger.info(f"  STT:              {stt_banner(session_config)}")
    logger.info(f"  Silence timeout:  {silence_timeout_sec}s")
    logger.info(f"  Mic input:        {mic_input_label}")
    logger.info(f"  System input:     {system_input_label}")
    if live_terminal:
        logger.info("  Live terminal:    enabled")

    # Ctrl+T (0x14) is a continuation flush — wired to _flush_continuation.
    old_terminal_settings = _start_keypress_reader(
        _flush_continuation, silence_detector, loop
    )
    runner = PipelineRunner(handle_sigint=False)
    logger.info(
        f"{BOT_NAME} dual-input is listening. "
        "Ctrl+T = flush transcript. Ctrl+C = quit. Ctrl+C twice = force quit."
    )
    ended_by_error = False
    try:
        await runner.run(task)
        # runner.run returned. runner.run returns on ANY terminal state: a
        # graceful EndFrame, a StopFrame, or a CancelFrame (the fatal-error path).
        # We report a failure when the task ended WITHOUT a shutdown request,
        # which is keyed on the load-bearing invariant that — for this recorder's
        # pipeline composition — the only such self-end is a fatal ErrorFrame
        # cancelling the task (a capture branch hit EOF / read-idle / a framing or
        # pump failure and surfaced one). The invariant rests on three concrete
        # guarantees, all of which must hold:
        #   1. the ONLY EndFrame queued into this task is task.stop_when_done() in
        #      runtime.stop_pipeline_for_shutdown, which runs only from
        #      _shutdown_watcher (gated on shutdown_event) — so an EndFrame end
        #      always has shutdown_event set;
        #   2. idle_timeout_secs=None (above) disables the idle self-end;
        #   3. no processor in the dual pipeline emits an EndFrame/StopFrame, and a
        #      socket failure surfaces a CancelFrame (fatal ErrorFrame), not an
        #      EndFrame.
        # If a future processor pushes its own EndFrame/StopFrame outside the
        # shutdown path, this inference breaks — revisit it then. pipecat's
        # on_pipeline_error event (1.3.0 on) would not replace it: it fires for
        # every ErrorFrame that reaches the task, also one the recording survives,
        # and says nothing about an end that no ErrorFrame caused.
        ended_by_error = _pipeline_ended_by_error(shutdown_event, "Dual recorder")
    except BaseException as exc:
        ended_by_error = _pipeline_ended_by_error(
            shutdown_event, "Dual recorder", exception=exc
        )
        raise
    finally:
        await _on_shutdown()
    return 1 if ended_by_error else 0


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="onoats bot",
        description="onoats dual-input recorder",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--source",
        choices=("portaudio", "socket"),
        default=None,
        help=(
            "Capture backend: 'portaudio' (PortAudio/BlackHole devices, the "
            "default) or 'socket' (native capturer over unix sockets). "
            "Overrides AUDIO_SOURCE / config.toml [audio].source for this run."
        ),
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        default=False,
        help=(
            "Accepted for CLI compatibility with the legacy single-input bot. "
            "The dual-input listener still runs in silent mode."
        ),
    )
    parser.add_argument(
        "--category",
        type=str,
        default=None,
        metavar="NAME",
        help=(
            "Lock all segments to this category while preserving summary, tags, "
            "and action-item extraction."
        ),
    )
    parser.add_argument(
        "--live-terminal",
        action="store_true",
        default=False,
        help="Print finalized `Me:` / `Them:` lines to stdout for routing checks.",
    )
    return parser.parse_args(argv)


def _apply_recorder_args(args: argparse.Namespace) -> int | None:
    """Apply the shared post-parse handling for the dual recorder.

    Emits the interactive-mode warning and validates/normalizes ``--category``
    in place. Returns an error rc to abort (non-``None``) or ``None`` to proceed.
    Shared by :func:`main` and the socket supervisor
    (``cli._run_recorder_with_capturer``) so the two launch paths can never drift
    on argument handling.
    """
    if args.interactive:
        logger.warning(
            "Interactive mode is not implemented for the dual-input recorder. "
            "Running in silent mode."
        )
    if args.category:
        from onoats.categories import (
            INVALID_CATEGORY_ERROR_TAG,
            InvalidCategoryError,
            validate_category,
        )

        try:
            args.category = validate_category(args.category)
        except InvalidCategoryError as exc:
            print(INVALID_CATEGORY_ERROR_TAG, file=sys.stderr)
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    return None


def main(argv: list[str] | None = None, *, session_config=None, config=None) -> int:
    """Console entrypoint for the dual-input recorder (``onoats bot``)."""
    args = _parse_args(argv)
    rc = _apply_recorder_args(args)
    if rc is not None:
        return rc
    try:
        rc = run_recorder_event_loop(
            run_onoats_dual(
                live_terminal=args.live_terminal,
                locked_category=args.category,
                session_config=session_config,
                config=config,
            )
        )
    except (
        SttPreflightError,
        RecorderAlreadyRunningError,
        PortAudioMissingError,
    ) as exc:
        print(_mask_log_text(f"\n{exc}\n"), file=sys.stderr)
        return 1
    return rc


if __name__ == "__main__":
    from onoats._event_loop import exit_code_of

    raise SystemExit(exit_code_of(main))
