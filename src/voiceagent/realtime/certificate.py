"""This device's certificate (mTLS): gets it from the speech2speech server, presents it, renews it.

With a certificate the server's key alone is no longer enough, so a copied key is useless elsewhere.
The private key is made here and never leaves the device. It's kept with the certificate in one
file, so that the two are always replaced together.

The server decides whether certificates are used at all. If not, the key alone is enough.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import ssl
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from voiceagent.config import RealtimeConfig
from voiceagent.logging_setup import get_logger

log = get_logger("realtime.certificate")

RENEW_BEFORE = timedelta(days=30)
# Never present one that is about to run out: the server's proxy refuses it, whatever else is right.
MARGIN = timedelta(minutes=5)
CHECK_EVERY_S = 86400.0
TRY_AGAIN_S = 3600.0  # the server gives a device only a few certificates per hour
TIMEOUT_S = 60.0


class CertificateProblem(Exception):
    """No new certificate this time. The text is for the log and whoever sets up the device."""


class NotOffered(CertificateProblem):
    """The server doesn't hand out certificates, or this device's model doesn't use them."""


class ClientCertificate:
    def __init__(self, cfg: RealtimeConfig) -> None:
        if cfg.certificate_file is None:
            raise ValueError("realtime.certificate_file isn't set")
        self.path = Path(cfg.certificate_file).expanduser()
        self._url = f"{cfg.http_url}/certificate"
        self._key = cfg.api_key.get_secret_value() if cfg.api_key else ""
        self._not_accepted = False  # the server refused the one we have
        self._tried_at = float("-inf")
        self._now = asyncio.Event()

    @classmethod
    def from_config(cls, cfg: RealtimeConfig) -> ClientCertificate | None:
        return (
            cls(cfg)
            if cfg.certificate_file is not None and cfg.ws_url.startswith("wss://")
            else None
        )

    # ── presenting it ────────────────────────────────────────────

    def expires(self) -> datetime | None:
        """When the current certificate runs out. None if there is none that can be used."""
        from cryptography import x509

        try:
            leaf = x509.load_pem_x509_certificates(self.path.read_bytes())[0]
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            log.warning("certificate_unreadable", path=str(self.path), error=str(exc))
            return None
        return leaf.not_valid_after_utc

    def tls(self) -> ssl.SSLContext | None:
        """For connecting with the certificate, or None if there is none to present. Reads files."""
        expires = self.expires()
        if expires is None or expires - MARGIN <= datetime.now(UTC):
            return None
        return self._context(self.path)

    @staticmethod
    def _context(path: Path) -> ssl.SSLContext | None:
        context = ssl.create_default_context()
        try:
            context.load_cert_chain(path)
        except (OSError, ssl.SSLError) as exc:
            log.warning("certificate_unusable", path=str(path), error=str(exc))
            return None
        return context

    # ── getting one ──────────────────────────────────────────────

    def due(self) -> bool:
        expires = self.expires()
        return self._not_accepted or expires is None or expires - RENEW_BEFORE <= datetime.now(UTC)

    def renew(self) -> datetime:
        """Get the first certificate or the next one; returns when it runs out. Blocking.

        The one in use stays until the server has accepted the new one.
        """
        from cryptography import x509
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.hashes import SHA256
        from cryptography.hazmat.primitives.serialization import (
            Encoding,
            NoEncryption,
            PrivateFormat,
        )

        self._tried_at = time.monotonic()
        key = ec.generate_private_key(ec.SECP256R1())
        request = x509.CertificateSigningRequestBuilder().subject_name(x509.Name([]))
        csr = request.sign(key, SHA256()).public_bytes(Encoding.PEM).decode()
        # One the server refused is left out. It then counts as a first request, which an admin has
        # to allow by resetting the certificate.
        chain = self._ask(csr, None if self._not_accepted else self.tls())
        try:
            certificates = x509.load_pem_x509_certificates(chain.encode())
        except ValueError:
            raise CertificateProblem("the server's certificate can't be read") from None
        if certificates[0].public_key() != key.public_key():
            raise CertificateProblem("the server's certificate isn't for this device's key")

        private = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        new = self.path.with_name(self.path.name + ".new")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            new.unlink(missing_ok=True)
            # Readable only by this user from the moment it exists.
            with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
                f.write(private + chain.encode())
                f.flush()
                os.fsync(f.fileno())
            self._check(new)
            os.replace(new, self.path)
        except OSError as exc:
            raise CertificateProblem(f"it can't be saved: {exc}") from exc
        finally:
            with contextlib.suppress(OSError):
                new.unlink(missing_ok=True)
        self._not_accepted = False
        return certificates[0].not_valid_after_utc

    def _post(self, csr: str, tls: ssl.SSLContext | None) -> Any:
        import httpx

        try:
            return httpx.post(
                self._url,
                json={"csr": csr},
                headers={"Authorization": f"Bearer {self._key}"},
                verify=tls or ssl.create_default_context(),
                timeout=TIMEOUT_S,
            )
        except httpx.HTTPError as exc:
            raise CertificateProblem(f"can't reach the server: {type(exc).__name__}") from exc

    @staticmethod
    def _detail(answer: Any) -> str:
        """What the speech2speech server said. Empty if someone else answered, such as its proxy."""
        try:
            return str(answer.json()["detail"])
        except (ValueError, KeyError, TypeError):
            return ""

    def _ask(self, csr: str, tls: ssl.SSLContext | None) -> str:
        answer = self._post(csr, tls)
        if answer.status_code == 200:
            try:
                return str(answer.json()["certificate"])
            except (ValueError, KeyError, TypeError):
                raise CertificateProblem("the server's answer can't be read") from None
        detail = self._detail(answer)
        if answer.status_code == 404 or detail == "certificate_not_needed":
            raise NotOffered("the server doesn't use certificates for this device")
        if answer.status_code == 401:
            raise CertificateProblem("the server doesn't know this device's key")
        if answer.status_code == 403:
            raise CertificateProblem(
                f"refused ({detail}); an admin has to reset this device's certificate"
            )
        raise CertificateProblem(f"the server answered {answer.status_code} {detail}".rstrip())

    def _check(self, path: Path) -> None:
        """Present the new one once, with an empty request. The server's own answer means it got
        through; a proxy that doesn't accept the certificate answers by itself."""
        context = self._context(path)
        if context is None:
            raise CertificateProblem("the new certificate can't be used")
        answer = self._post("", context)
        if answer.status_code != 400 or not self._detail(answer):
            raise CertificateProblem(f"the new certificate wasn't accepted ({answer.status_code})")

    # ── keeping it current ───────────────────────────────────────

    def refused(self, reason: str) -> None:
        """The server closed a connection because of the certificate. Ask for a new one soon."""
        if not reason.startswith("certificate_"):
            return
        log.warning(
            "certificate_refused",
            reason=reason,
            hint="if this goes on, an admin has to reset this device's certificate",
        )
        self._not_accepted = self._not_accepted or reason != "certificate_required"
        if time.monotonic() - self._tried_at > TRY_AGAIN_S:
            self._now.set()

    async def keep(self, on_new: Callable[[], None] | None = None) -> None:
        """Runs as long as the assistant: gets the first certificate and renews it in time."""
        while True:
            self._now.clear()
            wait = CHECK_EVERY_S
            if await asyncio.to_thread(self.due):
                try:
                    expires = await asyncio.to_thread(self.renew)
                except NotOffered as exc:
                    log.info("certificate_not_offered", detail=str(exc))
                except CertificateProblem as exc:
                    log.warning("certificate_failed", error=str(exc), retry_in_s=TRY_AGAIN_S)
                    wait = TRY_AGAIN_S
                except Exception as exc:  # it must never take the assistant down
                    log.exception("certificate_error", error=str(exc))
                    wait = TRY_AGAIN_S
                else:
                    log.info("certificate_ready", expires=expires.isoformat())
                    if on_new is not None:
                        on_new()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._now.wait(), wait)


__all__ = ["CertificateProblem", "ClientCertificate", "NotOffered"]
