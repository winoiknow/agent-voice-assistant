"""Connects this device with a setup code from the enCadence console (``voiceagent enroll``).

The console answers the code with this device's own key, the server's address and its models. They
go into the existing configuration; everything else in it stays as it is.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from voiceagent.config import RealtimeConfig, Settings

KEY_SETTING = "VOICEAGENT_REALTIME__API_KEY"
CERTIFICATE_NAME = "certificate.pem"
SERVICE = "voiceagent.service"
TIMEOUT_S = 30.0


class EnrollProblem(Exception):
    """For the person setting up the device to read."""


@dataclass(frozen=True)
class Setup:
    """What a setup code gave."""

    name: str
    ws_base_url: str
    models: tuple[str, ...]
    api_key: str = field(repr=False)

    @property
    def base_url(self) -> str:
        return "https://" + self.ws_base_url.removeprefix("wss://")


def server_address(text: str) -> str:
    """The console's address as typed, tidied. https only: the answer holds the device's key."""
    typed = text.strip().rstrip("/")
    address = urlsplit(typed if "://" in typed else f"https://{typed}")
    try:
        port = address.port
    except ValueError:
        port = -1
    extra = address.path or address.query or address.fragment or address.username or port == -1
    if address.scheme != "https" or not address.hostname or extra:
        raise EnrollProblem(
            f"{typed or 'Nothing'} isn't a console address. Example: console.example.com"
        )
    return f"https://{address.hostname}" + (f":{port}" if port else "")


def redeem(server: str, code: str) -> Setup:
    """Trade the setup code for this device's own key. A code works once."""
    import httpx

    try:
        # No redirects: the code goes only to the address that was entered.
        answer = httpx.post(
            f"{server}/api/setup",
            json={"code": code.strip(), "kind": "speaker"},
            headers={"X-Encadence": "console"},
            timeout=TIMEOUT_S,
            follow_redirects=False,
        )
    except httpx.HTTPError as exc:
        raise EnrollProblem(f"Can't reach {server} ({type(exc).__name__}).") from exc
    try:
        body: Any = answer.json()
        if answer.status_code != 201:
            raise EnrollProblem(str(body["error"]["message"]))
        realtime = body["realtime"]
        url, models = str(realtime["url"]), tuple(str(m) for m in realtime["models"])
        setup = Setup(
            str(body["name"]),
            url.rstrip("/").removesuffix("/realtime"),
            models,
            str(realtime["key"]),
        )
    except (ValueError, KeyError, TypeError):
        raise EnrollProblem(
            f"{server} doesn't answer like an enCadence console ({answer.status_code})."
        ) from None
    if (
        not setup.ws_base_url.startswith("wss://")
        or not setup.models
        or not setup.api_key.isprintable()
    ):
        raise EnrollProblem("The console sent an address or key that can't be used.")
    return setup


def realtime_settings(setup: Setup, config_dir: Path) -> dict[str, Any]:
    return {
        "ws_base_url": setup.ws_base_url,
        "base_url": setup.base_url,
        "model": setup.models[0],
        "certificate_file": str(config_dir / CERTIFICATE_NAME),
    }


def write_private(path: Path, text: str) -> None:
    """Replace a file at once, readable only by this user from the moment it exists."""
    new = path.with_name(path.name + ".new")
    new.unlink(missing_ok=True)
    with os.fdopen(
        os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8"
    ) as f:
        f.write(text)
    os.replace(new, path)


def read_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        raise EnrollProblem(f"There's no {config_path} yet. Run: voiceagent init")
    try:
        config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        Settings.model_validate(config)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise EnrollProblem(f"{config_path} has a problem, fix that first:\n{exc}") from exc
    if not os.access(config_path.parent, os.W_OK):
        raise EnrollProblem(f"{config_path.parent} can't be written to.")
    return dict(config)


def save(setup: Setup, config: dict[str, Any], config_path: Path, secrets_path: Path) -> None:
    """Change only the connection. The old files stay next to the new ones, named .before-enroll."""
    for path in (config_path, secrets_path):
        if path.exists():
            shutil.copy2(path, path.with_name(path.name + ".before-enroll"))
    config["realtime"] = {
        **(config.get("realtime") or {}),
        **realtime_settings(setup, config_path.parent),
    }
    config["realtime"].pop("api_key", None)
    lines = secrets_path.read_text(encoding="utf-8").splitlines() if secrets_path.exists() else []
    kept = [line for line in lines if line.partition("=")[0].strip() != KEY_SETTING]
    write_private(secrets_path, "\n".join([*kept, f"{KEY_SETTING}={setup.api_key}"]) + "\n")
    config_path.write_text(
        yaml.safe_dump(config, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    # One from an earlier setup belongs to another key.
    (config_path.parent / CERTIFICATE_NAME).unlink(missing_ok=True)


def first_certificate(setup: Setup, config_dir: Path) -> datetime:
    """Raises CertificateProblem if there's none. It's then tried again while the assistant runs."""
    from voiceagent.realtime.certificate import ClientCertificate

    settings = RealtimeConfig.model_validate(
        {**realtime_settings(setup, config_dir), "api_key": setup.api_key}
    )
    return ClientCertificate(settings).renew()


def restart_service() -> bool:
    """Restart the assistant if it's running as the installer set it up. False if it isn't."""
    command = ["systemctl", "--user"]
    try:
        if subprocess.run([*command, "is-active", "--quiet", SERVICE], check=False).returncode != 0:
            return False
        return subprocess.run([*command, "restart", SERVICE], check=False).returncode == 0
    except OSError:
        return False


__all__ = [
    "EnrollProblem",
    "Setup",
    "first_certificate",
    "redeem",
    "restart_service",
    "save",
    "server_address",
]
