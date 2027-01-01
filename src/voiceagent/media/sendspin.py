"""Supervise the sendspin-cpp ``basic_client`` player as a sidecar.

With no ``-u`` URL the client advertises via mDNS and Music Assistant auto-discovers
it (which then mirrors it into Home Assistant as a media_player entity). This class
just owns the subprocess lifecycle (start/stop, log forwarding); pause/resume and
ducking are handled via Home Assistant + local PipeWire.

Note: the client uses the Avahi compat layer for mDNS, so the host must run the
system ``avahi-daemon`` for discovery to work (build it with
``scripts/build-sendspin-cpp.sh``).

Music Assistant has to pair with the player once. It asks for a code, which the client prints when
the pairing starts. We log it as ``music_player_pairing_code``. The client also prints a permanent
pairing secret, which we never log.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import signal
import sys
from pathlib import Path

from voiceagent.config import SendspinConfig
from voiceagent.logging_setup import get_logger

log = get_logger("media.sendspin")


_DEFAULT_BINARY = "sendspin-cpp"

# sendspin-cpp's basic_client uses its own log-level vocabulary (-l).
_CPP_LOG_LEVEL = {
    "DEBUG": "debug",
    "INFO": "info",
    "WARNING": "warn",
    "ERROR": "error",
    "CRITICAL": "error",
}


_PAIRING_CODE = re.compile(r"Pairing code: ([0-9-]+)")
_PAIRING_SECRET = re.compile(r"Pairing (?:token|PSK)", re.IGNORECASE)


def _resolve_binary(binary: str) -> str:
    """Resolve a bare binary name to the venv's copy if it isn't on PATH."""
    if "/" in binary or shutil.which(binary):
        return binary
    candidate = Path(sys.executable).parent / binary
    return str(candidate) if candidate.exists() else binary


def has_connection(pid: int, proc: Path = Path("/proc")) -> bool:
    """Whether the process has an open TCP connection to another machine or program."""
    try:
        sockets = {os.readlink(fd) for fd in (proc / str(pid) / "fd").iterdir()}
    except OSError:
        return False
    for table in ("tcp", "tcp6"):
        try:
            lines = (proc / str(pid) / "net" / table).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            # Field 3 is the state (01: established), field 9 the socket's number.
            if len(fields) > 9 and fields[3] == "01" and f"socket:[{fields[9]}]" in sockets:
                return True
    return False


class SendspinDaemon:
    def __init__(self, cfg: SendspinConfig, *, default_name: str = "voice-assistant") -> None:
        self.cfg = cfg
        self.name = cfg.name or default_name
        self._proc: asyncio.subprocess.Process | None = None
        self._log_task: asyncio.Task[None] | None = None

    def argv(self) -> list[str]:
        # sendspin-cpp basic_client: positional name, -l level, -p port,
        # -u url. No audio-device/hardware-volume flags — it plays to the
        # PortAudio default sink with music-only software volume wired through
        # the protocol's volume role.
        binary = _resolve_binary(self.cfg.binary or _DEFAULT_BINARY)
        argv = [binary, self.name, "-l", _CPP_LOG_LEVEL[self.cfg.log_level]]
        if self.cfg.port is not None:
            argv += ["-p", str(self.cfg.port)]
        if self.cfg.server_url:
            argv += ["-u", self.cfg.server_url]
        argv += self.cfg.extra_args
        return argv

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def is_connected(self) -> bool:
        """Whether a server is connected to the player, or the player to a server."""
        return self._proc is not None and self.is_running() and has_connection(self._proc.pid)

    async def start(self) -> None:
        if self.is_running():
            return
        argv = self.argv()
        log.info("sendspin_starting", argv=argv)
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"sendspin-cpp binary not found: {argv[0]!r}. Build it with "
                f"scripts/build-sendspin-cpp.sh (and set media.sendspin.binary to "
                f"the basic_client path if it isn't on PATH), or disable it."
            ) from exc
        self._log_task = asyncio.create_task(self._forward_logs())

    async def _forward_logs(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        async for raw in self._proc.stdout:
            line = raw.decode(errors="replace").rstrip()
            if code := _PAIRING_CODE.search(line):
                log.info("music_player_pairing_code", code=code[1])
            elif line and not _PAIRING_SECRET.search(line):
                log.debug("sendspin", line=line)

    async def stop(self) -> None:
        proc = self._proc
        if proc is None:
            return
        if proc.returncode is None:
            proc.send_signal(signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        if self._log_task is not None:
            self._log_task.cancel()
        self._proc = None
        self._log_task = None
        log.info("sendspin_stopped")
