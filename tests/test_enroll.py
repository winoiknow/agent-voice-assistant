from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from voiceagent import cli, enroll
from voiceagent.enroll import EnrollProblem, Setup, redeem, server_address
from voiceagent.setup_wizard import run_wizard

KEY = "new-key-" + "k" * 32
ANSWER = {
    "name": "Kitchen",
    "tools": None,
    "realtime": {"url": "wss://voice.test/v1/realtime", "key": KEY, "models": ["home", "guests"]},
}
OLD_CONFIG = {
    "device": {"name": "kitchen"},
    "realtime": {
        "ws_base_url": "wss://old.test/v1",
        "model": "old",
        "instructions": "Be brief.",
        "warm_connection": True,
    },
    "media": {"on_turn": "duck"},
}

Console = Callable[..., list[dict[str, Any]]]


@pytest.fixture
def console(monkeypatch: pytest.MonkeyPatch) -> Console:
    """A stand-in console. Call it with what it should answer; it returns what it was asked."""

    def start(*answers: tuple[int, Any]) -> list[dict[str, Any]]:
        asked: list[dict[str, Any]] = []
        left = list(answers)

        def post(url: str, **request: Any) -> httpx.Response:
            asked.append({"url": url, **request})
            status, body = left.pop(0)
            return (
                httpx.Response(status, json=body)
                if body is not None
                else httpx.Response(status, text="<html>")
            )

        monkeypatch.setattr(httpx, "post", post)
        return asked

    return start


@pytest.mark.parametrize(
    "typed, address",
    [
        ("console.test", "https://console.test"),
        (" https://Console.test/ ", "https://console.test"),
        ("console.test:8443", "https://console.test:8443"),
    ],
)
def test_addresses_are_tidied(typed: str, address: str) -> None:
    assert server_address(typed) == address


@pytest.mark.parametrize(
    "typed", ["", "http://console.test", "console.test/x", "a@console.test", "c.test:port"]
)
def test_other_addresses_are_refused(typed: str) -> None:
    with pytest.raises(EnrollProblem):
        server_address(typed)


def test_a_code_gives_the_connection(console: Console) -> None:
    asked = console((201, ANSWER))
    setup = redeem("https://console.test", " ABCD-EFGH ")
    assert setup == Setup("Kitchen", "wss://voice.test/v1", ("home", "guests"), KEY)
    assert setup.base_url == "https://voice.test/v1" and KEY not in repr(setup)
    assert (
        asked[0]["url"] == "https://console.test/api/setup"
        and asked[0]["follow_redirects"] is False
    )
    assert asked[0]["json"] == {"code": "ABCD-EFGH", "kind": "speaker"}


@pytest.mark.parametrize(
    "status, body, message",
    [
        (403, {"error": {"message": "This code isn't valid."}}, "This code isn't valid."),
        (200, None, "doesn't answer like"),
        (302, None, "doesn't answer like"),
        (201, {"name": "x"}, "doesn't answer like"),
        (
            201,
            {**ANSWER, "realtime": {**ANSWER["realtime"], "url": "ws://voice.test/v1/realtime"}},
            "can't be used",
        ),
        (201, {**ANSWER, "realtime": {**ANSWER["realtime"], "key": "a\nB=c"}}, "can't be used"),
    ],
)
def test_answers_that_dont_help(console: Console, status: int, body: Any, message: str) -> None:
    console((status, body))
    with pytest.raises(EnrollProblem, match=message):
        redeem("https://console.test", "ABCD")


def _installed(folder: Path) -> tuple[Path, Path]:
    config, secrets = folder / "config.yaml", folder / "secrets.env"
    config.write_text(yaml.safe_dump(OLD_CONFIG))
    secrets.write_text(
        "VOICEAGENT_REALTIME__API_KEY=old-key\nVOICEAGENT_MEDIA__HOME_ASSISTANT__TOKEN=ha-token\n"
    )
    (folder / "certificate.pem").write_text("of the old key")
    return config, secrets


def test_enrolling_changes_only_the_connection(
    console: Console,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, secrets = _installed(tmp_path)
    before = config.read_text(), secrets.read_text()
    restarted: list[bool] = []
    monkeypatch.setattr(cli, "restart_service", lambda: restarted.append(True) or True)
    console((201, ANSWER), (404, {"detail": "This server doesn't hand out certificates."}))
    assert cli.main(["enroll", "console.test", "ABCD", "--config", str(config)]) == 0
    new = yaml.safe_load(config.read_text())
    assert new["realtime"] == {
        "ws_base_url": "wss://voice.test/v1",
        "base_url": "https://voice.test/v1",
        "model": "home",
        "instructions": "Be brief.",
        "warm_connection": True,
        "certificate_file": str(tmp_path / "certificate.pem"),
    }
    assert {k: new[k] for k in ("device", "media")} == {
        k: OLD_CONFIG[k] for k in ("device", "media")
    }
    assert secrets.read_text().splitlines() == [
        "VOICEAGENT_MEDIA__HOME_ASSISTANT__TOKEN=ha-token",
        f"VOICEAGENT_REALTIME__API_KEY={KEY}",
    ]
    kept = [tmp_path / f"{p.name}.before-enroll" for p in (config, secrets)]
    assert tuple(p.read_text() for p in kept) == before
    if os.name == "posix":
        assert secrets.stat().st_mode & 0o777 == 0o600
    assert not (tmp_path / "certificate.pem").exists() and restarted
    out = capsys.readouterr().out
    assert "Kitchen" in out and "guests" in out and "key alone is enough" in out and KEY not in out


def test_a_refused_code_changes_nothing(
    console: Console, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, secrets = _installed(tmp_path)
    before = {p.name: p.read_text() for p in tmp_path.iterdir()}
    console((403, {"error": {"message": "This code isn't valid."}}))
    assert cli.main(["enroll", "console.test", "ABCD", "--config", str(config)]) == 1
    assert {p.name: p.read_text() for p in tmp_path.iterdir()} == before
    assert "isn't valid" in capsys.readouterr().err


def test_a_broken_config_is_found_before_the_code_is_used(console: Console, tmp_path: Path) -> None:
    asked = console()
    config = tmp_path / "config.yaml"
    config.write_text("realtime: {nonsense: 1}")
    assert cli.main(["enroll", "console.test", "ABCD", "--config", str(config)]) == 1
    assert (
        cli.main(["enroll", "console.test", "ABCD", "--config", str(tmp_path / "none.yaml")]) == 2
    )
    assert not asked


def test_the_wizard_takes_a_code_too(console: Console, tmp_path: Path) -> None:
    asked = console((403, {"error": {"message": "This code isn't valid."}}), (201, ANSWER))
    replies = iter(
        [
            "kitchen",
            "",
            "WRONG",
            "http://console.test",
            "console.test",
            "alexa",
            "",
            "y",
            "n",
            "n",
            "RIGHT",
        ]
    )
    config, secrets = tmp_path / "new" / "config.yaml", tmp_path / "new" / "secrets.env"
    setup = run_wizard(
        config_path=config,
        secrets_path=secrets,
        xvf_host_path="x",
        input_fn=lambda _: next(replies),
    )
    assert setup is not None and [a["json"]["code"] for a in asked] == ["WRONG", "RIGHT"]
    realtime = yaml.safe_load(config.read_text())["realtime"]
    assert realtime["model"] == "home" and realtime["certificate_file"].endswith("certificate.pem")
    assert secrets.read_text() == f"VOICEAGENT_REALTIME__API_KEY={KEY}\n"


def test_without_systemd_nothing_is_restarted(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*_: Any, **__: Any) -> None:
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(enroll.subprocess, "run", missing)
    assert enroll.restart_service() is False
