from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

from voiceagent.app import App
from voiceagent.audio import AudioFormat, ready
from voiceagent.audio.mock import MockAudioIO
from voiceagent.config import Settings
from voiceagent.respeaker.mock import MockXvfHost


def _settings(**respeaker: Any) -> Settings:
    return Settings(audio={"backend": "pipewire"}, respeaker=respeaker)


class Mic:
    def __init__(self, *answers: bool) -> None:
        self.answers = list(answers)
        self.asked = 0

    async def __call__(self) -> bool:
        self.asked += 1
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


async def test_waits_until_the_microphone_shows_up() -> None:
    mic = Mic(False, False, True)
    await ready.wait_for_microphone(_settings(), asyncio.Event(), present=mic, every_s=0.01)
    assert mic.asked == 3


async def test_starts_without_it_after_a_while() -> None:
    mic = Mic(False)
    await asyncio.wait_for(ready.wait_for_microphone(
        _settings(), asyncio.Event(), present=mic, wait_s=0.05, every_s=0.01), 2)
    assert mic.asked > 1


async def test_stopping_doesnt_wait() -> None:
    stop = asyncio.Event()
    stop.set()
    await asyncio.wait_for(ready.wait_for_microphone(
        _settings(), stop, present=Mic(False), every_s=30), 1)


@pytest.mark.parametrize("respeaker", [{"enabled": False}, {"simulate": True}])
async def test_other_microphones_arent_waited_for(respeaker: dict[str, bool]) -> None:
    mic = Mic(False)
    await ready.wait_for_microphone(_settings(**respeaker), asyncio.Event(), present=mic)
    assert mic.asked == 0


class Host(MockXvfHost):
    def __init__(self, fail: bool = False) -> None:
        super().__init__()
        self.reboots = 0
        self.fail = fail

    async def reboot(self) -> None:
        self.reboots += 1
        if self.fail:
            raise RuntimeError("no device")


async def _ensure(host: Host, sends: Any, **more: Any) -> bool:
    return await asyncio.wait_for(ready.ensure_microphone(
        _settings(), asyncio.Event(), host, present=more.pop("present", Mic(True)), sends=sends,
        every_s=0.01, pause_s=0.01, **more), 2)


async def test_a_working_microphone_is_left_alone() -> None:
    host = Host()
    assert await _ensure(host, Mic(True)) is True
    assert host.reboots == 0


async def test_a_silent_microphone_is_restarted() -> None:
    host = Host()
    assert await _ensure(host, Mic(False, False, True), present=Mic(True, False, True)) is True
    assert host.reboots == 2


@pytest.mark.parametrize("fail", [False, True])
async def test_gives_up_on_a_microphone_that_stays_silent(fail: bool) -> None:
    host = Host(fail)
    assert await _ensure(host, Mic(False)) is False
    assert host.reboots == ready.RESTARTS


async def test_restarts_nothing_when_it_cant_tell() -> None:
    host = Host()

    async def unknown() -> None:
        return None

    assert await _ensure(host, unknown) is False
    assert host.reboots == 0


async def test_restarts_the_microphone_once_after_each_boot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    host = Host()
    for _ in range(2):
        await ready.restart_after_boot(
            _settings(), asyncio.Event(), host, present=Mic(True), every_s=0.01, pause_s=0.01)
    assert host.reboots == 1


class Quiet(MockAudioIO):
    def __init__(self, silent: float | None) -> None:
        super().__init__(AudioFormat(16000, 1), AudioFormat(24000, 1))
        self.silent = silent

    def silent_for(self) -> float | None:
        return self.silent


async def test_notices_when_the_sound_stops() -> None:
    await asyncio.wait_for(
        ready.watch_microphone(Quiet(11), present=Mic(True), every_s=0.01), 1)


@pytest.mark.parametrize(("silent", "there"), [(1.0, True), (None, True), (99.0, False)])
async def test_doesnt_give_up_on_sound_that_comes_or_an_unplugged_one(
    silent: float | None, there: bool
) -> None:
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(
            ready.watch_microphone(Quiet(silent), present=Mic(there), every_s=0.01), 0.1)


async def test_ends_with_an_error_so_that_systemd_starts_it_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def works(*_args: Any) -> bool:
        return True

    async def stops(_audio: Any) -> None:
        await asyncio.sleep(0.05)

    monkeypatch.setattr("voiceagent.app.ensure_microphone", works)
    monkeypatch.setattr("voiceagent.media.controller.MediaController.wait_for_player", works)
    monkeypatch.setattr("voiceagent.app.watch_microphone", stops)
    restarted: list[Any] = []

    async def restart(host: Any) -> None:
        restarted.append(host)

    monkeypatch.setattr("voiceagent.app.restart_chip", restart)
    timers: list[Any] = []

    class Timer:
        daemon = False

        def __init__(self, *args: Any) -> None:
            timers.append(args)

        def start(self) -> None:
            pass

    monkeypatch.setattr("voiceagent.app.threading.Timer", Timer)
    app = App(Settings(audio={"backend": "mock"}, wakeword={"engine": "mock"},
                       respeaker={"simulate": True}))
    with pytest.raises(SystemExit) as end:
        # Not wait_for(): on Python 3.11 that runs it in a task, and SystemExit then ends the loop.
        async with asyncio.timeout(3):
            await app.run()
    assert end.value.code == 1
    assert len(restarted) == 1 and len(timers) == 1


@pytest.mark.parametrize("step", ["restart_after_boot", "ensure_microphone"])
async def test_stops_while_waiting_for_the_microphone(
    monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    async def wait(_settings: Settings, stop: asyncio.Event, _host: Any) -> bool:
        await stop.wait()
        return False

    async def nothing(*_args: Any) -> None:
        return None

    monkeypatch.setattr("voiceagent.app.restart_after_boot", nothing)
    monkeypatch.setattr(f"voiceagent.app.{step}", wait)
    monkeypatch.setattr(MockAudioIO, "start", lambda _self: pytest.fail("opened"))
    app = App(Settings(audio={"backend": "mock"}, wakeword={"engine": "mock"},
                       respeaker={"simulate": True}))
    run = asyncio.create_task(app.run())
    await asyncio.sleep(0.05)
    app.request_shutdown(reason="test")
    await asyncio.wait_for(run, 1)


@pytest.mark.parametrize(("script", "expected"), [
    # Sound keeps coming faster than we read it, also while we stop the recording.
    ("import sys\nwhile True: sys.stdout.buffer.write(bytes(1 << 20))", True),
    ("import time\ntime.sleep(60)", False),
    ("", False),
])
async def test_the_check_ends_whatever_the_recorder_does(
    monkeypatch: pytest.MonkeyPatch, script: str, expected: bool
) -> None:
    start = asyncio.create_subprocess_exec

    async def record(*_args: str, **pipes: Any) -> Any:
        return await start(sys.executable, "-c", script, **pipes)

    async def source() -> str:
        return "XVF3800"

    monkeypatch.setattr(ready.shutil, "which", lambda name: name)
    monkeypatch.setattr(ready, "_source", source)
    monkeypatch.setattr(ready, "_PROBE_S", 2.0)
    monkeypatch.setattr(ready.asyncio, "create_subprocess_exec", record)
    assert await asyncio.wait_for(ready.microphone_sends(), 8) is expected
