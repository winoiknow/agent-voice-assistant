"""Tests for the steps of a start: music player, microphone, jingle and lights."""

from __future__ import annotations

import asyncio
import wave
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from voiceagent.app import App
from voiceagent.audio import AudioFormat
from voiceagent.audio.mock import MockAudioIO
from voiceagent.config import Settings
from voiceagent.media.controller import MediaController
from voiceagent.media.sendspin import has_connection
from voiceagent.orchestrator import core
from voiceagent.orchestrator.core import Orchestrator
from voiceagent.respeaker.base import LedEffect
from voiceagent.respeaker.led import LedController
from voiceagent.respeaker.mock import MockXvfHost
from voiceagent.wakeword.mock import MockWakeDetector


class Room(MockAudioIO):
    """A microphone that delivers the same frame again and again."""

    def __init__(self, frame: bytes, happened: list[str]) -> None:
        super().__init__(AudioFormat(16000, 1), AudioFormat(24000, 1))
        self.frame = frame
        self.happened = happened

    async def start(self) -> None:
        self.happened.append("microphone opened")

    async def capture_stream(self) -> AsyncIterator[bytes]:
        while True:
            await asyncio.sleep(0.001)
            yield self.frame

    async def play_wav(self, path: str | Path) -> None:
        self.happened.append(Path(path).name)


class Media:
    def __init__(self, happened: list[str]) -> None:
        self.happened = happened

    async def start(self) -> None:
        self.happened.append("player started")

    async def stop(self) -> None:
        pass


async def _start(
    monkeypatch: pytest.MonkeyPatch, frame: bytes, **feedback: Any
) -> tuple[list[str], MockXvfHost]:
    monkeypatch.setattr(core, "READY_S", 0.01)
    monkeypatch.setattr(core, "SOUND_WAIT_S", 0.2)
    happened: list[str] = []
    settings = Settings(feedback=feedback)
    host = MockXvfHost()

    async def checks() -> None:
        happened.append("checks")

    wake = MockWakeDetector(trigger_rms=30000, rate=16000, preroll_bytes=0, cooldown_samples=0)
    orchestrator = Orchestrator(
        settings, Room(frame, happened), wake, LedController(host, settings.feedback.led),
        media=Media(happened), before_listening=checks)
    run = asyncio.create_task(orchestrator.run())
    await asyncio.sleep(0.5)
    orchestrator.request_shutdown()
    await asyncio.wait_for(run, 1)
    return happened, host


async def test_announces_itself_after_everything_works(monkeypatch: pytest.MonkeyPatch) -> None:
    happened, host = await _start(monkeypatch, b"\x10\x00" * 1280)
    assert happened == ["player started", "checks", "microphone opened", "ready.wav"]
    effects = [args[0] for command, args in host.commands if command == "led_effect"]
    assert effects == [LedEffect.RAINBOW, LedEffect.OFF]


async def test_says_nothing_when_no_sound_arrives(monkeypatch: pytest.MonkeyPatch) -> None:
    happened, host = await _start(monkeypatch, bytes(2560))
    assert "ready.wav" not in happened
    assert ("led_effect", (LedEffect.RAINBOW,)) not in host.commands


async def test_the_jingle_can_be_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    happened, host = await _start(monkeypatch, b"\x10\x00" * 1280, ready_sound=None)
    assert "ready.wav" not in happened
    assert ("led_effect", (LedEffect.RAINBOW,)) in host.commands


def test_the_jingle_is_there_and_short() -> None:
    sound = Settings().feedback.ready_sound
    assert sound is not None
    with wave.open(sound) as jingle:
        assert jingle.getsampwidth() == 2
        assert jingle.getnframes() / jingle.getframerate() < 3


class Player:
    def __init__(self, *connected: bool, running: bool = True) -> None:
        self.connected = list(connected)
        self.running = running

    def is_running(self) -> bool:
        return self.running

    def is_connected(self) -> bool:
        return self.connected.pop(0) if len(self.connected) > 1 else self.connected[0]


@pytest.mark.parametrize(("player", "expected"), [
    (Player(True), True),
    (Player(False, False, True), True),
    (Player(False), False),
    (Player(False, running=False), False),
])
async def test_waits_for_the_music_player(player: Player, expected: bool) -> None:
    media = MediaController(Settings(), MockAudioIO(AudioFormat(16000, 1), AudioFormat(24000, 1)))
    media._daemon = player  # type: ignore[assignment]
    found = await asyncio.wait_for(
        media.wait_for_player(asyncio.Event(), wait_s=0.1, every_s=0.01), 1)
    assert found is expected


@pytest.mark.parametrize(("state", "inode", "expected"), [
    ("01", "777", True),  # established, ours
    ("0A", "777", False),  # only listening
    ("01", "778", False),  # another program's
])
def test_finds_the_players_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, inode: str, expected: bool
) -> None:
    (tmp_path / "42" / "fd").mkdir(parents=True)
    (tmp_path / "42" / "fd" / "5").touch()
    (tmp_path / "42" / "net").mkdir()
    monkeypatch.setattr("os.readlink", lambda _path: "socket:[777]")
    row = f"0: 0100007F:22E0 0200007F:EBD0 {state} 0:0 00:0 0 1000 0 {inode} 1"
    (tmp_path / "42" / "net" / "tcp").write_text(f"header\n{row}\n")
    assert has_connection(42, tmp_path) is expected
    assert has_connection(43, tmp_path) is False


class PickyHost(MockXvfHost):
    async def set_param(self, name: str, values: Any) -> None:
        if name == "WRONG_NAME":
            raise RuntimeError("Command WRONG_NAME does not exist.")
        await super().set_param(name, values)


async def _tuned(monkeypatch: pytest.MonkeyPatch, **respeaker: Any) -> PickyHost:
    host = PickyHost()
    opened: list[list[Any]] = []

    async def works(*_args: Any) -> bool:
        return True

    async def start(_self: MockAudioIO) -> None:
        opened.append([command for command in host.commands if command[0] == "set"])

    monkeypatch.setattr("voiceagent.app.ensure_microphone", works)
    monkeypatch.setattr("voiceagent.app.create_xvf_host", lambda _cfg: host)
    monkeypatch.setattr(MockAudioIO, "start", start)
    app = App(Settings(audio={"backend": "mock"}, wakeword={"engine": "mock"},
                       media={"sendspin": {"enabled": False}},
                       respeaker={"simulate": True, **respeaker}))
    run = asyncio.create_task(app.run())
    await asyncio.sleep(0.05)
    app.request_shutdown(reason="test")
    await asyncio.wait_for(run, 2)
    assert len(opened) == 1
    assert opened[0] == [command for command in host.commands if command[0] == "set"]
    return host


async def test_applies_the_microphone_settings_before_listening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tuning = {"AUDIO_MGR_MIC_GAIN": [80], "WRONG_NAME": [1], "PP_AGCMAXGAIN": [32]}
    host = await _tuned(monkeypatch, tuning=tuning, save_to_flash=True)
    assert host.params == {"AUDIO_MGR_MIC_GAIN": [80], "PP_AGCMAXGAIN": [32]}
    assert host.saved == 0


async def test_changes_no_microphone_settings_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    assert (await _tuned(monkeypatch)).params == {}


async def test_changes_no_microphone_settings_when_turned_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = await _tuned(monkeypatch, enabled=False, tuning={"AUDIO_MGR_MIC_GAIN": [80]})
    assert host.params == {}
