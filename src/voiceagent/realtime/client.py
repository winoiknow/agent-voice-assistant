"""Opens a connection to the speech2speech server, with this device's certificate if it has one."""

from __future__ import annotations

import asyncio
from typing import Any

from voiceagent.config import RealtimeConfig
from voiceagent.realtime.certificate import ClientCertificate


async def open_connection(
    cfg: RealtimeConfig, certificate: ClientCertificate | None = None
) -> tuple[Any, Any]:
    """Returns the entered context manager, for closing later, and the live connection."""
    try:
        from openai import AsyncOpenAI
    except ImportError as exc:  # pragma: no cover - exercised only on-device
        raise RuntimeError(
            "the 'openai' package is required for the realtime client; install "
            "the 'realtime' extra (pip install '.[realtime]')"
        ) from exc

    options: Any = {}
    if certificate is not None:
        tls = await asyncio.to_thread(certificate.tls)
        if tls is not None:
            options["ssl"] = tls
    client = AsyncOpenAI(
        api_key=cfg.api_key.get_secret_value() if cfg.api_key else "none",
        base_url=cfg.http_url,
        websocket_base_url=cfg.ws_url,
    )
    cm = client.realtime.connect(model=cfg.model, websocket_connection_options=options)
    return cm, await cm.__aenter__()


def closed_because(conn: Any) -> tuple[int, str] | None:
    """The code and reason the connection was closed with, or None if it's open (or can't tell)."""
    ws = getattr(conn, "_connection", None)
    code = getattr(ws, "close_code", None)
    return None if code is None else (int(code), str(getattr(ws, "close_reason", None) or ""))


__all__ = ["closed_because", "open_connection"]
