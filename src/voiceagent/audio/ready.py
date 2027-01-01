"""Makes sure that the microphone is there and sends sound.

The assistant starts at boot, and the USB microphone can take longer than that to show up. Opening
the default device before then doesn't fail: the sound service hands out another input, and the
assistant would listen to that one.

The microphone can also be there and send nothing. We saw that on an Orange Pi Zero 2W: after some
starts, every USB transfer of sound failed until someone unplugged the reSpeaker. Opening it again
and resetting the USB device didn't help. Restarting its chip did, so that's what we do: once after
each boot, because the microphone keeps its power and its state when the board restarts, and when
no sound arrives. It can get stuck each time it's opened, so a check before that isn't enough.
"""

from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path

from voiceagent.audio.base import AudioIO
from voiceagent.config import Settings
from voiceagent.logging_setup import get_logger
from voiceagent.respeaker.base import XvfHost

log = get_logger("audio.ready")

MICROPHONE = "XVF3800"
WAIT_S = 30.0
RESTARTS = 3
# The chip needs a moment to leave the bus, before waiting for it makes sense.
RESTART_PAUSE_S = 4.0
SILENT_S = 5.0
_CARDS = Path("/proc/asound/cards")
# Half a second of 16-bit stereo at 16 kHz. A microphone that got stuck may still send a little.
_PROBE_BYTES = 32000
_PROBE_S = 5.0


async def _source() -> str | None:
    """The sound service's name for the microphone."""
    proc = await asyncio.create_subprocess_exec(
        "pactl", "list", "short", "sources",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 5.0)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return None
    for line in out.decode(errors="replace").splitlines():
        fields = line.split("\t")
        if len(fields) > 1 and MICROPHONE in fields[1] and not fields[1].endswith(".monitor"):
            return fields[1]
    return None


async def microphone_present() -> bool:
    """Whether the sound service has the microphone, or the kernel where there's no such service."""
    if shutil.which("pactl") is not None:
        return await _source() is not None
    try:
        return MICROPHONE in _CARDS.read_text()
    except OSError:
        return False


async def microphone_sends() -> bool | None:
    """Whether sound arrives from the microphone, however quiet. None if we can't tell."""
    if shutil.which("pactl") is None or shutil.which("parec") is None:
        return None
    source = await _source()
    if source is None:
        return None
    proc = await asyncio.create_subprocess_exec(
        "parec", f"--device={source}", "--format=s16le", "--rate=16000", "--channels=2",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    assert proc.stdout is not None
    try:
        await asyncio.wait_for(proc.stdout.readexactly(_PROBE_BYTES), _PROBE_S)
    except (TimeoutError, asyncio.IncompleteReadError):
        return False
    finally:
        if proc.returncode is None:
            proc.kill()
        # Not wait(): that never returns while sound we haven't read is left.
        await proc.communicate()
    return True


def _uses_respeaker(settings: Settings) -> bool:
    mic = settings.respeaker
    return settings.audio.backend != "mock" and mic.enabled and not mic.simulate


async def _pause(stop: asyncio.Event, seconds: float) -> bool:
    """Waits, and says whether we're being stopped."""
    try:
        await asyncio.wait_for(stop.wait(), seconds)
    except TimeoutError:
        return False
    return True


async def wait_for_microphone(
    settings: Settings,
    stop: asyncio.Event,
    *,
    present: Callable[[], Awaitable[bool]] = microphone_present,
    wait_s: float = WAIT_S,
    every_s: float = 1.0,
) -> bool:
    """Whether the microphone is there: at once, or when it shows up in time.

    Without it the assistant starts anyway, because it also works with other microphones.
    """
    if not _uses_respeaker(settings):
        return False
    loop = asyncio.get_running_loop()
    started = loop.time()
    waiting = False
    while not await present():
        waited = loop.time() - started
        if waited >= wait_s:
            log.warning("microphone_not_found", name=MICROPHONE, waited_s=round(waited))
            return False
        if not waiting:
            waiting = True
            log.info("waiting_for_microphone", name=MICROPHONE)
        if await _pause(stop, every_s):
            return False
    if waiting:
        log.info("microphone_ready", waited_s=round(loop.time() - started, 1))
    return True


def first_start_since_boot() -> bool:
    """Whether this is the first call since the board started. The runtime folder is empty then."""
    folder = os.environ.get("XDG_RUNTIME_DIR")
    if not folder:
        return False
    try:
        (Path(folder) / "voiceagent-microphone").touch(exist_ok=False)
    except OSError:
        return False
    return True


async def restart_chip(host: XvfHost) -> None:
    try:
        await asyncio.wait_for(host.reboot(), 5.0)
    except Exception as exc:
        log.warning("microphone_restart_failed", error=str(exc) or type(exc).__name__)


async def restart_after_boot(
    settings: Settings,
    stop: asyncio.Event,
    host: XvfHost,
    *,
    present: Callable[[], Awaitable[bool]] = microphone_present,
    first_start: Callable[[], bool] = first_start_since_boot,
    wait_s: float = WAIT_S,
    every_s: float = 1.0,
    pause_s: float = RESTART_PAUSE_S,
) -> None:
    """Restarts the microphone's chip once after each boot.

    Before the music player starts: the chip also carries the speaker.
    """
    if not await wait_for_microphone(
        settings, stop, present=present, wait_s=wait_s, every_s=every_s
    ) or not first_start():
        return
    log.info("microphone_restarting", reason="first start since boot")
    await restart_chip(host)
    await _pause(stop, pause_s)


async def ensure_microphone(
    settings: Settings,
    stop: asyncio.Event,
    host: XvfHost,
    *,
    present: Callable[[], Awaitable[bool]] = microphone_present,
    sends: Callable[[], Awaitable[bool | None]] = microphone_sends,
    wait_s: float = WAIT_S,
    every_s: float = 1.0,
    pause_s: float = RESTART_PAUSE_S,
) -> bool:
    """Waits for the microphone, and restarts its chip if it sends nothing.

    Returns whether sound certainly arrives.
    """
    for restarts in range(RESTARTS + 1):
        if not await wait_for_microphone(
            settings, stop, present=present, wait_s=wait_s, every_s=every_s
        ):
            return False
        heard = await sends()
        if heard is None or stop.is_set():
            return False
        if heard:
            if restarts:
                log.info("microphone_repaired", restarts=restarts)
            return True
        if restarts == RESTARTS:
            break
        log.warning("microphone_silent", action="restarting its chip")
        await restart_chip(host)
        if await _pause(stop, pause_s):
            return False
    log.error("microphone_stays_silent", hint="unplug the reSpeaker and plug it in again")
    return False


async def watch_microphone(
    audio: AudioIO,
    *,
    present: Callable[[], Awaitable[bool]] = microphone_present,
    silent_s: float = SILENT_S,
    every_s: float = 2.0,
) -> None:
    """Returns when a microphone that is there has sent nothing for a while.

    Not while it's unplugged: then a restart wouldn't help, and would stop the music.
    """
    while True:
        await asyncio.sleep(every_s)
        silent = audio.silent_for()
        if silent is not None and silent >= silent_s and await present():
            log.error("microphone_stopped_sending", silent_s=round(silent))
            return


__all__ = [
    "ensure_microphone",
    "restart_after_boot",
    "restart_chip",
    "wait_for_microphone",
    "watch_microphone",
]
