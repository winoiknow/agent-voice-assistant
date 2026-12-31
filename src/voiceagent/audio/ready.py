"""Waits for the microphone when the board starts.

The assistant starts at boot, and the USB microphone can take longer than that to show up. Opening
the default device before then doesn't fail: the sound service hands out another input, and the
assistant would listen to that one.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path

from voiceagent.config import Settings
from voiceagent.logging_setup import get_logger

log = get_logger("audio.ready")

MICROPHONE = "XVF3800"
WAIT_S = 60.0
_CARDS = Path("/proc/asound/cards")


async def microphone_present() -> bool:
    """Whether the sound service has the microphone, or the kernel where there's no such service."""
    pactl = shutil.which("pactl")
    if pactl is None:
        try:
            return MICROPHONE in _CARDS.read_text()
        except OSError:
            return False
    proc = await asyncio.create_subprocess_exec(
        pactl, "list", "short", "sources",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 5.0)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return False
    return any(
        MICROPHONE in line and ".monitor" not in line
        for line in out.decode(errors="replace").splitlines()
    )


async def wait_for_microphone(
    settings: Settings,
    stop: asyncio.Event,
    *,
    present: Callable[[], Awaitable[bool]] = microphone_present,
    wait_s: float = WAIT_S,
    every_s: float = 1.0,
) -> None:
    """Returns once the microphone is there, ``stop`` is set, or the time is up.

    Without it the assistant starts anyway, because it also works with other microphones.
    """
    mic = settings.respeaker
    if settings.audio.backend == "mock" or mic.simulate or not mic.enabled:
        return
    loop = asyncio.get_running_loop()
    started = loop.time()
    waiting = False
    while not await present():
        waited = loop.time() - started
        if waited >= wait_s:
            log.warning("microphone_not_found", name=MICROPHONE, waited_s=round(waited))
            return
        if not waiting:
            waiting = True
            log.info("waiting_for_microphone", name=MICROPHONE)
        try:
            await asyncio.wait_for(stop.wait(), every_s)
        except TimeoutError:
            continue
        return
    if waiting:
        log.info("microphone_ready", waited_s=round(loop.time() - started, 1))
