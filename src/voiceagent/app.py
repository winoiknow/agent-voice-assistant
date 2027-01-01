"""Application entrypoint: build the subsystems and run the orchestrator.

Owns the async lifecycle (graceful shutdown on SIGINT/SIGTERM) and wires the
configured backends — audio, wake detector, reSpeaker LED — into the orchestrator
state machine. Backends are mock or real per config, so `voiceagent run` works on
a laptop (mock) and on the SBC (hardware) unchanged.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import threading
from functools import partial

from voiceagent.audio import create_audio_io
from voiceagent.audio.base import AudioIO
from voiceagent.audio.ready import (
    ensure_microphone,
    restart_after_boot,
    restart_chip,
    watch_microphone,
)
from voiceagent.config import Settings
from voiceagent.logging_setup import get_logger
from voiceagent.media import MediaController
from voiceagent.orchestrator import Orchestrator
from voiceagent.realtime.certificate import ClientCertificate
from voiceagent.realtime.connection import WarmConnectionManager
from voiceagent.respeaker import LedController, create_xvf_host
from voiceagent.wakeword import create_wake_detector

log = get_logger("app")


# How long stopping may take after the microphone failed.
STOP_S = 15.0


class App:
    """Owns the runtime lifecycle of the voice assistant."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._orchestrator: Orchestrator | None = None
        self._certificate = ClientCertificate.from_config(settings.realtime)
        self._conn_manager: WarmConnectionManager | None = None
        self._stop = asyncio.Event()
        self._audio: AudioIO | None = None
        self._media: MediaController | None = None
        self._watcher: asyncio.Task[None] | None = None
        self._microphone_failed = False

    def request_shutdown(self, *, reason: str = "signal") -> None:
        log.info("shutdown_requested", reason=reason)
        self._stop.set()
        if self._orchestrator is not None:
            self._orchestrator.request_shutdown()

    def _build_orchestrator(self) -> Orchestrator:
        audio = self._audio = create_audio_io(self.settings.audio)
        wake = create_wake_detector(self.settings.wakeword, self.settings.audio.capture_rate)
        led = LedController(create_xvf_host(self.settings.respeaker), self.settings.feedback.led)
        media = self._media = MediaController(self.settings, audio)
        if self.settings.realtime.warm_connection:
            self._conn_manager = WarmConnectionManager(
                self.settings.realtime, certificate=self._certificate)
            log.info("warm_connection_enabled")
        arbitrator = None
        if self.settings.arbitration.enabled:
            from voiceagent.arbitration import UdpBroadcastTransport, WakeArbitrator

            arb = self.settings.arbitration
            transport = UdpBroadcastTransport(arb.port, arb.broadcast_address)
            arbitrator = WakeArbitrator(arb, transport, device_id=self.settings.device.name)
            log.info("arbitration_enabled", community=arb.community)
        return Orchestrator(self.settings, audio, wake, led, media=media,
                            conn_manager=self._conn_manager,
                            certificate=self._certificate, arbitrator=arbitrator,
                            before_listening=self._before_listening)

    async def run(self) -> None:
        """Build subsystems and run the orchestrator until shutdown."""
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            # Signal handlers are unavailable on some platforms / non-main threads.
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, partial(self.request_shutdown, reason=sig.name))

        log.info(
            "starting",
            device=self.settings.device.name,
            wire_format=("16k-native" if self.settings.realtime.native_16k else "24k-openai"),
        )
        # First, because this already opens every sound device for a moment.
        self._orchestrator = self._build_orchestrator()
        await restart_after_boot(
            self.settings, self._stop, create_xvf_host(self.settings.respeaker))
        if self._stop.is_set():
            log.info("stopped")
            return
        keeper = None
        if self._certificate is not None:
            keeper = asyncio.create_task(self._certificate.keep(
                self._conn_manager.recycle if self._conn_manager is not None else None))
        try:
            await self._orchestrator.run()
        finally:
            if self._watcher is not None:
                self._watcher.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._watcher
            if keeper is not None:
                keeper.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await keeper
        log.info("stopped")
        if self._microphone_failed:
            # systemd starts us again, and we open the microphone anew.
            raise SystemExit(1)

    async def _before_listening(self) -> None:
        """Music player first, then the microphone. The orchestrator then opens it."""
        assert self._media is not None
        await self._media.wait_for_player(self._stop)
        sends = await ensure_microphone(
            self.settings, self._stop, create_xvf_host(self.settings.respeaker))
        if not self._stop.is_set():
            await self._apply_tuning()
        if sends:
            # Only when it works now: otherwise we would restart over and over.
            self._watcher = asyncio.create_task(self._watch())

    async def _apply_tuning(self) -> None:
        """Set the configured microphone parameters, which the chip forgets when it restarts.

        We never save them in the microphone here: that isn't needed, and has broken some.
        """
        cfg = self.settings.respeaker
        if not cfg.enabled or not cfg.tuning:
            return
        host = create_xvf_host(cfg)
        applied = []
        for name, values in cfg.tuning.items():
            try:
                await asyncio.wait_for(host.set_param(name, values), 5.0)
            except Exception as exc:
                # A wrong name or value shouldn't keep the speaker from working.
                log.warning("microphone_setting_failed", name=name,
                            error=str(exc) or type(exc).__name__)
            else:
                applied.append(name)
        if applied:
            log.info("microphone_settings_applied", names=applied)

    async def _watch(self) -> None:
        assert self._audio is not None
        await watch_microphone(self._audio)
        self._microphone_failed = True
        # Closing a microphone that is stuck can block forever, and the event loop with it.
        deadline = threading.Timer(STOP_S, os._exit, (1,))
        deadline.daemon = True
        deadline.start()
        # Before we close it: once the chip is gone, closing works.
        await restart_chip(create_xvf_host(self.settings.respeaker))
        self.request_shutdown(reason="microphone")


async def run_app(settings: Settings) -> None:
    await App(settings).run()
