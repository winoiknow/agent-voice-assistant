from __future__ import annotations

import asyncio
from typing import Any

import pytest

from voiceagent.app import App
from voiceagent.audio import ready
from voiceagent.config import Settings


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


async def test_shutdown_while_waiting_builds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    app = App(_settings())

    async def wait(settings: Settings, stop: asyncio.Event) -> None:
        await stop.wait()

    monkeypatch.setattr("voiceagent.app.wait_for_microphone", wait)
    monkeypatch.setattr(app, "_build_orchestrator", lambda: pytest.fail("built"))
    run = asyncio.create_task(app.run())
    await asyncio.sleep(0.05)
    app.request_shutdown(reason="test")
    await asyncio.wait_for(run, 1)
