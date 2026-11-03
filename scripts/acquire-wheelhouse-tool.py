#!/usr/bin/env python3
"""Acquire the pinned shared tool before it can acquire wheelhouse artifacts."""

import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


class InsecureRedirect(ValueError):
    pass


class HttpsRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        if urllib.parse.urlsplit(new_url).scheme != "https":
            raise InsecureRedirect("the release asset redirected to a non-HTTPS URL")
        return super().redirect_request(request, fp, code, message, headers, new_url)


def cached(directory, name, expected):
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return False
    with os.fdopen(descriptor, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("the existing tool is not a regular file")
        if metadata.st_size > 16 * 1024 * 1024:
            raise ValueError("the existing tool exceeds 16 MiB; it was preserved")
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError("the existing tool differs from the pinned release; it was preserved")
    return True


def acquire(pool, pin):
    release = json.loads(pin.read_text(encoding="utf-8"))
    version, expected = release["version"], release["sha256"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("the tool release pin is malformed")
    name = f"wheelhouse-tool-{version}.pyz"
    directory = os.open(pool, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory, fcntl.LOCK_SH)
        if cached(directory, name, expected):
            return
        fcntl.flock(directory, fcntl.LOCK_UN)
        fcntl.flock(directory, fcntl.LOCK_EX)
        if cached(directory, name, expected):
            return
        url = f"https://github.com/numpde/nmr-provider-tools/releases/download/v{version}/{name}"
        temporary = f".wheelhouse-tool-{secrets.token_hex(16)}.part"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(descriptor, "wb") as target:
                try:
                    source = urllib.request.build_opener(HttpsRedirects()).open(url, timeout=60)
                except urllib.error.HTTPError as error:
                    raise OSError(f"the release server returned HTTP {error.code}") from error
                except urllib.error.URLError as error:
                    reason = error.reason
                    if isinstance(reason, socket.gaierror):
                        detail = "DNS lookup failed"
                    elif isinstance(reason, ssl.SSLError):
                        detail = "TLS verification failed"
                    elif isinstance(reason, TimeoutError):
                        detail = "the connection timed out"
                    else:
                        detail = "the network connection failed"
                    raise OSError(detail) from error
                except (OSError, http.client.HTTPException) as error:
                    raise OSError("the release connection failed") from error
                with source:
                    digest = hashlib.sha256()
                    size = 0
                    deadline = time.monotonic() + 300
                    while True:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("the release download exceeded its time limit")
                        try:
                            block = source.read1(1024 * 1024)
                        except (OSError, http.client.HTTPException) as error:
                            raise OSError("the release download was interrupted") from error
                        if not block:
                            break
                        size += len(block)
                        if size > 16 * 1024 * 1024:
                            raise ValueError("the release asset exceeds 16 MiB")
                        digest.update(block)
                        target.write(block)
                if digest.hexdigest() != expected:
                    raise ValueError("downloaded tool bytes differ from the pinned release")
                target.flush()
                os.fchmod(target.fileno(), 0o644)
                os.fsync(target.fileno())
            try:
                os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            except FileExistsError:
                if not cached(directory, name, expected):
                    raise FileNotFoundError("the competing tool file disappeared")
            os.fsync(directory)
        finally:
            primary_failure = sys.exc_info()[0] is not None
            try:
                os.unlink(temporary, dir_fd=directory)
            except OSError:
                if not primary_failure:
                    raise
                print("Cannot remove the temporary wheelhouse-tool download; it may remain in WHEELHOUSE.", file=sys.stderr)
    finally:
        os.close(directory)


if __name__ == "__main__":
    try:
        if len(sys.argv) != 3:
            raise ValueError("supply the wheelhouse and pinned tool release file")
        acquire(Path(sys.argv[1]), Path(sys.argv[2]))
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as error:
        detail = os.strerror(error.errno) if isinstance(error, OSError) and error.errno else str(error)
        print(f"Cannot acquire the shared wheelhouse tool: {detail}.", file=sys.stderr)
        sys.exit(2)
