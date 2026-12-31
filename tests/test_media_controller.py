from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Any

import pytest
import structlog

from voiceagent.audio.mock import MockAudioIO
from voiceagent.audio.types import AudioFormat
from voiceagent.config import Settings
from voiceagent.media import MediaController
from voiceagent.media import controller as controller_mod


class FakeHA:
    def __init__(self, playing: bool = True, volume: float | None = 0.8) -> None:
        self.playing = playing
        self.volume = volume
        self.calls: list[tuple[str, Any]] = []

    async def is_playing(self, entity: str) -> bool:
        return self.playing

    async def media_pause(self, entity: str) -> None:
        self.calls.append(("pause", entity))
        self.playing = False

    async def media_play(self, entity: str) -> None:
        self.calls.append(("play", entity))
        self.playing = True

    async def get_volume(self, entity: str) -> float | None:
        return self.volume

    async def set_volume(self, entity: str, level: float) -> None:
        self.calls.append(("volume", level))
        self.volume = level

    async def aclose(self) -> None:
        pass


def _settings(media_over: dict[str, Any] | None = None, **ha: Any) -> Settings:
    base = {
        "enabled": True,
        "base_url": "https://ha.local",
        "token": "tok",
        "media_player_entity": "media_player.ha_panel_voice",
    }
    base.update(ha)
    media: dict[str, Any] = {"sendspin": {"enabled": False}, "home_assistant": base}
    media.update(media_over or {})
    # Isolate the persisted last-volume file (derived from logging.file's dir) so
    # tests never touch the real ~/.local/state/voiceagent.
    log_file = str(Path(tempfile.mkdtemp()) / "voiceagent.log")
    return Settings(audio={"backend": "mock"}, media=media, logging={"file": log_file})


def _controller(settings: Settings, ha: FakeHA) -> MediaController:
    io = MockAudioIO(AudioFormat(16000), AudioFormat(16000))
    return MediaController(settings, io, ha_client_factory=lambda _cfg: ha)


async def test_duck_on_turn_start_restore_on_end() -> None:
    # default on_turn = duck
    ha = FakeHA(playing=True, volume=0.8)
    mc = _controller(_settings(media_over={"duck_level": 0.25}), ha)
    await mc.start()
    await mc.on_turn_start()
    assert ha.calls[-1] == ("volume", 0.25)  # ducked
    assert ha.volume == 0.25
    await mc.on_turn_end()
    assert ha.calls[-1] == ("volume", 0.8)  # restored to the saved level
    assert ha.volume == 0.8
    await mc.stop()


async def test_duck_preducks_when_idle_so_mid_turn_music_is_ducked() -> None:
    # Agent is a DJ: nothing playing at engage. Duck mode pre-ducks anyway, so when
    # the agent starts music mid-reply it comes in already ducked (not full blast,
    # which would drown out the user's next command).
    ha = FakeHA(playing=False, volume=0.9)
    mc = _controller(_settings(media_over={"duck_level": 0.25}), ha)
    await mc.start()
    await mc.on_turn_start()
    assert ha.calls[-1] == ("volume", 0.25)  # pre-ducked even though idle
    ha.playing = True  # the agent's play_media tool starts music -> at 0.25
    await mc.on_speaking()  # idempotent: already ducked this turn
    assert ha.calls.count(("volume", 0.25)) == 1
    await mc.on_turn_end()
    assert ha.calls[-1] == ("volume", 0.9)  # restored on close
    await mc.stop()


async def test_an_unknown_volume_is_left_alone() -> None:
    # e.g. the entity was renamed in Home Assistant, or the player is off
    ha = FakeHA(volume=None)
    mc = _controller(_settings(), ha)
    with structlog.testing.capture_logs() as logs:
        await mc.start()
        await mc.on_turn_start()
        await mc.on_turn_end()
        await mc.stop()
    assert ha.calls == []
    events = [entry["event"] for entry in logs]
    assert "music_duck_no_volume" in events and "music_duck_pause_failed" not in events


async def test_unduck_honors_agent_volume_change_mid_turn() -> None:
    # User asks the agent to change the volume during the turn. The agent sets it via
    # Music Assistant while we're ducked. On close we must NOT stomp it back to the
    # pre-turn level — we honor the user's requested volume.
    ha = FakeHA(playing=True, volume=0.8)
    mc = _controller(_settings(media_over={"duck_level": 0.25}), ha)
    await mc.start()
    await mc.on_turn_start()
    assert ha.volume == 0.25  # ducked, saved=0.8
    await ha.set_volume("e", 0.5)  # agent changes volume mid-turn
    await mc.on_turn_end()
    assert ha.volume == 0.5  # honored, not restored to 0.8
    await mc.stop()


async def test_unduck_restores_when_agent_left_volume_alone() -> None:
    ha = FakeHA(playing=True, volume=0.8)
    mc = _controller(_settings(media_over={"duck_level": 0.25}), ha)
    await mc.start()
    await mc.on_turn_start()
    assert ha.volume == 0.25
    await mc.on_turn_end()
    assert ha.volume == 0.8  # untouched by agent -> restore pre-turn level
    await mc.stop()


async def test_duck_skipped_when_already_at_or_below_duck_level() -> None:
    # Player already muted (0.0). Ducking would set 0.25 then "restore" to the
    # saved 0.0 on close, re-cementing the mute every turn. Guard: leave it alone.
    ha = FakeHA(playing=True, volume=0.0)
    mc = _controller(_settings(media_over={"duck_level": 0.25}), ha)
    await mc.start()
    await mc.on_turn_start()
    assert ha.calls == []  # never touched the volume
    assert ha.volume == 0.0
    await mc.on_turn_end()
    assert ha.calls == []  # nothing restored -> no mute trap
    assert ha.volume == 0.0
    await mc.stop()


def test_last_volume_roundtrip_and_validation() -> None:
    ha = FakeHA()
    mc = _controller(_settings(), ha)
    assert mc._load_last_volume() is None  # nothing persisted yet
    mc._save_last_volume(0.6)
    assert mc._load_last_volume() == 0.6
    mc._save_last_volume(0.0)  # mute is not a "listening level" -> not persisted
    assert mc._load_last_volume() == 0.6
    mc._save_last_volume(1.5)  # out of range -> ignored
    assert mc._load_last_volume() == 0.6


async def test_startup_restores_last_known_when_player_boots_muted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(controller_mod, "_STARTUP_POLL_INTERVAL_S", 0.01)
    ha = FakeHA(playing=False, volume=0.0)  # player came up silent
    mc = _controller(_settings(media_over={"startup_volume": 0.25}), ha)
    mc._save_last_volume(0.55)  # a level remembered from a previous run
    await mc.start()
    for _ in range(20):  # let the background restore task run
        await asyncio.sleep(0.01)
        if ha.volume != 0.0:
            break
    assert ha.volume == 0.55  # restored to last-known, not the default
    await mc.stop()


async def test_startup_uses_default_when_no_last_known(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(controller_mod, "_STARTUP_POLL_INTERVAL_S", 0.01)
    ha = FakeHA(playing=False, volume=0.0)
    mc = _controller(_settings(media_over={"startup_volume": 0.25}), ha)
    await mc.start()
    for _ in range(20):
        await asyncio.sleep(0.01)
        if ha.volume != 0.0:
            break
    assert ha.volume == 0.25  # no record -> configured default
    await mc.stop()


async def test_startup_leaves_player_with_real_volume_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(controller_mod, "_STARTUP_POLL_INTERVAL_S", 0.01)
    ha = FakeHA(playing=False, volume=0.7)  # already has a usable volume
    mc = _controller(_settings(media_over={"startup_volume": 0.25}), ha)
    await mc.start()
    await asyncio.sleep(0.1)  # give the task several poll cycles
    assert ha.volume == 0.7  # untouched
    assert ha.calls == []
    await mc.stop()


async def test_pause_mode_on_turn_start_resume_on_end() -> None:
    ha = FakeHA(playing=True)
    mc = _controller(_settings(media_over={"on_turn": "pause"}), ha)
    await mc.start()
    await mc.on_turn_start()
    assert ha.calls[-1] == ("pause", "media_player.ha_panel_voice")
    await mc.on_turn_end()
    assert ha.calls[-1] == ("play", "media_player.ha_panel_voice")
    await mc.stop()


async def test_pause_mode_no_action_when_not_playing() -> None:
    ha = FakeHA(playing=False)
    mc = _controller(_settings(media_over={"on_turn": "pause"}), ha)
    await mc.start()
    await mc.on_turn_start()
    assert ha.calls == []  # pause only acts on a stream that's actually playing
    await mc.on_turn_end()
    assert ha.calls == []
    await mc.stop()


async def test_ha_disabled_is_noop() -> None:
    ha = FakeHA(playing=True)
    mc = _controller(_settings(enabled=False), ha)
    await mc.start()
    await mc.on_turn_start()
    await mc.on_turn_end()
    assert ha.calls == []
    await mc.stop()


async def test_restore_failure_is_swallowed() -> None:
    class BrokenHA(FakeHA):
        async def set_volume(self, entity: str, level: float) -> None:
            if level != 0.25:  # fail only on the restore
                raise RuntimeError("ha down")
            await super().set_volume(entity, level)

    ha = BrokenHA(playing=True, volume=0.9)
    mc = _controller(_settings(media_over={"duck_level": 0.25}), ha)
    await mc.start()
    await mc.on_turn_start()
    await mc.on_turn_end()  # must not raise even if restore fails
    await mc.stop()
