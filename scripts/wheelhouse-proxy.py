#!/usr/bin/env python3
"""Route package acquisition HTTP/CONNECT traffic through one explicitly selected interface.

Copy-and-edit nmrpeak-repro@7e25717ae9d4b8ad91c2340c374d3fc9cc534441,
docker/bound_http_proxy.py (SHA256 5cdac67879cb511832dc86b7cd81e38980252f9c12a084d3c274c270a36910b2).
Its _query_ipv4 and connect_bound bind DNS and TCP; neither falls back to the
default route. This IPv4-only loopback proxy is cooperative routing, not an
egress firewall: clients can bypass it. No request contents appear in logs.
The wheel acquisition container owns this process's lifetime and resources.
"""

from __future__ import annotations

import argparse
import ipaddress
import os
from pathlib import Path
import secrets
import re
import select
import socket
import socketserver
import struct
import sys
import threading
import tempfile
import time
from urllib.parse import urlsplit


MAX_HEADER_BYTES = 64 * 1024
BUFFER_BYTES = 128 * 1024
HEADER_SECONDS = 30
CONNECT_SECONDS = 30
RELAY_IDLE_SECONDS = 120
MAX_CONNECTIONS = 32


def _remaining(deadline: float, operation: str) -> float:
    """Fail at one absolute deadline; progress cannot reset its budget."""

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"Cannot complete wheelhouse-proxy {operation}: its deadline elapsed.")
    return remaining


def receive_headers(client: socket.socket) -> tuple[bytes, bytes]:
    """Read bounded complete headers within one absolute 30-second budget."""

    deadline = time.monotonic() + HEADER_SECONDS
    data = bytearray()
    while True:
        client.settimeout(_remaining(deadline, "header read"))
        chunk = client.recv(8192)
        _remaining(deadline, "header read")
        if not chunk:
            raise ConnectionError("Cannot read wheelhouse-proxy headers: the client closed before completing them.")
        data.extend(chunk)
        delimiter = data.find(b"\r\n\r\n")
        header_bytes = delimiter + 4 if delimiter >= 0 else len(data)
        if header_bytes > MAX_HEADER_BYTES:
            raise ValueError("Cannot read wheelhouse-proxy headers: the header section exceeds 65536 bytes.")
        if delimiter >= 0:
            return bytes(data[:header_bytes]), bytes(data[header_bytes:])

def parse_destination(header: bytes) -> tuple[str, str, int, bytes]:
    """Keep CONNECT targets unchanged; rewrite absolute HTTP(S) URLs to origin-form."""

    lines = header.split(b"\r\n")
    method, target, version = lines[0].decode("ascii").split(" ", 2)
    method = method.upper()

    if method == "CONNECT":
        host, separator, port_text = target.rpartition(":")
        if not separator or not host:
            raise ValueError("Cannot route wheelhouse-proxy CONNECT: the target must be host:port.")
        port = int(port_text)
        if not 1 <= port <= 65535:
            raise ValueError("Cannot route wheelhouse-proxy CONNECT: the port must be 1 through 65535.")
        return method, host, port, header

    parsed = urlsplit(target)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Cannot route wheelhouse-proxy request: an absolute HTTP or HTTPS URL is required.")
    port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
    if not 1 <= port <= 65535:
        raise ValueError("Cannot route wheelhouse-proxy request: the port must be 1 through 65535.")
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    lines[0] = f"{method} {path} {version}".encode("ascii")
    return method, parsed.hostname, port, b"\r\n".join(lines)


def _dns_name(name: str) -> bytes:
    """Encode bounded IDNA labels in DNS wire form."""

    labels = name.rstrip(".").encode("idna").split(b".")
    if len(name.encode("idna")) > 253 or not labels or any(not label or len(label) > 63 for label in labels):
        raise ValueError("Cannot resolve wheelhouse-proxy destination: require a DNS name of at most 253 bytes with labels of 1 through 63 bytes.")
    return b"".join(bytes((len(label),)) + label for label in labels) + b"\0"


def _read_dns_name(message: bytes, offset: int, depth: int = 0) -> tuple[str, int]:
    """Decode a DNS name with at most sixteen compression-pointer hops.

    Return the decoded text and the byte after its original encoded representation.
    """

    if depth > 16:
        raise ValueError("DNS compression pointer recursion is too deep")
    labels: list[bytes] = []
    next_offset: int | None = None
    while True:
        if offset >= len(message):
            raise ValueError("truncated DNS name")
        size = message[offset]
        if size & 0xC0 == 0xC0:
            if offset + 1 >= len(message):
                raise ValueError("truncated DNS compression pointer")
            pointer = ((size & 0x3F) << 8) | message[offset + 1]
            suffix, _ = _read_dns_name(message, pointer, depth + 1)
            if suffix:
                labels.extend(part.encode("ascii") for part in suffix.split("."))
            next_offset = next_offset or offset + 2
            break
        if size & 0xC0:
            raise ValueError("invalid DNS label encoding")
        offset += 1
        if size == 0:
            next_offset = next_offset or offset
            break
        if offset + size > len(message):
            raise ValueError("truncated DNS label")
        labels.append(message[offset:offset + size])
        offset += size
    return b".".join(labels).decode("ascii").lower(), next_offset


def _dns_servers() -> tuple[str, ...]:
    """Choose configured non-loopback IPv4 resolvers instead of a local DNS stub."""

    paths = (Path("/run/systemd/resolve/resolv.conf"), Path("/etc/resolv.conf"))
    for path in paths:
        try:
            lines = path.read_text(encoding="ascii").splitlines()
        except OSError:
            continue
        servers = []
        for line in lines:
            fields = line.split()
            if len(fields) == 2 and fields[0] == "nameserver":
                try:
                    address = ipaddress.ip_address(fields[1])
                except ValueError:
                    continue
                if address.version == 4 and not address.is_loopback:
                    servers.append(str(address))
        if servers:
            return tuple(dict.fromkeys(servers))
    raise OSError("Cannot resolve wheelhouse-proxy destination: no non-loopback IPv4 DNS server is configured.")


def _query_ipv4(
    host: str, server: str, interface: str, *, deadline: float,
) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Query IPv4 DNS on the chosen device within the shared connection budget."""

    query_deadline = min(deadline, time.monotonic() + 3)
    _remaining(query_deadline, "DNS query")
    transaction = secrets.randbits(16)
    question = _dns_name(host) + struct.pack("!HH", 1, 1)
    request = struct.pack("!HHHHHH", transaction, 0x0100, 1, 0, 0, 0) + question
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as resolver:
        resolver.setsockopt(
            socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b"\0"
        )
        resolver.settimeout(_remaining(query_deadline, "DNS query"))
        resolver.connect((server, 53))
        resolver.settimeout(_remaining(query_deadline, "DNS query"))
        resolver.send(request)
        resolver.settimeout(_remaining(query_deadline, "DNS query"))
        response = resolver.recv(65535)
    if len(response) < 12:
        raise OSError("truncated DNS response")
    response_id, flags, questions, answers, authorities, additional = struct.unpack(
        "!HHHHHH", response[:12]
    )
    if response_id != transaction or not flags & 0x8000:
        raise OSError("mismatched DNS response")
    if flags & 0x0200:
        raise OSError("truncated UDP DNS response")
    if flags & 0x000F:
        raise OSError(f"DNS server returned rcode {flags & 0x000F}")
    if questions != 1:
        raise OSError("DNS response has the wrong question count")
    offset = 12
    question_name, offset = _read_dns_name(response, offset)
    if offset + 4 > len(response):
        raise OSError("truncated DNS question")
    question_type, question_class = struct.unpack("!HH", response[offset:offset + 4])
    offset += 4
    expected_name = host.rstrip(".").encode("idna").decode("ascii").lower()
    if question_name != expected_name or (question_type, question_class) != (1, 1):
        raise OSError("DNS response question does not match the request")
    addresses: dict[str, list[str]] = {}
    aliases: dict[str, str] = {}
    for _ in range(answers + authorities + additional):
        owner, offset = _read_dns_name(response, offset)
        if offset + 10 > len(response):
            raise OSError("truncated DNS record")
        record_type, record_class, _ttl, size = struct.unpack("!HHIH", response[offset:offset + 10])
        offset += 10
        end = offset + size
        if end > len(response):
            raise OSError("truncated DNS record data")
        if record_class == 1 and record_type == 1 and size == 4:
            addresses.setdefault(owner, []).append(socket.inet_ntoa(response[offset:end]))
        elif record_class == 1 and record_type == 5:
            aliases[owner], _ = _read_dns_name(response, offset)
        offset = end
    return addresses, aliases


def resolve_ipv4_bound(host: str, interface: str, *, deadline: float) -> tuple[str, ...]:
    """Follow bounded IPv4 aliases without using an unbound system resolver."""
    try:
        return (str(ipaddress.IPv4Address(host)),)
    except ipaddress.AddressValueError:
        pass
    normalized_host = host.rstrip(".").encode("idna").decode("ascii").lower()
    errors = []
    for server in _dns_servers():
        _remaining(deadline, "DNS resolution")
        try:
            current = normalized_host
            visited = set()
            for _ in range(16):
                if current in visited:
                    raise OSError(f"DNS alias cycle while resolving {host}")
                visited.add(current)
                addresses, aliases = _query_ipv4(current, server, interface, deadline=deadline)
                if current in addresses:
                    return tuple(addresses[current])
                if current not in aliases:
                    break
                current = aliases[current]
            errors.append(f"{server}: response contains no IPv4 address for {host}")
        except (OSError, UnicodeError, ValueError) as error:
            errors.append(f"{server}: {error}")
    raise OSError("Cannot resolve wheelhouse-proxy destination on the selected interface: " + "; ".join(errors))


def connect_bound(host: str, port: int, interface: str) -> socket.socket:
    """Return one device-bound connection within a shared DNS/address budget."""

    deadline = time.monotonic() + CONNECT_SECONDS
    last_error: OSError | None = None
    for address in resolve_ipv4_bound(host, interface, deadline=deadline):
        _remaining(deadline, "connection")
        outbound = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            outbound.setsockopt(
                socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b"\0"
            )
            outbound.settimeout(_remaining(deadline, "connection"))
            outbound.connect((address, port))
            return outbound
        except OSError as error:
            last_error = error
            outbound.close()
    raise last_error or OSError("Cannot connect wheelhouse-proxy destination: DNS returned no IPv4 address.")

def relay(left: socket.socket, right: socket.socket) -> None:
    """Preserve TCP half-closes within the 120-second forwarding inactivity budget."""

    readers = [left, right]
    deadline = time.monotonic() + RELAY_IDLE_SECONDS
    while readers:
        readable, _, _ = select.select(readers, (), (), _remaining(deadline, "relay"))
        if not readable:
            raise TimeoutError("Cannot continue wheelhouse-proxy relay: no forwarding completed within 120 seconds.")
        for source in readable:
            destination = right if source is left else left
            source.settimeout(_remaining(deadline, "relay read"))
            data = source.recv(BUFFER_BYTES)
            if not data:
                # EOF closes only this read direction. The opposite direction
                # may still carry the response to a completed client upload.
                readers.remove(source)
                destination.shutdown(socket.SHUT_WR)
                continue
            # A writable peer may still stall after select. Bound sendall too,
            # and reset inactivity only when actual forwarding completes.
            destination.settimeout(_remaining(deadline, "relay write"))
            destination.sendall(data)
            deadline = time.monotonic() + RELAY_IDLE_SECONDS

class ProxyHandler(socketserver.BaseRequestHandler):
    """Project private transport errors to a fixed HTTP failure and safe log."""

    def handle(self) -> None:
        phase = "header read"
        try:
            header, remainder = receive_headers(self.request)
            phase = "request admission"
            method, host, port, forwarded_header = parse_destination(header)
            phase = "device-bound connection"
            with connect_bound(host, port, self.server.outbound_interface) as outbound:
                print(f"Build proxy connection opened at {time.time():.3f}.", flush=True)
                phase = "forwarding"
                self.request.settimeout(RELAY_IDLE_SECONDS)
                outbound.settimeout(RELAY_IDLE_SECONDS)
                if method == "CONNECT":
                    self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                else:
                    outbound.sendall(forwarded_header)
                if remainder:
                    outbound.sendall(remainder)
                relay(self.request, outbound)
        except (ConnectionError, OSError, UnicodeError, ValueError) as error:
            # A write may partially succeed before raising. Once forwarding
            # starts, another HTTP status would corrupt a tunnel or response;
            # close instead, without claiming the upstream request had no effect.
            if phase != "forwarding":
                try:
                    self.request.settimeout(1)
                    self.request.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                except OSError:
                    pass
            # Parser/OS exception text can quote private headers or URL queries.
            # Report only the fixed phase and built-in exception classification.
            print(
                f"Cannot forward wheelhouse-proxy request: {phase} failed "
                f"({type(error).__name__}); request contents are not logged.",
                file=sys.stderr, flush=True,
            )

class ProxyServer(socketserver.ThreadingTCPServer):
    """Cap accepted workers before allocating threads; overload closes the peer."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address: tuple[str, int], interface: str):
        self.outbound_interface = interface
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(address, ProxyHandler)

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address) -> None:
        """Do not let socketserver's default traceback reveal request state."""

        print("Cannot serve wheelhouse-proxy request: its worker failed; request contents are not logged.", file=sys.stderr, flush=True)


def require_interface(interface: str) -> None:
    """Accept one native Linux interface name, never a filesystem selector."""

    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}", interface):
        raise ValueError("Cannot start wheelhouse proxy: require an ASCII interface name of 1 through 15 bytes, without paths or whitespace.")
    try:
        socket.if_nametoindex(interface)
    except OSError:
        raise ValueError("Cannot start wheelhouse proxy: the selected network interface does not exist.") from None

def main() -> None:
    """Publish an exclusive readiness file for the operation-owned listener."""

    parser = argparse.ArgumentParser()
    parser.add_argument("--interface", required=True)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--ready-file", type=Path, required=True)
    args = parser.parse_args()
    try:
        require_interface(args.interface)
    except ValueError as error:
        raise SystemExit(str(error)) from None

    with ProxyServer(("127.0.0.1", args.port), args.interface) as server:
        port = server.server_address[1]
        try:
            descriptor, temporary = tempfile.mkstemp(prefix=".proxy-ready.", dir=args.ready_file.parent)
            try:
                with os.fdopen(descriptor, "w", encoding="ascii") as ready:
                    ready.write(f"{port}\n")
                # Readers must never observe the empty file between creation
                # and buffered write. Linking publishes complete bytes without
                # overwriting another producer's receipt or following a link.
                os.link(temporary, args.ready_file, follow_symlinks=False)
            finally:
                Path(temporary).unlink()
        except OSError:
            raise SystemExit("Cannot start wheelhouse proxy: a new readiness file could not be created.") from None
        server.serve_forever()

if __name__ == "__main__":
    main()
