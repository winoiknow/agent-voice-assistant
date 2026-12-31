"""Against a real TLS server that asks for certificates, like the reverse proxy in front of s2s."""

from __future__ import annotations

import asyncio
import datetime
import http.server
import json
import os
import ssl
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID

from voiceagent.config import RealtimeConfig
from voiceagent.realtime import certificate as module
from voiceagent.realtime.certificate import CertificateProblem, ClientCertificate, NotOffered

DAY = datetime.timedelta(days=1)


def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


class Server:
    """The proxy and s2s in one. Keeps the serial numbers it was shown."""

    def __init__(self, folder: Path) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.root = self.sign("Root", self.key.public_key(), ca=True)
        self.roots = folder / "roots.pem"
        self.roots.write_bytes(self.root.public_bytes(Encoding.PEM))
        own = ec.generate_private_key(ec.SECP256R1())
        pem = folder / "server.pem"
        pem.write_bytes(
            own.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
            + self.sign("localhost", own.public_key(), server=True).public_bytes(Encoding.PEM)
        )
        self.days, self.refuse, self.accepts_new = 90, None, True
        self.wrong_key = False
        self.shown: list[int | None] = []
        self.tied: int | None = None
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                shown = self.connection.getpeercert()  # type: ignore[attr-defined]
                serial = int(shown["serialNumber"], 16) if shown else None
                outer.shown.append(serial)
                assert (
                    self.path == "/v1/certificate" and self.headers["authorization"] == "Bearer k"
                )
                status, answer = outer.answer(body["csr"], serial)
                data = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_: Any) -> None:
                pass

        self.http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(pem)
        tls.load_verify_locations(self.roots)
        tls.verify_mode = ssl.CERT_OPTIONAL
        self.http.socket = tls.wrap_socket(self.http.socket, server_side=True)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.url = f"https://localhost:{self.http.server_port}/v1"

    def sign(
        self, cn: str, public: Any, *, ca: bool = False, server: bool = False, days: float = 90
    ) -> x509.Certificate:
        now = datetime.datetime.now(datetime.UTC)
        b = (
            x509.CertificateBuilder()
            .subject_name(_name(cn))
            .issuer_name(_name("Root"))
            .public_key(public)
        )
        b = b.serial_number(x509.random_serial_number())
        b = b.not_valid_before(now - 100 * DAY).not_valid_after(now + days * DAY)
        b = b.add_extension(x509.BasicConstraints(ca, None), True)
        b = b.add_extension(x509.SubjectKeyIdentifier.from_public_key(public), False)
        b = b.add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key()), False
        )
        if ca:
            b = b.add_extension(
                x509.KeyUsage(False, False, False, False, False, True, True, False, False), True
            )
        if server:
            b = b.add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False)
        return b.sign(self.key, SHA256())

    def answer(self, csr: str, serial: int | None) -> tuple[int, Any]:
        if self.refuse:
            return self.refuse
        if self.tied is not None and serial != self.tied:
            return 403, {"detail": "certificate_mismatch" if serial else "certificate_required"}
        if not csr:
            return (
                (400, {"detail": "That isn't a certificate request."})
                if self.accepts_new
                else (400, b"<html>nginx")
            )
        request = x509.load_pem_x509_csr(csr.encode())
        assert not list(request.subject)
        key = (
            ec.generate_private_key(ec.SECP256R1()).public_key()
            if self.wrong_key
            else request.public_key()
        )
        made = self.sign("k_1", key, days=self.days)
        return 200, {
            "certificate": "".join(c.public_bytes(Encoding.PEM).decode() for c in (made, self.root))
        }


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    s = Server(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(s.roots))  # as if the system trusted it
    yield s
    s.http.shutdown()
    s.http.server_close()


@pytest.fixture
def certificate(server: Server, tmp_path: Path) -> ClientCertificate:
    return ClientCertificate(
        RealtimeConfig(
            base_url=server.url,
            ws_base_url=server.url.replace("https", "wss"),
            api_key="k",  # type: ignore[arg-type]
            certificate_file=tmp_path / "own" / "certificate.pem",
        )
    )


def _serial(c: ClientCertificate) -> int:
    return x509.load_pem_x509_certificates(c.path.read_bytes())[0].serial_number


def test_the_first_one_and_the_next(server: Server, certificate: ClientCertificate) -> None:
    assert certificate.tls() is None and certificate.due()
    certificate.renew()
    first = _serial(certificate)
    assert server.shown == [None, first]  # asked without, then tried the new one
    assert certificate.tls() is not None and not certificate.due()
    if os.name == "posix":
        assert certificate.path.stat().st_mode & 0o777 == 0o600
    private = certificate.path.read_bytes().split(b"-----END PRIVATE KEY-----")[0]
    certificate.renew()
    assert server.shown[2:] == [first, _serial(certificate)] and _serial(certificate) != first
    assert not certificate.path.read_bytes().startswith(private)  # a new key each time
    assert [p.name for p in certificate.path.parent.iterdir()] == ["certificate.pem"]


def test_it_renews_in_time_and_never_shows_an_expired_one(
    server: Server, certificate: ClientCertificate
) -> None:
    server.days = 29
    certificate.renew()
    assert certificate.due() and certificate.tls() is not None
    key = ec.generate_private_key(ec.SECP256R1())
    private = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    expired = server.sign("k_1", key.public_key(), days=-1).public_bytes(Encoding.PEM)
    certificate.path.write_bytes(private + expired)
    assert certificate.due() and certificate.tls() is None


@pytest.mark.parametrize("trouble", ["not accepted", "wrong key", "refused", "down"])
def test_the_old_one_stays_if_the_new_one_doesnt_work(
    server: Server, certificate: ClientCertificate, trouble: str
) -> None:
    certificate.renew()
    before = certificate.path.read_bytes()
    if trouble == "not accepted":
        server.accepts_new = False
    elif trouble == "wrong key":
        server.wrong_key = True
    elif trouble == "refused":
        server.refuse = (502, {"detail": "The certificate authority didn't answer as it should."})
    else:
        server.http.shutdown()
        server.http.server_close()
    with pytest.raises(CertificateProblem):
        certificate.renew()
    assert certificate.path.read_bytes() == before
    assert [p.name for p in certificate.path.parent.iterdir()] == ["certificate.pem"]


@pytest.mark.parametrize(
    "answer", [(404, {"detail": "Not Found"}), (403, {"detail": "certificate_not_needed"})]
)
def test_servers_without_certificates(
    server: Server, certificate: ClientCertificate, answer: Any
) -> None:
    server.refuse = answer
    with pytest.raises(NotOffered):
        certificate.renew()
    assert not certificate.path.exists()


def test_a_damaged_file_isnt_used(server: Server, certificate: ClientCertificate) -> None:
    certificate.path.parent.mkdir()
    certificate.path.write_text("nonsense")
    assert certificate.tls() is None and certificate.due()
    certificate.renew()
    assert certificate.tls() is not None


async def _until(check: Any) -> None:
    for _ in range(200):
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("that never happened")


async def test_after_a_reset_it_gets_a_new_one_by_itself(
    server: Server, certificate: ClientCertificate, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "TRY_AGAIN_S", 0.05)
    new: list[int] = []
    task = asyncio.create_task(certificate.keep(lambda: new.append(_serial(certificate))))
    try:
        await _until(lambda: len(new) == 1)
        server.tied = (
            -1
        )  # the server wants another certificate than ours, e.g. because it was revoked
        await asyncio.sleep(0.1)
        certificate.refused("Session limit reached")
        await asyncio.sleep(0.1)
        assert len(server.shown) == 2  # that had nothing to do with the certificate
        certificate.refused("certificate_revoked")
        await _until(lambda: len(server.shown) >= 4)
        assert len(new) == 1 and server.shown[2:] == [None] * len(
            server.shown[2:]
        )  # it doesn't show the refused one
        server.tied = None  # an admin resets it
        await _until(lambda: len(new) == 2)
        assert not certificate.due()
    finally:
        task.cancel()


def test_only_with_tls_and_a_file() -> None:
    assert ClientCertificate.from_config(RealtimeConfig()) is None
    assert ClientCertificate.from_config(RealtimeConfig(certificate_file=Path("c.pem"))) is None
    assert ClientCertificate.from_config(
        RealtimeConfig(certificate_file=Path("c.pem"), ws_base_url="wss://h/v1")
    )
