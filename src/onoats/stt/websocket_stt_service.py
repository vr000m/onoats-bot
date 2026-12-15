"""Pipecat ``STTService`` wrapper over the local ``stt_server`` websocket.

Subclasses Pipecat's ``SegmentedSTTService`` so VAD-driven buffering, branch
VAD subclass dispatch, and ``TranscriptionFrame.finalized=True`` all continue
to work. Each instance owns exactly one websocket session, so onoats's dual
recorder ends up with two independent sessions (``me`` / ``them``) exactly
like the two-in-process Whisper setup it replaces.

Lifecycle wire mapping:

- ``start(StartFrame)``    -> open websocket, ``session.update`` with
  ``turn_detection=null``, await ``session.updated``
- ``run_stt(audio)``       -> ``send_audio`` + ``commit``, wait for
  ``conversation.item.input_audio_transcription.completed``
- ``stop(EndFrame)``       -> parent stop first (on pipecat 1.9+ it drains
  queued segments over the still-open socket), then graceful
  ``session.close`` + socket close
- ``cancel(CancelFrame)``  -> best-effort ``session.cancel``, then close;
  also resolves any in-flight ``_pending`` so ``run_stt`` unwinds promptly
- ``cleanup()``            -> fallback teardown; takes the cancel path if
  Pipecat is already cancelling so we don't wait out ``session.closed`` on
  a server that's still mid-decode.

Both frame-flow (via the pipeline) and direct calls (``bot/dual.py``'s
shutdown helper calls ``stop(EndFrame)`` directly) are covered because
the close helpers are idempotent — ``_graceful_close`` / ``_cancel_and_close``
early-return once ``self._client is None``.

The MLX V1 backend is commit-oriented, so we emit a single finalised
``TranscriptionFrame`` per segment. ``InterimTranscriptionFrame`` is a
no-op in this path.

**Live-session self-healing kickstart** (``launchd_label``/``on_recovery``
constructor params): when the reconnect backoff in ``_ensure_connected`` is
fully exhausted, and a label is configured, and the shared process-wide
cooldown (``onoats.stt.launchd`` — the same registry the startup preflight
path stamps) has elapsed for it, this fires one kickstart via that module's
``try_kickstart`` primitive (the single owner of check-then-stamp-then-kick,
shared with the preflight path), then lets the normal reconnect schedule
continue on the caller's next attempt — no extra blocking wait here. Two
instances racing the same exhaustion only ever produce one kickstart because
``try_kickstart``'s check and stamp happen with no ``await`` between them.
``on_recovery(<message>)`` fires only once a
post-kickstart connect actually succeeds (never merely because
``kickstart_stt_server`` returned ``True``); the cooldown itself is reset
— and ``on_recovery(None)`` fired to clear the warning — only once that
reconnected session sees its first ``transcript.completed``/
``transcript.failed`` event, not on the bare connect.
"""

from __future__ import annotations

import asyncio
import enum
import time
from collections import deque
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass

from loguru import logger
from pipecat.frames.frames import (
    AudioRawFrame,
    CancelFrame,
    EndFrame,
    ErrorFrame,
    Frame,
    StartFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.settings import STTSettings
from pipecat.services.stt_service import SegmentedSTTService
from pipecat.utils.time import time_now_iso8601
from stt_server import TranscriptionClient
from stt_server import protocol as P

# Module reference, not `from ... import <names>`: attribute access through
# the module object is what makes the registry monkeypatch-transparent
# (tests patch `launchd.kickstart_stt_server`, `launchd.REGISTRY`'s methods,
# ... and every read below goes through `launchd.<name>` at call time), which
# is exactly what the four function-local imports this replaced were written
# to achieve — they were never necessary. A top-level import is safe and
# cycle-free: `launchd` is a leaf module that imports nothing from `onoats`.
#
# `safe_exc_text` lives in `onoats._redact`, a leaf module with no `onoats`
# imports, so this is a top-level, cycle-free import of a *public* name —
# not a private symbol reached across a module boundary (`runtime.py` only
# ever imports this `stt` subpackage lazily, to avoid a cycle).
# `_closing` is a leaf module for the same reason and holds the ONE bounded
# teardown both this module and `runtime.py` use: the two construct and tear
# down the same `TranscriptionClient`, and each used to own a teardown policy
# (plus a near-duplicate 5.0s constant) with opposite rules.
from onoats import _closing
from onoats._redact import display_uri, safe_exc_text
from onoats.stt import launchd
from onoats.stt.diarization_timeline import DECODE_TIMEOUT_RATIO, SampleCounter

# Wait at most this long for a decode round trip before surfacing an
# error frame and giving up on the segment. Covers the 16 kHz / 60 s
# server cap plus a little MLX decode slack.
_DECODE_TIMEOUT_SECONDS = 90.0

# The client-close bound is NOT re-aliased here: every close in this module
# goes through `onoats._closing.close_quietly`, which owns
# `CLOSE_TIMEOUT_SEC`. The two modules bound the teardown of the same client
# type, and a second, independently-edited 5.0 is exactly the drift review
# found (one side bounded, one side not).
#
# Bounded wait for the reader task to observe `session.closed` during a
# graceful close. Deliberately its OWN constant: joining a task is not
# closing a client, so the same no-alias reasoning applies in the other
# direction — retuning the client-close bound must not silently retune how
# long shutdown waits on a reader coroutine.
_READER_JOIN_TIMEOUT_SEC = 5.0

# Bounded wait for session.updated after session.update.
_SESSION_READY_TIMEOUT_SECONDS = 5.0

# Bounded wait for `client.connect()` (the server.hello + session.created
# handshake) per reconnect attempt. Without this, a server that accepts the
# TCP/UDS connection but never emits its handshake frames (the event loop is
# alive but its decode path is wedged — websockets' own ping/pong keepalive
# does not catch this) hangs `_ensure_connected` forever: no attempt
# advances, `_maybe_kickstart()` is never reached, and no ErrorFrame is ever
# yielded, all while `_run_stt_lock` blocks every queued VAD segment behind
# it. Mirrors the bound the preflight path already applies to the identical
# call (`runtime._preflight_stt_ws`'s `asyncio.wait_for(client.connect(),
# timeout=timeout_s)`).
_CONNECT_TIMEOUT_SECONDS = 5.0

# Reconnect back-off schedule. Doubles 0.5 → 8.0s before giving up, total
# ~15.5s of wall clock. Sized to cover the LaunchAgent keepalive window
# (the ``ThrottleInterval`` rendered by the external
# ``pipecat-local-stt-server`` repo's plist renderer) plus a
# couple of seconds for the freshly-respawned server to load its MLX
# model, which is the common case where our short retry window fired too
# early and surfaced an ErrorFrame for the segment in flight during a
# restart. The final entry is the delay *before* the last attempt — if
# that attempt also fails, ``_ensure_connected`` re-raises.
_RECONNECT_BACKOFF_SECONDS: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0, 8.0)


class SttConnectionState(enum.StrEnum):
    """Framework-neutral connection lifecycle states."""

    STARTING = "starting"
    READY = "ready"
    RECOVERING = "recovering"
    FAILED = "failed"


@dataclass(frozen=True)
class SttConnectionEvent:
    state: SttConnectionState
    detail: str | None = None


class WebSocketSTTService(SegmentedSTTService):
    """STTService that forwards VAD-delimited audio to the stt_server.

    Audio is PCM16LE mono at ``stt_server.protocol.AUDIO_SAMPLE_RATE_HZ``
    (16000 Hz). Off-rate audio is rejected rather than silently
    resampled — Pipecat's segmented parent buffers raw ``frame.audio``
    and we cannot safely reinterpret mismatched sample rates at this
    seam.
    """

    def __init__(
        self,
        *,
        socket_path: str | None = None,
        host: str | None = None,
        port: int | None = None,
        uri: str | None = None,
        auth_token: str | None = None,
        language: str | None = "en",
        launchd_label: str | None = None,
        instance_name: str | None = None,
        on_recovery: Callable[[str | None], None] | None = None,
        on_preflight_confirmed: Callable[[], None] | None = None,
        on_connection_event: Callable[[SttConnectionEvent], None] | None = None,
        stamp_segment_samples: bool = False,
        **kwargs,
    ) -> None:
        # Pin the parent's sample_rate to the server's fixed wire format
        # so StartFrame cannot silently bump us off-rate. Supply model +
        # language explicitly so STTSettings.validate_complete() doesn't
        # log NOT_GIVEN errors — the server pins the model via launchd env,
        # we just carry a tag for metrics.
        settings = kwargs.pop("settings", None) or STTSettings(
            model="whisper-large-v3-turbo",
            language=language,
        )
        super().__init__(
            sample_rate=P.AUDIO_SAMPLE_RATE_HZ,
            settings=settings,
            **kwargs,
        )
        self._connect_kwargs = dict(
            socket_path=socket_path,
            host=host,
            port=port,
            uri=uri,
            auth_token=auth_token,
        )
        self._language = language
        self._client: TranscriptionClient | None = None
        # The client `_graceful_close` is currently draining. `self._client`
        # is deliberately cleared *before* the awaited teardown (see
        # `_discard_stale`), which also revoked the reader's ownership — so
        # the reader discarded the very `session.closed` event the graceful
        # close was waiting for and the join always burned its full timeout.
        # This is the reader's ownership handle across that window; nothing
        # else reads it.
        self._draining_client: TranscriptionClient | None = None
        self._reader_task: asyncio.Task | None = None
        self._pending: asyncio.Future[str] | None = None
        # Resolved by the reader when a session.updated or error event arrives
        # after session.update; _ensure_connected awaits this before returning
        # so the first commit cannot race the language config.
        self._session_ready: asyncio.Future[None] | None = None
        self._run_stt_lock = asyncio.Lock()
        self._connected = False
        # Backend identity from the most recent server.hello. The model is
        # pinned server-side (launchd env), so the client cannot know it
        # until the handshake completes — these stay None until the first
        # successful connect, then reflect whatever ASR is actually serving.
        self._backend_name: str | None = None
        self._backend_model: str | None = None
        # Self-healing kickstart (live-session path). ``launchd_label``/
        # ``on_recovery`` mirror the preflight path's constructor-injected
        # seam (never read from kwargs). Per-instance state tracks where in
        # the "kickstarted, awaiting confirmation" sequence this instance is
        # so each instance fires its own ``on_recovery`` independently even
        # though the cooldown registry itself is process-wide/shared.
        self._launchd_label = launchd_label
        self._on_recovery = on_recovery
        self._on_connection_event = on_connection_event
        self._connection_state = SttConnectionState.STARTING
        # Identifies this instance in the process-wide unhealthy registry
        # (`onoats.stt.launchd.REGISTRY`), which gates the early cooldown
        # reset so one instance's confirmed transcript is not mistaken for
        # its sibling's health. Typed (`launchd.InstanceToken`) rather than a
        # bare `str` so the registry protocol cannot be satisfied by an
        # arbitrary string that happens to be lying around.
        #
        # Deliberately NOT `id(self)`: CPython reuses a freed object's memory
        # address, so a token from an instance that leaked a registration
        # (torn down without `cleanup()`) could be inherited wholesale by a
        # later instance — silently either stealing or resurrecting an
        # unhealthy mark. `instance_name` ("mic"/"system") is the stable
        # identity the call site (`runtime._create_stt_service`) already has
        # — an opaque identity token to this leaf service, which has no
        # notion of status-warning branches (that concept is owned by
        # `status.stt_branch()`/`format_warning_branch()`; the call site
        # happens to reuse the same string for both purposes, but this class
        # only ever uses it as a registry key). `self.name` (Pipecat's
        # `<Class>#<monotonic counter>`) is the single-pipeline fallback and
        # is never reused within a process.
        self._instance_token = launchd.InstanceToken(instance_name or self.name)
        # True from the moment this instance's own reconnect exhaustion
        # triggers a kickstart until that instance's *next* successful
        # connect — gates the one-time "server restarted automatically"
        # on_recovery call.
        self._kickstart_awaiting_connect = False
        # Monotonic deadline for the flag above. Without it, a kickstart that
        # launchd accepted but that never actually brought the server back
        # leaves the flag armed indefinitely — a much later, wholly unrelated
        # reconnect would then emit a stale "server restarted automatically"
        # warning. The window is `KICKSTART_CONFIRM_WINDOW_SEC`, deliberately
        # NOT the 30s cooldown: the confirming reconnect is demand-driven (the
        # next VAD-triggered segment) and can itself burn ~15.5s of backoff, so
        # a cooldown-sized window silently dropped genuine recoveries — and
        # with them the arming of `_kickstart_awaiting_transcript`, so the
        # cooldown never reset either.
        self._kickstart_awaiting_connect_until = 0.0
        # True from that successful post-kickstart connect until the first
        # transcript.completed/transcript.failed event on it — gates the
        # cooldown reset + on_recovery(None) clear.
        self._kickstart_awaiting_transcript = False
        # Separate gate for a recovery that happened during the STARTUP
        # PREFLIGHT, against a throwaway ``TranscriptionClient`` before this
        # instance existed — so this instance's own connect-triggered path
        # above never runs for it. Without it, the warning the preflight
        # recovery threads into the session's initial status record
        # (``_create_stt_service`` / ``dual.py``) would linger in ``onoats
        # status``/the menu bar for the whole session even once STT is
        # healthy. It is a distinct gate (not a seed of the live one) because
        # it clears a DIFFERENT status branch: the preflight recovery is one
        # probe of one shared server, so it lands on the shared ``stt``
        # branch, while this instance's own live recoveries land on its
        # instance-scoped ``stt-mic``/``stt-system`` branch.
        self._on_preflight_confirmed = on_preflight_confirmed
        self._preflight_confirm_pending = on_preflight_confirmed is not None
        # Segment-sample stamping (them-channel diarization; system arm only).
        # ``_sample_counter`` is the same helper the upstream feeder uses, so
        # both count the 16 kHz sample clock identically. ``_span_queue`` holds
        # one entry per segment pipecat will hand to ``run_stt``, in VAD-stop
        # order: pipecat 1.3.0-1.8.x run ``run_stt`` INLINE inside
        # ``process_frame(VADUserStoppedSpeakingFrame)`` (so the queue never
        # holds more than one), 1.9+ queue the segment and ONE task drains the
        # queue in order. Either way segments reach ``run_stt`` in the order
        # their VAD-stops were seen, so the entry is appended BEFORE delegating
        # the frame to ``super()`` and popped at the head of ``run_stt``. An
        # entry is ``None`` when the segment must go unstamped; it is kept so
        # later segments stay aligned.
        self._stamp_segment_samples = stamp_segment_samples
        self._sample_counter = SampleCounter()
        self._vad_start_sample: int | None = None
        self._span_queue: deque[tuple[int, int] | None] = deque()

    # ------------------------------------------------------------------
    # Backend identity (populated on connect from server.hello)
    # ------------------------------------------------------------------

    @property
    def backend_name(self) -> str | None:
        """ASR backend the server reported on connect (e.g. ``parakeet``).

        ``None`` until the first successful handshake — the model is pinned
        server-side, so the client cannot know it before connecting.
        """
        return self._backend_name

    @property
    def backend_model(self) -> str | None:
        """Model id the server reported on connect (e.g.
        ``mlx-community/parakeet-tdt-0.6b-v3``). ``None`` until connected."""
        return self._backend_model

    # ------------------------------------------------------------------
    # Pipecat lifecycle
    # ------------------------------------------------------------------

    async def start(self, frame: StartFrame) -> None:
        await super().start(frame)
        if (
            frame.audio_in_sample_rate
            and frame.audio_in_sample_rate != P.AUDIO_SAMPLE_RATE_HZ
        ):
            raise RuntimeError(
                f"WebSocketSTTService requires {P.AUDIO_SAMPLE_RATE_HZ} Hz "
                f"input; StartFrame declared {frame.audio_in_sample_rate} Hz"
            )
        await self._ensure_connected()

    async def stop(self, frame: EndFrame) -> None:
        # Pipecat invokes this via the pipeline AND ``bot/dual.py`` calls it
        # directly during shutdown, bypassing the pipeline. Either way we
        # close the websocket session here rather than leaving it open until
        # cleanup() — but only AFTER the parent's stop has returned:
        #
        # * pipecat 1.3.0-1.8.x: ``run_stt`` runs inline in the VAD-stop
        #   handler, so nothing is queued by now and ``super().stop()`` never
        #   touches the socket; the order is immaterial.
        # * pipecat 1.9+: ``SegmentedSTTService.stop()`` awaits its segment
        #   task, which transcribes every still-queued segment through
        #   ``run_stt`` over THIS websocket. Closing first would detach the
        #   client mid-drain: a late ``transcript.completed`` is ignored and
        #   ``run_stt`` waits out its decode timeout, so the shutdown drain
        #   hard-cancels and loses the final transcript.
        #
        # The close runs in ``finally`` so a raising parent stop cannot leak
        # the session. A *cancelled* drain is the pipeline aborting, so it
        # takes the hard-cancel path (as cleanup() does under
        # ``_cancelling``) instead of waiting out a ``session.closed`` ack;
        # the cancellation itself still propagates. Both closers are
        # idempotent, so the later cleanup() / direct dual.py call no-ops.
        drain_cancelled = False
        try:
            await super().stop(frame)
        except asyncio.CancelledError:
            drain_cancelled = True
            raise
        finally:
            if drain_cancelled:
                await self._cancel_and_close()
            else:
                await self._graceful_close()

    async def cancel(self, frame: CancelFrame) -> None:
        # Direct cancel() during an in-flight run_stt would otherwise leave
        # ``_pending`` unresolved until the 90 s decode timeout. The hard
        # cancel path cancels the pending future and tears the socket down
        # immediately so run_stt unwinds promptly.
        await self._cancel_and_close()
        await super().cancel(frame)

    async def cleanup(self) -> None:
        # Called by the pipeline on task teardown. If the pipeline is
        # cancelling (Ctrl+C / CancelFrame), don't wait out session.closed
        # — the server may still be mid-decode and would burn the full
        # 5 s timeout. Use the hard cancel path instead.
        try:
            if getattr(self, "_cancelling", False):
                await self._cancel_and_close()
            else:
                await self._graceful_close()
        finally:
            # Drop this instance's unhealthy registration so a stopped
            # instance cannot hold its sibling's early cooldown reset hostage
            # for the rest of the process's life.
            if self._launchd_label is not None:
                launchd.clear_unhealthy(self._launchd_label, self._instance_token)
            await super().cleanup()

    # ------------------------------------------------------------------
    # Segment-sample stamping
    # ------------------------------------------------------------------

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        count_before: int | None = None
        if self._stamp_segment_samples:
            count_before = self._track_segment_span(frame)
        await super().process_frame(frame, direction)
        if count_before is not None:
            self._drop_span_of_empty_segment(count_before)

    def _drop_span_of_empty_segment(self, count_before: int) -> None:
        """Undo this stop's span when pipecat 1.18+ queued no segment for it.

        A stop with no audio kept (a turn spoken while muted) returns early
        after decrementing ``_segment_count``, so no ``run_stt`` call will pop
        the span appended for it and every later span would pair with the
        wrong segment. ``segmented_stt_orders_spans`` accepts only that exact
        two-statement guard, so the decrement is the signal. The span is the
        queue's tail: it was appended last, and a consumer only pops the head,
        so it is still there unless its own segment ran. Older pipecat never
        decrements, so this is a no-op there.
        """
        if getattr(self, "_segment_count", count_before) < count_before:
            if self._span_queue:
                self._span_queue.pop()

    def _track_segment_span(self, frame: Frame) -> int | None:
        """Count samples and queue the VAD span BEFORE ``super()`` runs.

        The entry must be appended here, ahead of ``super().process_frame``:
        on pipecat <= 1.8 that call runs ``run_stt`` inline for a VAD-stop
        frame, so an entry appended afterwards would be missing when
        ``run_stt`` pops it.

        Returns pipecat's segment count when this call appended a span for a
        VAD stop (so ``process_frame`` can undo it, see
        :meth:`_drop_span_of_empty_segment`), else ``None``.
        """
        counter = self._sample_counter
        if isinstance(frame, StartFrame):
            counter.reset()
            self._vad_start_sample = None
            self._span_queue.clear()
        elif isinstance(frame, AudioRawFrame):
            counter.add_pcm16_bytes(len(frame.audio))
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            if self._vad_start_sample is not None:
                # pipecat keeps decoding from the FIRST start while the user is
                # still "speaking"; keep that start so the stamp is not narrower
                # than the decoded audio.
                logger.error(
                    f"{self.name}: VAD start while a span is already open; "
                    "keeping the first start"
                )
            else:
                self._vad_start_sample = counter.samples
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            start, self._vad_start_sample = self._vad_start_sample, None
            end = counter.samples
            if not getattr(self, "is_usable", True):
                # pipecat 1.9+ drops the segment of a service that can no
                # longer work: no run_stt call will pop an entry.
                return None
            if start is None:
                logger.error(
                    f"{self.name}: VAD stop without a recorded VAD start; "
                    "leaving this segment unstamped"
                )
                self._span_queue.append(None)
            else:
                self._span_queue.append((start, end))
            return getattr(self, "_segment_count", None)
        return None

    # ------------------------------------------------------------------
    # STTService contract
    # ------------------------------------------------------------------

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame, None]:
        # Pop this segment's span first, before any early return, so a stale
        # span can never be attributed to a later segment.
        span: tuple[int, int] | None = None
        if self._stamp_segment_samples:
            if self._span_queue:
                span = self._span_queue.popleft()
            else:
                logger.error(
                    f"{self.name}: run_stt found no pending VAD span; "
                    "transcription will be unstamped"
                )
        if not audio:
            return

        async with self._run_stt_lock:
            # Keep _ensure_connected inside the lock so two racing run_stt
            # calls can't each spawn their own reader task on the same
            # _client. SegmentedSTTService is single-segment-at-a-time by
            # VAD design, but pipeline cancel boundaries can still race.
            try:
                await self._ensure_connected()
            except Exception as exc:
                # `_ensure_connected` can raise straight from
                # `TranscriptionClient.connect()` (e.g. a malformed
                # STT_WS_URI raises `websockets.exceptions.InvalidURI`,
                # whose own message embeds the raw URI including userinfo)
                # before any of runtime's own redaction ever sees it —
                # sanitize before this reaches the log or a user-visible
                # ErrorFrame. Same leak class as runtime.py's preflight
                # error messages.
                safe_exc = safe_exc_text(exc)
                logger.warning(f"WebSocketSTTService: connect failed: {safe_exc}")
                yield ErrorFrame(error=f"stt_server connect failed: {safe_exc}")
                return

            assert self._client is not None
            loop = asyncio.get_running_loop()
            self._pending = loop.create_future()
            # Scale the decode timeout with audio length so long VAD turns
            # (the server accepts up to MAX_UNCOMMITTED_SECONDS ≈ 300 s)
            # don't trip the client while the server is still decoding.
            audio_seconds = len(audio) / (
                P.AUDIO_SAMPLE_RATE_HZ * P.AUDIO_SAMPLE_WIDTH_BYTES
            )
            decode_timeout = max(
                _DECODE_TIMEOUT_SECONDS, DECODE_TIMEOUT_RATIO * audio_seconds
            )
            try:
                await self.start_processing_metrics()
                # Chunk under MAX_APPEND_BYTES (1 MiB) so long VAD turns
                # don't hit payload_too_large. 512 KiB leaves headroom for
                # websocket framing overhead.
                chunk = 512 * 1024
                for i in range(0, len(audio), chunk):
                    await self._client.send_audio(audio[i : i + chunk])
                await self._client.commit()
                try:
                    text = await asyncio.wait_for(self._pending, timeout=decode_timeout)
                except TimeoutError:
                    # The server is still decoding; a late completed would
                    # otherwise resolve the NEXT segment's pending future with
                    # stale text (no item_id correlation in V1). Drop the
                    # socket so the next run_stt reconnects cleanly.
                    logger.warning(
                        f"{self.name}: decode timed out — resetting connection"
                    )
                    # Decode timeout revokes this branch's last confirmed
                    # handshake.  Publish recovery before tearing the socket
                    # down; only _ensure_connected's next completed handshake
                    # may move the branch back to ready.
                    self._emit_connection_event(SttConnectionState.RECOVERING)
                    await self._discard_stale()
                    yield ErrorFrame(error="stt_server decode timed out")
                    return
            except Exception as exc:
                logger.warning(f"{self.name}: decode failed: {safe_exc_text(exc)}")
                yield ErrorFrame(
                    error=f"stt_server decode failed: {safe_exc_text(exc)}"
                )
                return
            finally:
                await self.stop_processing_metrics()
                self._pending = None

        text = (text or "").strip()
        if text:
            out = TranscriptionFrame(
                text,
                self._user_id,
                time_now_iso8601(),
                self._language,
            )
            if span is not None:
                out.onoats_segment_start_sample = span[0]
                out.onoats_segment_end_sample = span[1]
            yield out

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    async def _ensure_connected(self) -> None:
        if self._connected and self._client is not None:
            return

        if self._connection_state is SttConnectionState.FAILED:
            self._emit_connection_event(SttConnectionState.RECOVERING)

        # Close any stale client/reader from a prior (crashed) session so we
        # don't leak the websocket or race a dying reader with the new one.
        await self._discard_stale()

        # Exponential-backoff reconnect: first attempt is immediate, then
        # the schedule in ``_RECONNECT_BACKOFF_SECONDS`` inserts a delay
        # before each subsequent attempt. Sized to ride out a LaunchAgent
        # ``ThrottleInterval=10`` restart plus a few seconds of MLX model
        # warm-up on the respawned server.
        endpoint = self._endpoint_label()
        last_exc: Exception | None = None
        total_attempts = 1 + len(_RECONNECT_BACKOFF_SECONDS)
        for attempt in range(total_attempts):
            try:
                client = TranscriptionClient(**self._connect_kwargs)
                try:
                    hello = await asyncio.wait_for(
                        client.connect(), timeout=_CONNECT_TIMEOUT_SECONDS
                    )
                except BaseException:
                    # `client` never became `self._client` (that assignment
                    # is below, only on success), so it is invisible to
                    # `_discard_stale()`'s cleanup — close it here or a
                    # wedged server (TCP/UDS accepted, handshake frames never
                    # sent, exactly the case `_CONNECT_TIMEOUT_SECONDS` exists
                    # to catch) leaks one open websocket per attempt. Closing
                    # is safe at any point mid-handshake: `client.close()`
                    # no-ops on a `_ws` that never got set and closes it
                    # otherwise, whether `connect()` timed out or raised
                    # (e.g. the "expected server.hello" `RuntimeError`).
                    # Bounded (`_closing.close_quietly`), not a bare
                    # `await client.close()`: the wedged server this handler
                    # exists for — socket accepted, handshake frames never
                    # sent — is exactly the peer whose closing handshake also
                    # never completes, so an unbounded close here would hang
                    # the reconnect loop the connect timeout just rescued.
                    # `TRANSPORT_ONLY`: no session exists yet to close.
                    await _closing.close_quietly(
                        client, closers=_closing.TRANSPORT_ONLY
                    )
                    raise
                loop = asyncio.get_running_loop()
                self._session_ready = loop.create_future()
                self._client = client
                self._connected = True
                # Start reader BEFORE update_session so the session.updated /
                # error response is routed into _session_ready instead of
                # sitting unread in the socket buffer.
                self._reader_task = asyncio.create_task(
                    self._read_events(client), name=f"{self.name}:ws_reader"
                )
                try:
                    await self._negotiate_session(client)
                except asyncio.CancelledError:
                    # `self._client`/`self._connected` are already set above
                    # (the reader needs them), but the session is not usable
                    # until `session.update` is acked. `CancelledError` is a
                    # `BaseException`, so the attempt loop's `except
                    # Exception` handler below — the one that calls
                    # `_discard_stale()` — never sees it, and the instance
                    # would be left marked "connected" on a session whose
                    # turn-detection settings were never applied; the next
                    # `_ensure_connected` then short-circuits on it. Same
                    # reason the `connect()` handler above uses
                    # `except BaseException`.
                    await self._discard_stale()
                    raise
                # The reader can consume session.updated AND a subsequent
                # close before this task resumes. The acknowledgement alone
                # cannot grant readiness after that newer revocation.
                if (
                    self._client is not client
                    or not self._connected
                    or self._reader_task is None
                    or self._reader_task.done()
                ):
                    raise ConnectionError("STT session ended during negotiation")
                # Backend identity from server.hello — surfaces an operational
                # misconfig (wrong ASR behind STT_WS_SOCKET) directly in the log,
                # and is stashed on the instance so callers (banner, metrics,
                # health) can report the real model the server pinned.
                _backend = hello.get("backend") or {}
                self._backend_name = _backend.get("name")
                self._backend_model = _backend.get("model")
                backend_desc = (
                    f" [backend={self._backend_name} model={self._backend_model}]"
                    if _backend
                    else ""
                )
                if attempt > 0:
                    logger.info(
                        f"{self.name}: reconnected to {endpoint}{backend_desc} "
                        f"on attempt {attempt + 1}"
                    )
                else:
                    logger.info(f"{self.name}: connected to {endpoint}{backend_desc}")
                self._emit_connection_event(SttConnectionState.READY)
                # A kickstart this instance itself triggered (on a prior
                # exhaustion) is confirmed live only once we reach here —
                # fire on_recovery's "restarted" message now, and arm the
                # transcript-event gate that will actually reset the shared
                # cooldown. A bare successful connect never resets the
                # cooldown by itself (Requirements: no time-based fallback).
                if self._kickstart_awaiting_connect:
                    self._kickstart_awaiting_connect = False
                    # A kickstart launchd accepted but that never actually
                    # restored service leaves this pending; past the cooldown
                    # window this connect is no longer attributable to it, so
                    # drop the claim rather than emit a stale "restarted
                    # automatically" message.
                    if time.monotonic() <= self._kickstart_awaiting_connect_until:
                        self._kickstart_awaiting_transcript = True
                        self._fire_recovery(
                            launchd.recovery_message(self._launchd_label)
                        )
                return
            except Exception as exc:
                last_exc = exc
                # Register this instance as unhealthy on its FIRST failed
                # attempt, not at full-backoff exhaustion. The registration
                # blocks a *sibling* instance's confirmed transcript from
                # clearing the shared cooldown stamp early; registering only
                # at exhaustion left a ~15.5s hole in which a sibling that
                # had just started failing was invisible, so its own
                # exhaustion moments later was free to SIGKILL the server the
                # healthy instance was using (see `launchd.mark_unhealthy`).
                # Idempotent (set add); cleared by this instance's next
                # confirmed transcript or by `cleanup()`.
                if self._launchd_label is not None:
                    launchd.mark_unhealthy(self._launchd_label, self._instance_token)
                # Tear down this attempt's client + reader before retrying so
                # late events from the superseded socket can't poison the
                # next attempt's _session_ready / _pending futures.
                await self._discard_stale()
                if attempt + 1 < total_attempts:
                    delay = _RECONNECT_BACKOFF_SECONDS[attempt]
                    logger.warning(
                        f"{self.name}: connect attempt {attempt + 1} failed "
                        f"({safe_exc_text(exc)}) [endpoint={endpoint}], "
                        f"retrying in {delay}s"
                    )
                    await asyncio.sleep(delay)
        if last_exc is None:
            # Not an `assert`: `python -O` strips those, and this one guards
            # the `raise last_exc` below — under `-O` a `None` here became
            # `TypeError: exceptions must derive from BaseException`, losing
            # the real connect failure. The loop cannot leave `last_exc`
            # unset (every path through it either returns or records one), so
            # reaching this is a bug in the loop, not a connect failure.
            raise RuntimeError(
                f"{self.name}: connect loop ended with no recorded exception"
            )
        logger.error(
            f"{self.name}: giving up after {total_attempts} connect attempts to {endpoint}"
        )
        self._emit_connection_event(SttConnectionState.FAILED, safe_exc_text(last_exc))
        # Only a *reachability* failure can plausibly be fixed by restarting
        # the server. A protocol/auth failure (a 401 from a server that is
        # demonstrably up and answering, a TLS error, an unexpected first
        # frame) means the config is wrong, and SIGKILLing a healthy server
        # neither fixes it nor is harmless. This mirrors the contract the
        # preflight path already enforces (`runtime._preflight_stt_ws` only
        # calls `_kickstart_and_retry` from its `TimeoutError`/`OSError`
        # handlers, and `_kickstart_and_retry` only retries those shapes).
        if isinstance(last_exc, (TimeoutError, OSError)):
            await self._maybe_kickstart()
        raise last_exc

    def _emit_connection_event(
        self, state: SttConnectionState, detail: str | None = None
    ) -> None:
        """Publish neutral health events without coupling transport to a UI."""
        event = SttConnectionEvent(state, detail)
        self._connection_state = state
        if self._on_connection_event is None:
            return
        try:
            self._on_connection_event(event)
        except Exception as exc:
            logger.warning(
                f"{self.name}: connection-event callback failed: {safe_exc_text(exc)}"
            )

    async def _negotiate_session(self, client: TranscriptionClient) -> None:
        """Send ``session.update`` and wait for the server's ack.

        Extracted so `_ensure_connected` can wrap exactly this window — the
        one in which the instance is already marked connected but the
        session is not yet usable — in its own `CancelledError` handler.
        """
        await client.update_session(turn_detection=None, language=self._language)
        try:
            await asyncio.wait_for(
                self._session_ready, timeout=_SESSION_READY_TIMEOUT_SECONDS
            )
        except TimeoutError as exc:
            # Re-raise as TimeoutError, not RuntimeError: a server that
            # completes the websocket handshake but never acks
            # session.update is a live-but-wedged server — exactly the
            # reachability failure the `isinstance(last_exc, (TimeoutError,
            # OSError))` kickstart gate in `_ensure_connected` exists to
            # catch — not the auth/TLS/protocol misconfiguration that gate
            # is meant to filter out. A RuntimeError here matched neither
            # branch, so this path used to exhaust all attempts and raise
            # without ever self-healing.
            raise TimeoutError("stt_server did not ack session.update") from exc

    def _fire_recovery(self, message: str | None) -> None:
        """Invoke ``on_recovery`` without ever letting it escape.

        The callback is a status-file writer supplied by the caller. It is
        invoked from inside ``_ensure_connected``'s ``try`` (right after a
        connect that *succeeded*) and from the reader task — in both places a
        raising callback would be misattributed: ``_ensure_connected`` would
        treat an already-established connection as a failed attempt and
        discard the live client, and the reader would log a "reader crashed".
        Recovery reporting is best-effort; the connection is not.
        """
        if self._on_recovery is None:
            return
        try:
            self._on_recovery(message)
        except Exception as exc:
            logger.warning(
                f"{self.name}: on_recovery callback failed: {safe_exc_text(exc)}"
            )

    async def _maybe_kickstart(self) -> None:
        """Best-effort self-heal after the reconnect backoff is exhausted.

        Called only for reachability exhaustion (``TimeoutError``/``OSError``)
        — the caller filters; a protocol/auth failure never reaches here.

        Fires at most once per process-wide cooldown window across every
        ``WebSocketSTTService`` instance sharing ``launchd_label`` (and
        across the startup preflight path, which stamps the same shared
        registry in ``onoats.stt.launchd``) — never once-per-attempt, never
        once-per-instance. The cooldown check and stamp happen back-to-back
        with no ``await`` between them, so two instances exhausting
        concurrently on the same event loop can't both pass the check
        before either stamps.

        Never blocks the caller's own reconnect schedule: this only asks
        launchd to restart the job and stamps the cooldown, then returns.
        The next ``_ensure_connected`` call (triggered by the caller's next
        ``run_stt``) does the actual reconnecting on its normal backoff.
        """
        if self._launchd_label is None:
            return
        # `mark_unhealthy` is NOT called here: `_ensure_connected` already
        # registered this instance on its first failed attempt, ~15.5s before
        # this point (see `launchd.mark_unhealthy` for why the earlier
        # registration matters).
        if await launchd.try_kickstart(self._launchd_label):
            self._kickstart_awaiting_connect = True
            self._kickstart_awaiting_connect_until = (
                time.monotonic() + launchd.KICKSTART_CONFIRM_WINDOW_SEC
            )

    def _endpoint_label(self) -> str:
        """Human-readable connect target for logs — never the raw `uri`.

        `uri` may carry `user:pass@` userinfo (and a `?token=` query), and
        this feeds both error logs and the happy-path "connected to
        {endpoint}" line, so it must never return the raw kwarg verbatim.
        Routed through the same `onoats._redact.display_uri`
        `_display_target` uses, so there is one redaction owner, not two —
        and one owner of the redact-then-strip-query *composition*, which
        was previously open-coded identically in both places.
        """
        kw = self._connect_kwargs
        if kw.get("socket_path"):
            return f"unix:{kw['socket_path']}"
        if kw.get("uri"):
            return display_uri(kw["uri"])
        host = kw.get("host") or "127.0.0.1"
        port = kw.get("port")
        return f"ws://{host}:{port}" if port else f"ws://{host}"

    def _detach_client(
        self, *, draining: bool = False
    ) -> tuple[object | None, asyncio.Task | None]:
        """Take ownership of the live client + reader and clear the instance
        state, returning both as locals.

        The shared preamble of all three teardown paths (`_discard_stale`,
        `_graceful_close`, `_cancel_and_close`), which each re-derived it
        with its own ordering and its own copy of the rationale. The second
        shared step is :meth:`_cancel_and_join_reader`; what legitimately
        still differs between the three is listed on :meth:`_graceful_close`.

        State is cleared BEFORE any awaited teardown, never in a `finally`
        after it: `_closing.close_quietly` re-raises `CancelledError` by
        contract, so every assignment sitting after that await is skipped on
        the cancellation path (Ctrl+C, `CancelFrame`, task cancellation) —
        leaving `_client` set and `_connected` True, and the next
        `_ensure_connected` short-circuiting on a dead client. The objects
        being torn down come back as locals, so the teardown is unaffected
        by the early reset.

        `draining=True` additionally hands the client to `_draining_client`.
        The reader's ownership test is `client is self._client`, so clearing
        `_client` here would otherwise silently revoke the reader's right to
        act on the `session.closed` ack `close_session` is about to provoke,
        and the bounded join would burn its full timeout on every close. Two
        requirements collided — reset-before-await for cancellation safety,
        and reader ownership across the drain — so they use two handles.
        The caller must clear `_draining_client` when the drain window ends.
        """
        client = self._client
        reader = self._reader_task
        self._client = None
        # Spans are not touched here: each queued span belongs to a segment
        # that has not reached run_stt yet and is popped exactly once by it, so
        # a reconnect leaves nothing stale behind.
        if draining:
            # Only ever *set* here, never cleared: a non-draining detach
            # running while another path's drain window is open must not
            # revoke that drain's reader ownership and strand its join on
            # the full timeout.
            self._draining_client = client
        self._reader_task = None
        self._connected = False
        return client, reader

    @staticmethod
    async def _cancel_and_join_reader(reader: asyncio.Task | None) -> None:
        """Cancel the reader task and wait for it to finish unwinding.

        The second shared step of the teardown paths, after
        :meth:`_detach_client`. `_discard_stale` and `_cancel_and_close`
        each hand-rolled it with its own copy of the rationale below;
        `_graceful_close` deliberately does **not** use it — see the
        teardown-divergence note on :meth:`_graceful_close` for why.

        `asyncio.gather(..., return_exceptions=True)`, not a plain `await
        reader` under `except (CancelledError, Exception): pass`: the plain
        form cannot distinguish "the reader task I just cancelled finished
        as cancelled" (the expected, benign outcome of the `.cancel()`
        above) from "someone cancelled ME while I was awaiting it" — both
        surface identically as `CancelledError` from the `await`. `gather`
        absorbs the *awaited task's own* `CancelledError` into its result
        list without raising, while still letting a genuine external
        cancellation of the current coroutine propagate normally through
        the `await gather(...)` itself.

        The join is unconditional rather than guarded on `not reader.done()`:
        a reader that already finished by raising still has to be awaited for
        its exception to be retrieved, or asyncio logs "exception was never
        retrieved" when the task is collected. `.cancel()` on a finished task
        is a documented no-op.
        """
        if reader is None:
            return
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)

    async def _discard_stale(self) -> None:
        """Drop a dead client + reader without blocking on a broken socket.

        See :meth:`_detach_client` for why the state reset happens before
        the awaited teardown rather than after it.
        """
        client, reader = self._detach_client()
        await self._cancel_and_join_reader(reader)
        if client is not None:
            # Bounded: this runs on the reconnect path, i.e. precisely when
            # the peer has already proven unreachable — an unbounded close
            # would stall every subsequent reconnect attempt behind a dead
            # server's closing handshake.
            await _closing.close_quietly(client, closers=_closing.TRANSPORT_ONLY)

    def _maybe_confirm_kickstart_recovery(self) -> None:
        """First transcript.completed/transcript.failed event following a
        kickstart-triggered reconnect: reset the shared cooldown and clear
        the warning. Never fires on a bare successful connect — only here, on
        confirmed sustained health.

        Two independent gates, because they clear two different status
        branches: ``_preflight_confirm_pending`` clears the SHARED ``stt``
        branch a startup-preflight recovery wrote (every instance is armed
        for it, so whichever sees a transcript first clears it — a
        system-audio-only session must not leave it pinned), while
        ``_kickstart_awaiting_transcript`` clears this instance's own
        ``stt-mic``/``stt-system`` branch.

        The cooldown reset is attempted on EVERY confirmed transcript event,
        not only behind those gates: only the instance that actually won the
        kickstart arms them, so gating the reset on them left a sibling's
        unhealthy registration (and with it the shared stamp) held until the
        cooldown expired on its own. ``reset_cooldown`` is token-scoped and
        drops the stamp only once no instance sharing the label is still
        exhausted-and-unconfirmed, so this stays strictly stronger than the
        plan's "confirmed transcript, never a bare connect" rule."""
        if self._launchd_label is not None:
            # Token-scoped: the cooldown is process-wide but confirmation is
            # per-instance, so the stamp only drops once no sibling instance
            # sharing this label is still exhausted-and-unconfirmed.
            launchd.reset_cooldown(self._launchd_label, self._instance_token)
        if not (self._preflight_confirm_pending or self._kickstart_awaiting_transcript):
            return
        if self._preflight_confirm_pending:
            self._preflight_confirm_pending = False
            if self._on_preflight_confirmed is not None:
                try:
                    self._on_preflight_confirmed()
                except Exception as exc:
                    logger.warning(
                        f"{self.name}: on_preflight_confirmed callback failed: "
                        f"{safe_exc_text(exc)}"
                    )
        if self._kickstart_awaiting_transcript:
            self._kickstart_awaiting_transcript = False
            self._fire_recovery(None)

    async def _read_events(self, client: TranscriptionClient) -> None:
        saw_session_closed = False
        try:
            async for ev in client.events():
                etype = ev.get("type")
                # Ignore any event from a superseded client (e.g. a failed
                # handshake that's still draining while a retry is in
                # flight). `_draining_client` is this same client during a
                # `_graceful_close`, which clears `_client` before awaiting
                # the teardown — without the exemption the `session.closed`
                # that close is *waiting for* would be discarded here and
                # the join would always time out.
                #
                # The exemption is for that ONE event type and no other. A
                # blanket "draining clients are exempt" let a closing
                # session's late `transcript.completed` set a result on
                # `self._pending` (which by then belongs to the *next*
                # client's decode) and its `transcript.failed` reach
                # `_maybe_confirm_kickstart_recovery`, firing an
                # `on_recovery` and a `launchd.reset_cooldown()` off a
                # session already being torn down.
                if client is not self._client and not (
                    client is self._draining_client and etype == P.EVT_SESSION_CLOSED
                ):
                    continue
                if etype == P.EVT_TRANSCRIPT_COMPLETED:
                    self._maybe_confirm_kickstart_recovery()
                    if self._pending and not self._pending.done():
                        self._pending.set_result(ev.get("transcript", ""))
                elif etype == P.EVT_TRANSCRIPT_FAILED:
                    self._maybe_confirm_kickstart_recovery()
                    err = ev.get("error") or {}
                    msg = (
                        err.get("message")
                        or err.get("code")
                        or "stt_server transcription failed"
                    )
                    if self._pending and not self._pending.done():
                        self._pending.set_exception(RuntimeError(msg))
                    else:
                        logger.warning(
                            f"{self.name}: transcription failed with no pending decode: {ev}"
                        )
                elif etype == P.EVT_ERROR:
                    err = ev.get("error") or {}
                    msg = (
                        err.get("message")
                        or err.get("code")
                        or ev.get("message")
                        or ev.get("code")
                        or "stt_server error"
                    )
                    exc = RuntimeError(msg)
                    # Route the error to whichever future is still waiting;
                    # errors before session.updated fail the connect path.
                    if (
                        self._session_ready is not None
                        and not self._session_ready.done()
                    ):
                        self._session_ready.set_exception(exc)
                    if self._pending and not self._pending.done():
                        self._pending.set_exception(exc)
                    elif self._session_ready is None or self._session_ready.done():
                        logger.warning(f"{self.name}: server error: {ev}")
                elif etype == P.EVT_SESSION_UPDATED:
                    if (
                        self._session_ready is not None
                        and not self._session_ready.done()
                    ):
                        self._session_ready.set_result(None)
                elif etype == P.EVT_SESSION_CLOSED:
                    saw_session_closed = True
                    break
                # Other events (delta, committed, status) are ignored;
                # MLX V1 is commit-oriented.
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(f"{self.name}: reader crashed: {safe_exc_text(exc)}")
            if client is self._client and self._pending and not self._pending.done():
                self._pending.set_exception(exc)
        finally:
            # Teardown signals only apply when this reader still owns the
            # live client; superseded readers exit quietly.
            if client is self._client:
                was_connected = self._connected
                self._connected = False
                if saw_session_closed:
                    logger.info(f"{self.name}: session closed cleanly by server")
                elif was_connected:
                    # Socket dropped without a graceful session.closed — server
                    # crash, launchd restart, or network blip. Next run_stt
                    # will trigger _ensure_connected and log a reconnect.
                    logger.warning(
                        f"{self.name}: connection lost (no session.closed received)"
                    )
                if was_connected:
                    # Any remote ending revokes the live handshake, including
                    # session.closed. Local shutdown detaches ownership first,
                    # so its draining/closing reader never publishes recovery.
                    self._emit_connection_event(SttConnectionState.RECOVERING)
                # If the socket closed while a decode was in flight, fail
                # fast instead of letting run_stt hit its 90 s timeout.
                if (
                    not saw_session_closed
                    and self._pending is not None
                    and not self._pending.done()
                ):
                    self._pending.set_exception(
                        ConnectionError("stt_server connection lost mid-decode")
                    )
            elif client is self._draining_client and saw_session_closed:
                # A graceful close already reset the instance state, so
                # there is nothing to tear down here — but the ack it was
                # waiting for did arrive, and saying so is the whole point
                # of waiting for it.
                logger.info(f"{self.name}: session closed cleanly by server")

    async def _graceful_close(self) -> None:
        """Close the session cleanly, giving the reader a window to ack.

        **What still differs between the three teardown paths, and why** —
        the shared parts are :meth:`_detach_client` (the preamble),
        :meth:`_cancel_and_join_reader` (the reader join) and the final
        bounded `close_quietly(..., TRANSPORT_ONLY)`. Everything below is a
        real requirement of this call site, not leftover duplication, and
        should not be converged away:

        * **The reader is waited for, not cancelled.** `_discard_stale` and
          `_cancel_and_close` are tearing down a client that is dead or being
          abandoned, so they cancel the reader outright. This path has just
          asked the server to close the session and the reader is the only
          thing that can observe the `session.closed` ack — cancelling it
          first would throw away the very event this close exists to collect.
          It therefore *waits*, bounded by `_READER_JOIN_TIMEOUT_SEC`, and
          falls back to `reader.cancel()` only on timeout or on a genuine
          cancellation of this coroutine. That is why it cannot call
          :meth:`_cancel_and_join_reader`, which cancels first by definition.
        * **`draining=True`.** Only this path holds `_draining_client`, for
          the same reason: the reader's ownership test is
          `client is self._client`, and clearing `_client` in the preamble
          would silently revoke the reader's right to act on the ack it is
          waiting for. The other two have no ack to wait for and no drain
          window to keep open.
        * **The `_closing.CancellationLedger`.** Two closers run here with a
          reader join between them, so a cancellation arriving mid-sequence
          must not skip the transport close. The other two paths have a
          single closer in a `finally` and need no ledger.
        * **`_discard_stale` logs no elapsed time.** It runs once per
          reconnect attempt on the hot path; the other two run once per
          session teardown, where the timing is what pins the blame for
          Pipecat's opaque 20s `wait_for_cancel` warning.
        """
        if self._client is None:
            return
        client, reader = self._detach_client(draining=True)
        # Shutdown-phase timing: the Pipecat 20 s ``wait_for_cancel`` warning
        # is opaque by the time it fires — "STT close took Ns" from this
        # wrapper pins the blame here immediately instead.
        t0 = asyncio.get_running_loop().time()
        # This sequence cannot be one `close_quietly` call — the reader join
        # has to sit BETWEEN the two closers — but the "attempt every step,
        # remember a cancellation, re-raise it once" invariant is the same
        # one, so it is composed from `_closing.CancellationLedger` rather
        # than hand-rolled a second time next to `close_quietly`'s copy.
        ledger = _closing.CancellationLedger()
        try:
            await ledger.attempt(
                _closing.close_quietly(client, closers=("close_session",))
            )
            # Give the reader a bounded window to observe session.closed.
            if reader is not None:
                try:
                    # `gather(..., return_exceptions=True)`, matching
                    # `_cancel_and_join_reader`: a plain
                    # `wait_for(reader, ...)` surfaces the READER task's own
                    # cancellation and an external cancellation of
                    # `_graceful_close` itself as the same `CancelledError`,
                    # so a reader cancelled by anything else was recorded in
                    # the ledger as a shutdown of *this* coroutine and
                    # re-raised at the end — aborting the caller's close for
                    # a cancellation it never received. `gather` absorbs the
                    # awaited task's own cancellation into its result list;
                    # only a genuine cancellation of this coroutine still
                    # reaches the `except` below.
                    await asyncio.wait_for(
                        asyncio.gather(reader, return_exceptions=True),
                        timeout=_READER_JOIN_TIMEOUT_SEC,
                    )
                except TimeoutError:
                    # No join follows, unlike `_discard_stale` and
                    # `_cancel_and_close`, and the asymmetry is apparent
                    # rather than real: `asyncio.wait_for` cancels the
                    # awaitable it wraps and **awaits that cancellation to
                    # finish** before raising `TimeoutError`, and cancelling a
                    # `gather` cancels its children — so `reader` is already
                    # done and joined by the time this line runs, even when
                    # its own cancellation cleanup is slow. The siblings need
                    # an explicit join because their `.cancel()` is
                    # standalone; here it is a defensive no-op on an
                    # already-cancelled task. Pinned by
                    # `test_graceful_close_has_no_live_reader_at_the_transport_close`,
                    # which is what a refactor away from `wait_for` would trip.
                    reader.cancel()
                except asyncio.CancelledError as exc:
                    # `ledger.remember`, not `ledger.attempt`: this step
                    # needs a side effect (`reader.cancel()`) on the
                    # cancellation path that the ledger cannot run for it.
                    reader.cancel()
                    ledger.remember(exc)
        finally:
            # Ownership handed back before the transport close: the drain
            # window is over, and a stale `_draining_client` would let a
            # superseded reader act on a client this instance has finished
            # with. Cleared first so the `close_quietly` below — which
            # re-raises `CancelledError` — cannot skip it.
            #
            # `is client`, not unconditional: `_detach_client(draining=True)`
            # only ever *sets* this field, deliberately, so that a
            # non-draining detach cannot revoke an open drain window's reader
            # ownership. Clearing it unconditionally here is the mirror-image
            # of the same mistake — this close would revoke a drain window it
            # does not own. No live path interleaves two drains today; the
            # guard costs one comparison and keeps the asymmetry from
            # becoming a real bug the first time one does.
            if self._draining_client is client:
                self._draining_client = None
            await ledger.attempt(
                _closing.close_quietly(client, closers=_closing.TRANSPORT_ONLY)
            )
            elapsed = asyncio.get_running_loop().time() - t0
            logger.info(f"{self.name}: graceful close took {elapsed:.3f}s")
        ledger.raise_if_cancelled()

    async def _cancel_and_close(self) -> None:
        if self._client is None:
            return
        # Detached before the awaited teardown (see `_detach_client`) —
        # doubly load-bearing here, since this is the method that runs
        # *under* cancellation in the first place.
        client, reader = self._detach_client()
        t0 = asyncio.get_running_loop().time()
        try:
            try:
                await client.cancel()
            except Exception:
                pass
            if self._pending and not self._pending.done():
                self._pending.cancel()
            await self._cancel_and_join_reader(reader)
        finally:
            # Bounded, and swallowing: see the module's teardown invariants
            # in `onoats._closing`.
            await _closing.close_quietly(client, closers=_closing.TRANSPORT_ONLY)
            elapsed = asyncio.get_running_loop().time() - t0
            logger.info(f"{self.name}: hard cancel took {elapsed:.3f}s")
