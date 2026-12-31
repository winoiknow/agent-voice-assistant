from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
import structlog

from voiceagent.config import SendspinConfig
from voiceagent.media import SendspinDaemon, sendspin


def test_argv_mdns_mode_is_default() -> None:
    # positional name, -l level, no url (mDNS discovery), no port flag.
    d = SendspinDaemon(SendspinConfig(name="kitchen"), default_name="dev")
    argv = d.argv()
    assert argv[0] == "sendspin-cpp"
    assert argv[1] == "kitchen"  # positional friendly name
    assert argv[argv.index("-l") + 1] == "info"  # INFO -> cpp's lowercase 'info'
    assert "-p" not in argv
    assert "-u" not in argv  # mDNS discovery mode


def test_an_old_client_id_is_ignored() -> None:
    # sendspin-cpp has no -i any more and would refuse to start
    cfg = SendspinConfig(name="ha-panel-voice", client_id="ha-panel-voice")
    assert "-i" not in SendspinDaemon(cfg).argv()


def test_argv_cpp_with_url_port_and_extra() -> None:
    cfg = SendspinConfig(
        name="den", server_url="ws://1.2.3.4:8928", port=8930,
        log_level="WARNING", binary="/opt/sendspin/basic_client",
        extra_args=["--foo"],
    )
    argv = SendspinDaemon(cfg).argv()
    assert argv[0] == "/opt/sendspin/basic_client"  # explicit binary honored
    assert "-u" in argv and "ws://1.2.3.4:8928" in argv
    assert argv[argv.index("-p") + 1] == "8930"
    assert argv[argv.index("-l") + 1] == "warn"  # WARNING -> 'warn'
    assert "--foo" in argv


def test_name_defaults_to_device_name() -> None:
    d = SendspinDaemon(SendspinConfig(), default_name="ha-panel")
    assert d.name == "ha-panel"


class _FakeDaemon(SendspinDaemon):
    def argv(self) -> list[str]:
        # A harmless long-running process to exercise the lifecycle.
        return ["sleep", "30"]


async def test_start_stop_lifecycle() -> None:
    d = _FakeDaemon(SendspinConfig(), default_name="dev")
    assert not d.is_running()
    await d.start()
    assert d.is_running()
    await d.stop()
    assert not d.is_running()


async def test_start_is_idempotent() -> None:
    d = _FakeDaemon(SendspinConfig(), default_name="dev")
    await d.start()
    proc = d._proc
    await d.start()  # no second process
    assert d._proc is proc
    await d.stop()


async def test_logs_the_pairing_code_but_never_the_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "player.py"
    printed = (
        "I sendspin.record_store: Provisioned Sendspin Pairing PSK: SECRET1",
        "Pairing token: SECRET2",
        ">>> Pairing code: 123-456",
        ">>> Session: paired",
    )

    class Printing(SendspinDaemon):
        def argv(self) -> list[str]:
            return [sys.executable, str(script)]

    script.write_text("\n".join(f"print({line!r})" for line in printed))
    seen = structlog.testing.LogCapture()  # at every level, whatever is configured
    logger = structlog.wrap_logger(None, processors=[seen], wrapper_class=structlog.BoundLogger)
    monkeypatch.setattr(sendspin, "log", logger)
    d = Printing(SendspinConfig(), default_name="dev")
    await d.start()
    assert d._log_task is not None
    await asyncio.wait_for(d._log_task, 10)
    await d.stop()
    logs = seen.entries
    assert {"event": "music_player_pairing_code", "code": "123-456", "log_level": "info"} in logs
    assert ">>> Session: paired" in str(logs) and "SECRET" not in str(logs)


async def test_missing_binary_raises() -> None:
    d = SendspinDaemon(SendspinConfig(binary="/no/such/sendspin"), default_name="dev")
    try:
        await asyncio.wait_for(d.start(), timeout=2.0)
        raised = False
    except RuntimeError:
        raised = True
    assert raised
