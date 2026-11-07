"""A local HTTPS service for the language model that interprets Magnet Job text."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import ipaddress
from pathlib import Path
import ssl
import tempfile
from time import monotonic

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.x509.oid import NameOID


@dataclass(frozen=True)
class ProseRequest:
    received_at: float
    body: bytes


class ProseServicePeer:
    """Record real requests; the test supplies each complete HTTP response."""

    def __init__(self, reply):
        self.reply = reply
        self.requests = []
        self.handlers = set()
        self.received = asyncio.Event()

    async def __aenter__(self):
        self.scratch = tempfile.TemporaryDirectory()
        root = Path(self.scratch.name)
        key = Ed25519PrivateKey.generate()
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Magnet prose test service")])
        now = datetime.now(timezone.utc)
        certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([
                x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False).sign(key, None))
        self.ca = certificate.public_bytes(serialization.Encoding.PEM)
        (root / "certificate.pem").write_bytes(self.ca)
        (root / "key.pem").write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(root / "certificate.pem", root / "key.pem")
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0, ssl=context,
                                                ssl_handshake_timeout=0.5, ssl_shutdown_timeout=0.5)
        self.url = f"https://127.0.0.1:{self.server.sockets[0].getsockname()[1]}/chat/completions"
        return self

    async def _serve(self, reader, writer):
        task = asyncio.current_task()
        self.handlers.add(task)
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            length, = (int(line.split(b":", 1)[1]) for line in headers.split(b"\r\n")
                       if line.lower().startswith(b"content-length:"))
            body = await reader.readexactly(length)
            self.requests.append(ProseRequest(monotonic(), body))
            self.received.set()
            reply = self.reply(body)
            if asyncio.iscoroutine(reply):
                reply = await reply
            status, extra_headers, response = reply
            writer.write(f"HTTP/1.1 {status} Test response\r\n".encode()
                + b"Content-Type: application/json\r\nConnection: close\r\n"
                + b"".join(name + b": " + value + b"\r\n" for name, value in extra_headers)
                + b"Content-Length: " + str(len(response)).encode() + b"\r\n\r\n" + response)
            await writer.drain()
            await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()
            self.handlers.discard(task)

    async def __aexit__(self, *_failure):
        self.server.close()
        await self.server.wait_closed()
        for task in tuple(self.handlers):
            task.cancel()
        await asyncio.gather(*self.handlers, return_exceptions=True)
        self.scratch.cleanup()
