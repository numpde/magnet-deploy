#!/usr/bin/env python3
"""Capture one NMR Job with verbatim input and two-space-indented JSON results.

The API owns authorization, result identity and signing. This command owns the
local capture, bounded downloads and the source.json completion marker.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import importlib
import json
import os
import re
import selectors
import shutil
import signal
import ssl
import stat
import subprocess
import sys
import threading
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
from pathlib import Path
from time import monotonic
from types import FrameType
from typing import Never, cast
from urllib.parse import urlencode, urlsplit

try:
    import httpx
except ImportError:
    raise SystemExit('Cannot run the Job capture: this Python interpreter needs httpx.') from None


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_API_DIRECTORY = REPOSITORY_ROOT.parent / 'nmr-api-v1'
DEFAULT_OUTPUT_DIRECTORY = REPOSITORY_ROOT / 'docs/2026-11-06__Magnet-CHF/job-example'
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_CAPTURE_BYTES = 256 * 1024 * 1024
MAX_CREDENTIAL_BYTES = 64 * 1024
MAX_PAGES = 1_000
MAX_RESULTS = 10_000
MAX_CURSOR_BYTES = 4_096
REQUEST_SECONDS = 30.0
CAPTURE_SECONDS = 600.0
RESULT_PREFIX = 'analysis_result:sha256:'

REFERENCE_PATTERNS = {
    'job_ref': re.compile(r'job:[A-Za-z0-9_.-]{1,124}'),
    'provider_ref': re.compile(r'provider:[A-Za-z0-9_.-]{1,119}'),
    'project_ref': re.compile(r'project:[A-Za-z0-9_.-]{1,120}'),
    'analysis_kind_ref': re.compile(r'[a-z][a-z0-9]*(?:_[a-z0-9]+)*'),
    'execution_attempt_ref': re.compile(r'execution_attempt:sha256:[0-9a-f]{64}'),
    'analysis_result_ref': re.compile(r'analysis_result:sha256:[0-9a-f]{64}'),
    'result_fingerprint': re.compile(r'sha256:[0-9a-f]{64}'),
    'specification_fingerprint': re.compile(r'sha256:[0-9a-f]{64}'),
}

CURSOR_PATTERN = re.compile(
    r'(?:[A-Za-z0-9_-]{4})*'
    r'(?:[A-Za-z0-9_-][AQgw]|[A-Za-z0-9_-]{2}[AEIMQUYcgkosw048]|[A-Za-z0-9_-]{4})'
)


class CaptureError(Exception):
    """An anticipated failure with operator-safe text; private causes stay chained."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Options:
    """Checked selections for one API and one new local capture."""

    api_origin: str
    job_ref: str
    api_directory: Path
    credential_file: Path | None
    output_directory: Path
    ca_file: Path | None
    provider_names: Mapping[str, str]


@dataclass(frozen=True, slots=True, kw_only=True)
class ResultMetadata:
    """The seven immutable listing facts reconciled against a result read."""

    analysis_result_ref: str
    execution_attempt_ref: str
    created_at: str
    provider_ref: str
    result_schema_id: str
    result_fingerprint: str
    result_byte_length: int

    @property
    def result_id(self) -> str:
        """Return the result identity digest, which is not its payload digest."""

        return self.analysis_result_ref.removeprefix(RESULT_PREFIX)


def _safe_path(path: Path) -> str:
    """Bound and escape a path for the operator's diagnostic stream."""

    return ascii(str(path))[:4096]


def _remaining(deadline: float) -> float:
    """Return seconds left on a monotonic deadline, refusing expired work."""
    remaining = deadline - monotonic()

    if not (remaining > 0):
        raise CaptureError('Cannot continue the Job capture: its download deadline expired.')

    return remaining


@contextmanager
def _request_window(deadline: float) -> Iterator[None]:
    """Interrupt synchronous signing/HTTP at an absolute deadline on the main thread.

    HTTPX read timeouts measure individual waits. This POSIX CLI additionally
    needs a total exchange deadline, including a peer that sends data slowly.
    Filesystem publication happens outside this timer.
    """

    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError('The synchronous API deadline requires the main thread.')

    if signal.getitimer(signal.ITIMER_REAL)[0] != 0:
        raise RuntimeError('The API request cannot take ownership of an already active interval timer.')

    def expired(_number: int, _frame: FrameType | None) -> Never:
        raise CaptureError('Cannot finish the API read: its total request deadline expired.')

    previous_handler = signal.getsignal(signal.SIGALRM)

    try:
        signal.signal(signal.SIGALRM, expired)
        signal.setitimer(signal.ITIMER_REAL, _remaining(deadline))
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)


def _io_failure(operation: str, error: OSError) -> CaptureError:
    """Describe filesystem failure without rendering an arbitrary OS exception."""
    detail = os.strerror(error.errno) if error.errno is not None else 'local I/O failed'

    return CaptureError(f'Cannot {operation}: {detail} (errno={error.errno}).')


def _reference(name: str, value: object) -> str:
    """Admit the bounded public reference used by this script's routes and names."""

    if not (isinstance(value, str) and (len(value) <= 128) and REFERENCE_PATTERNS[name].fullmatch(value)):
        raise CaptureError(f'Cannot read API metadata: {name} does not match its public contract.')

    return value


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject duplicate JSON keys without including private key names or values."""
    document: dict[str, object] = {}

    for (key, value) in pairs:
        if key in document:
            raise ValueError('Duplicate JSON object key.')

        document[key] = value

    return document


def _reject_constant(_value: str) -> Never:
    """Reject JSON's non-finite extensions at the decoder boundary."""
    raise ValueError('Non-finite JSON number.')


def _json_value(content: bytes, *, operation: str) -> object:
    """Decode JSON while keeping rejected content out of diagnostics."""

    try:
        document: object = json.loads(
            content.decode('utf-8'),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except (UnicodeError, ValueError, RecursionError) as error:
        raise CaptureError(
            f'Cannot {operation}: UTF-8 JSON without duplicate keys or non-finite numbers is required.'
        ) from error

    return document


def _json_object(content: bytes, *, operation: str) -> dict[str, object]:
    """Require an object for API metadata and credential contracts."""
    document = _json_value(content, operation=operation)

    if not isinstance(document, dict):
        raise CaptureError(f'Cannot {operation}: the JSON document must be an object.')

    return cast('dict[str, object]', document)


def _indented_json(document: object, *, operation: str) -> bytes:
    """Render saved JSON consistently, with a final newline and no private errors."""
    try:
        return (json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    except (UnicodeError, ValueError, RecursionError) as error:
        raise CaptureError(
            f'Cannot {operation}: its values cannot be represented as finite UTF-8 JSON.'
        ) from error


def _base64_bytes(value: str, *, operation: str) -> bytes:
    """Decode canonical padded Base64, including checking unused trailing bits."""

    try:
        decoded = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as error:
        raise CaptureError(f'Cannot {operation}: canonical padded Base64 is required.') from error

    if not (base64.b64encode(decoded).decode('ascii') == value):
        raise CaptureError(f'Cannot {operation}: the Base64 encoding is not canonical.')

    return decoded


def _schema(document: Mapping[str, object], expected: str) -> None:
    """Select the response version without echoing an untrusted discriminator."""

    if not (document.get('schema_id') == expected):
        raise CaptureError(f'Cannot read the API response: schema_id must be {expected}.')


def _result_metadata(value: object) -> ResultMetadata:
    """Project the exact listing/read comparison fields after boundary validation."""

    match value:
        case {
            'analysis_result_ref': str(result_ref),
            'execution_attempt_ref': str(attempt_ref),
            'created_at': str(created_at),
            'provider_ref': str(provider_ref),
            'result_schema_id': str(schema_id),
            'result_fingerprint': str(fingerprint),
            'result_byte_length': int(byte_length),
        }:
            if not ((type(byte_length) is int) and (1 <= byte_length <= 786_432)):
                raise CaptureError('Cannot read result metadata: result_byte_length must be an integer from 1 through 786432.')

            return ResultMetadata(
                analysis_result_ref=_reference('analysis_result_ref', result_ref),
                execution_attempt_ref=_reference('execution_attempt_ref', attempt_ref),
                created_at=created_at,
                provider_ref=_reference('provider_ref', provider_ref),
                result_schema_id=schema_id,
                result_fingerprint=_reference('result_fingerprint', fingerprint),
                result_byte_length=byte_length,
            )
        case _:
            raise CaptureError('Cannot read result metadata: the seven required identity, provenance and byte fields are missing or have wrong types.')


def _page_items(document: Mapping[str, object], field: str) -> list[object]:
    """Admit one bounded page without treating a missing collection as empty."""
    items = document.get(field)

    if not (isinstance(items, list) and (len(items) <= 100)):
        raise CaptureError(f'Cannot read the API page: {field} must be an array of at most 100 items.')

    return items


def _next_cursor(document: Mapping[str, object], seen: set[str]) -> str | None:
    """Admit an opaque cursor and remember it before the next page is requested."""

    if 'next_cursor' not in document:
        raise CaptureError('Cannot finish API pagination: the response lacks next_cursor.')

    cursor = document['next_cursor']

    if cursor is None:
        return None

    if not (
        isinstance(cursor, str) and
        (len(cursor) <= MAX_CURSOR_BYTES) and
        CURSOR_PATTERN.fullmatch(cursor) and
        (cursor not in seen)
    ):
        raise CaptureError('Cannot finish API pagination: the cursor is repeated, oversized or not canonical unpadded Base64URL.')

    seen.add(cursor)

    return cursor


def parse_arguments(argv: Sequence[str] | None = None) -> Options:
    """Select one canonical HTTPS API, one Job, and explicit optional overrides."""
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument('--origin', dest='api_origin', required=True)
    parser.add_argument('--job-ref', required=True)
    parser.add_argument('--api-dir', dest='api_directory', type=Path, default=DEFAULT_API_DIRECTORY)
    parser.add_argument('--credential', dest='credential_file', type=Path)
    parser.add_argument('--output', dest='output_directory', type=Path, default=DEFAULT_OUTPUT_DIRECTORY)
    parser.add_argument('--ca-file', type=Path)
    parser.add_argument('--provider-name', action='append', default=[], metavar='PROVIDER_REF=NAME')
    arguments = parser.parse_args(argv)

    try:
        origin = arguments.api_origin

        if not (origin.isascii() and all((33 <= ord(character) <= 126) for character in origin)):
            raise ValueError

        endpoint = urlsplit(origin)
        port = endpoint.port

        if not (
            (endpoint.scheme == 'https') and
            endpoint.hostname and
            (endpoint.username is None) and
            (endpoint.password is None) and
            (endpoint.path in ('', '/')) and
            ('?' not in origin) and
            ('#' not in origin) and
            ((port is None) or (1 <= port <= 65535))
        ):
            raise ValueError

        canonical_origin = str(httpx.URL(origin)).rstrip('/')
    except (ValueError, httpx.InvalidURL) as error:
        raise CaptureError(
            'Cannot select the API: --origin must be an ASCII HTTPS origin with no credentials, resource path, query or fragment.'
        ) from error

    provider_names: dict[str, str] = {}

    for assignment in arguments.provider_name:
        (provider_ref, separator, name) = assignment.partition('=')

        if not separator:
            raise CaptureError('Cannot select a provider name: use --provider-name PROVIDER_REF=NAME.')

        _reference('provider_ref', provider_ref)

        if provider_ref in provider_names:
            raise CaptureError('Cannot select provider names: a provider reference was assigned more than once.')

        provider_names[provider_ref] = name

    return Options(
        api_origin=canonical_origin,
        job_ref=_reference('job_ref', arguments.job_ref),
        api_directory=arguments.api_directory.expanduser().absolute(),
        credential_file=arguments.credential_file.expanduser().absolute() if arguments.credential_file else None,
        output_directory=arguments.output_directory.expanduser().absolute(),
        ca_file=arguments.ca_file.expanduser().absolute() if arguments.ca_file else None,
        provider_names=provider_names,
    )


def select_user_credential(*, api_directory: Path, credential_file: Path | None = None) -> Path:
    """Choose and admit a local user artifact; API authorization remains remote."""

    if credential_file is None:
        candidates = sorted(api_directory.glob('secrets/*/users/*/signing.private.json'))

        if len(candidates) == 1:
            credential_file = candidates[0]
        elif sys.stdin.isatty():
            for (choice_number, candidate) in enumerate(candidates, 1):
                sys.stderr.write(f'{choice_number}: {_safe_path(candidate)}\n')

            sys.stderr.write('User credential number or path: ')

            try:
                selection = input().strip()
            except EOFError as error:
                raise CaptureError(
                    'Cannot select a user credential: supply --credential or choose a candidate interactively.'
                ) from error

            if not selection:
                raise CaptureError('Cannot select a user credential: the selection is empty.')

            if selection.isascii() and selection.isdecimal():
                if not ((len(selection) <= 4) and (1 <= int(selection) <= len(candidates))):
                    raise CaptureError('Cannot select a user credential: the candidate number is out of range.')

                credential_file = candidates[int(selection) - 1]
            else:
                credential_file = Path(selection).expanduser().absolute()
        else:
            raise CaptureError(f'Cannot select a user credential: found {len(candidates)} candidates under nmr-api-v1/secrets/*/users; supply --credential.')

    try:
        descriptor = os.open(credential_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)

        with os.fdopen(descriptor, 'rb') as credential_stream:
            metadata = os.fstat(credential_stream.fileno())

            if not (
                stat.S_ISREG(metadata.st_mode) and
                (metadata.st_uid == os.getuid()) and
                (stat.S_IMODE(metadata.st_mode) in (0o400, 0o600)) and
                (metadata.st_size <= MAX_CREDENTIAL_BYTES)
            ):
                raise CaptureError('Cannot admit the user credential: require a caller-owned regular file, mode 0400 or 0600, and at most 65536 bytes.')

            content = credential_stream.read(MAX_CREDENTIAL_BYTES + 1)
    except OSError as error:
        raise _io_failure('open the selected user credential', error) from error

    if len(content) > MAX_CREDENTIAL_BYTES:
        raise CaptureError('Cannot admit the user credential: its contents exceed 65536 bytes.')

    _admit_user_document(_json_object(content, operation='read the user credential'))

    return credential_file


def _admit_user_document(document: Mapping[str, object]) -> None:
    """Check the closed user-artifact shape without asserting remote authorization."""

    required = {
        'schema_id',
        'profile',
        'principal_ref',
        'credential_ref',
        'algorithm',
        'public_key_spki_der_b64',
        'private_key_pkcs8_pem',
    }

    if not ((document.keys() == required) and all(isinstance(value, str) for value in document.values())):
        raise CaptureError('Cannot admit the user credential: its seven required signing fields must be strings, with no extra fields.')

    if not (
        (document['schema_id'] in ('nmr.user.private_signing_credential.v1', 'nmr.user.private_signing_credential.v2')) and
        (document['algorithm'] == 'ed25519') and
        (document['profile'] in ('dev', 'dev-local', 'run')) and
        (document['private_key_pkcs8_pem']) and
        (document['public_key_spki_der_b64'])
    ):
        raise CaptureError('Cannot admit the user credential: its schema, algorithm, profile or key encoding does not match a supported user artifact.')

    principal_ref = cast('str', document['principal_ref'])
    credential_ref = cast('str', document['credential_ref'])
    principal = re.fullmatch(r'principal:user:([a-z0-9]+(?:-[a-z0-9]+)*)', principal_ref)

    if not (principal and (len(principal_ref) <= 128) and (len(credential_ref) <= 128)):
        raise CaptureError('Cannot admit the user credential: its principal or credential reference does not match the user-artifact contract.')

    if document['schema_id'] == 'nmr.user.private_signing_credential.v1':
        valid_identity = (credential_ref == f'credential:user:{principal.group(1)}:initial')
    else:
        valid_identity = (re.fullmatch(r'credential:user:key:v1:[0-9a-f]{64}', credential_ref) is not None)

    if not valid_identity:
        raise CaptureError('Cannot admit the user credential: its credential reference does not match the selected artifact version.')

    _base64_bytes(cast('str', document['public_key_spki_der_b64']), operation='read the user public-key encoding')


def sign_api_request(
    request: httpx.Request,
    *,
    api_origin: str,
    signing_helper: Path,
    credential_file: Path,
    deadline: float,
) -> httpx.Request:
    """Sign the actual raw target via the maintained local helper, with bounded pipes."""

    if not (
        (request.method == 'GET') and
        (not request.content) and
        (request.url.scheme == 'https') and
        (request.url.netloc == httpx.URL(api_origin).netloc)
    ):
        raise CaptureError('Cannot sign the API request: only bodyless GETs to the selected origin are allowed.')

    request_deadline = min(deadline, cast('float', request.extensions['capture_deadline']))
    (raw_path, _, raw_query) = request.url.raw_path.partition(b'?')

    command = [
        sys.executable,
        '-B',
        str(signing_helper),
        str(credential_file),
        'GET',
        request.url.netloc.decode('ascii'),
        raw_path.decode('ascii'),
        raw_query.decode('ascii'),
    ]

    output = _run_signing_helper(command, deadline=request_deadline)
    lines = output.split(b'\n')

    if not ((len(lines) == 3) and (lines[-1] == b'') and (b'\r' not in output)):
        raise CaptureError('Cannot sign the API request: the helper must return exactly two LF-terminated signature headers.')

    headers: dict[str, str] = {}

    for line in lines[:-1]:
        (name, separator, value) = line.partition(b': ')

        if not (
            (separator) and
            (name in (b'signature-input', b'signature')) and
            (value) and
            all(
                (32 <= character <= 126)
                for character in value
            )
        ):
            raise CaptureError('Cannot sign the API request: the helper returned malformed signature headers.')

        header_name = name.decode('ascii')

        if header_name in headers:
            raise CaptureError('Cannot sign the API request: the helper returned a duplicate signature header.')

        headers[header_name] = value.decode('ascii')

    if not (headers.keys() == {'signature-input', 'signature'}):
        raise CaptureError('Cannot sign the API request: both Signature-Input and Signature are required.')

    request.headers.update(headers)
    request.extensions['timeout'] = httpx.Timeout(_remaining(request_deadline)).as_dict()

    return request


def _run_signing_helper(command: Sequence[str], *, deadline: float) -> bytes:
    """Bound both child pipes and always reap the local signer before returning."""
    buffers = {'stdout': bytearray(), 'stderr': bytearray()}
    ceilings = {'stdout': 8192, 'stderr': 65536}

    try:
        with subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE
        ) as process:
            try:
                with selectors.DefaultSelector() as selector:
                    assert (process.stdout is not None) and (process.stderr is not None)
                    selector.register(process.stdout, selectors.EVENT_READ, 'stdout')
                    selector.register(process.stderr, selectors.EVENT_READ, 'stderr')

                    while selector.get_map():
                        for (key, _events) in selector.select(min(_remaining(deadline), 1.0)):
                            stream_name = cast('str', key.data)
                            chunk = os.read(key.fd, min(8192, ceilings[stream_name] + 1 - len(buffers[stream_name])))

                            if not chunk:
                                selector.unregister(key.fileobj)
                                continue

                            buffers[stream_name].extend(chunk)

                            if len(buffers[stream_name]) > ceilings[stream_name]:
                                raise CaptureError('Cannot sign the API request: the local helper exceeded its output limit.')

                    return_code = process.wait(timeout=_remaining(deadline))

                if return_code:
                    raise CaptureError(f'Cannot sign the API request: the local helper exited with status {return_code}; check its dependencies and the selected credential.')
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
    except OSError as error:
        raise CaptureError(f'Cannot run the local API signer: process I/O failed (errno={error.errno}).') from error
    except subprocess.TimeoutExpired as error:
        raise CaptureError(
            'Cannot sign the API request: the local helper could not complete within the request budget.'
        ) from error

    return bytes(buffers['stdout'])


@contextmanager
def open_api_session(
    *,
    api_origin: str,
    api_directory: Path,
    credential_file: Path,
    deadline: float,
    ca_file: Path | None = None,
) -> Iterator[httpx.Client]:
    """Own one HTTPS client; local dependency/TLS failures precede network access."""
    signing_helper = api_directory / 'nmr_api/discovery_examples/sign_request.py'

    if not signing_helper.is_file():
        raise CaptureError('Cannot prepare API signing: --api-dir lacks nmr_api/discovery_examples/sign_request.py.')

    try:
        importlib.import_module('cryptography.hazmat.primitives.asymmetric.ed25519')
    except ImportError as error:
        raise CaptureError('Cannot prepare API signing: this Python interpreter needs cryptography.') from error

    try:
        tls_context = ssl.create_default_context(cafile=ca_file)
    except (OSError, ssl.SSLError) as error:
        raise CaptureError('Cannot prepare API TLS: the selected CA trust could not be loaded.') from error

    authentication = partial(
        sign_api_request,
        api_origin=api_origin,
        signing_helper=signing_helper,
        credential_file=credential_file,
        deadline=deadline,
    )

    transport = httpx.HTTPTransport(verify=tls_context, retries=0, trust_env=False)

    with httpx.Client(
        base_url=api_origin,
        transport=transport,
        auth=authentication,
        follow_redirects=False,
        trust_env=False,
        timeout=REQUEST_SECONDS,
        headers={'Accept-Encoding': 'identity'},
    ) as api_session:
        yield api_session


def check_capture_budget(*, capture_directory: Path, deadline: float, additional_bytes: int = 0) -> None:
    """Check elapsed time and authoritative on-disk sizes before accepting more bytes."""

    if additional_bytes < 0:
        raise ValueError('additional_bytes must not be negative')

    _remaining(deadline)
    total_bytes = 0

    try:
        for path in capture_directory.rglob('*'):
            metadata = path.lstat()

            if stat.S_ISREG(metadata.st_mode):
                total_bytes += metadata.st_size
            elif not stat.S_ISDIR(metadata.st_mode):
                raise CaptureError('Cannot continue the capture: its private directory contains an unexpected non-regular entry.')
    except OSError as error:
        raise _io_failure('measure the capture directory', error) from error

    if (total_bytes + additional_bytes) > MAX_CAPTURE_BYTES:
        raise CaptureError('Cannot save more capture data: the combined files would exceed the 256 MiB download policy.')


def _write_capture_bytes(
    capture_directory: Path,
    filename: Path,
    content: bytes,
    *,
    deadline: float,
) -> None:
    """Budget-check and exclusively create one private, complete capture file."""
    check_capture_budget(capture_directory=capture_directory, deadline=deadline, additional_bytes=len(content))

    try:
        descriptor = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)

        with os.fdopen(descriptor, 'wb') as output_stream:
            output_stream.write(content)
    except OSError as error:
        raise _io_failure(f'save the new capture file at {_safe_path(filename)}', error) from error


def read_api_json(
    api_session: httpx.Client,
    *,
    raw_path: str,
    raw_query: str,
    response_file: Path,
    capture_directory: Path,
    deadline: float,
) -> Mapping[str, object]:
    """Read a bounded HTTP body and save its parsed object with two-space indentation."""
    check_capture_budget(capture_directory=capture_directory, deadline=deadline)
    request_deadline = min(deadline, monotonic() + REQUEST_SECONDS)
    target = raw_path + ('?' + raw_query if raw_query else '')

    try:
        with (
            _request_window(request_deadline),
            api_session.stream(
                'GET',
                target,
                timeout=_remaining(request_deadline),
                extensions={'capture_deadline': request_deadline},
            ) as response,
        ):
            if not (response.status_code == 200):
                raise CaptureError(f'Cannot read {raw_path}: the API returned HTTP {response.status_code}; check the deployment, credential and resource access.')

            if not (response.headers.get('content-encoding', 'identity').lower() == 'identity'):
                raise CaptureError(f'Cannot preserve {raw_path}: the API returned an encoded body despite Accept-Encoding: identity.')

            content = bytearray()

            for chunk in response.iter_raw(chunk_size=65536):
                _remaining(request_deadline)

                if (len(content) + len(chunk)) > MAX_RESPONSE_BYTES:
                    raise CaptureError(f'Cannot save {raw_path}: the response exceeds the 8 MiB download limit.')

                content.extend(chunk)

            _remaining(request_deadline)
    except httpx.HTTPError as error:
        raise CaptureError(
            f'Cannot read {raw_path}: the HTTPS exchange failed; check connectivity and TLS trust.'
        ) from error

    document = _json_object(bytes(content), operation=f'decode {raw_path}')
    formatted = _indented_json(document, operation=f'format {raw_path}')
    _write_capture_bytes(capture_directory, response_file, formatted, deadline=deadline)

    return document


def read_job_input(
    api_session: httpx.Client,
    *,
    job_ref: str,
    capture_directory: Path,
    deadline: float,
) -> tuple[bytes, str, str]:
    """Return exact specification bytes and checked Project/AnalysisKind references."""

    document = read_api_json(
        api_session,
        raw_path=f'/v1/jobs/{job_ref}',
        raw_query='',
        response_file=capture_directory / 'api/job.json',
        capture_directory=capture_directory,
        deadline=deadline,
    )

    _schema(document, 'nmr.job.read.response.v1')

    match document:
        case {
            'specification': str(specification),
            'job': {
                'job_ref': str(received_ref),
                'project_ref': str(project_ref),
                'analysis_kind_ref': str(kind_ref),
                'specification_fingerprint': str(fingerprint),
            },
        }:
            if not (_reference('job_ref', received_ref) == job_ref):
                raise CaptureError('Cannot save the Job input: the response belongs to a different Job.')

            _reference('specification_fingerprint', fingerprint)

            try:
                input_bytes = specification.encode('utf-8')
            except UnicodeError as error:
                raise CaptureError(
                    'Cannot save the Job input: its specification is not representable as UTF-8.'
                ) from error

            if not (('sha256:' + sha256(input_bytes).hexdigest()) == fingerprint):
                raise CaptureError('Cannot save the Job input: its SHA-256 differs from the API specification fingerprint.')

            return (input_bytes, _reference('project_ref', project_ref), _reference('analysis_kind_ref', kind_ref))
        case _:
            raise CaptureError('Cannot read the Job: its specification or required nested Job metadata is missing or has wrong types.')


def list_analysis_results(
    api_session: httpx.Client,
    *,
    job_ref: str,
    capture_directory: Path,
    deadline: float,
) -> list[ResultMetadata]:
    """Traverse accepted results completely, retaining bounded typed metadata only."""
    results: list[ResultMetadata] = []
    seen_results: set[str] = set()
    seen_cursors: set[str] = set()
    cursor: str | None = None

    for page_number in range(1, MAX_PAGES + 1):
        query = [('limit', '100')]

        if cursor is not None:
            query.append(('cursor', cursor))

        document = read_api_json(
            api_session,
            raw_path=f'/v1/jobs/{job_ref}/analysis-results',
            raw_query=urlencode(query),
            response_file=capture_directory / f'api/results-page-{page_number:04d}.json',
            capture_directory=capture_directory,
            deadline=deadline,
        )

        _schema(document, 'nmr.job.analysis_result.list.response.v1')

        if not (document.get('job_ref') == job_ref):
            raise CaptureError('Cannot list analysis results: the response belongs to a different Job.')

        for item in _page_items(document, 'results'):
            metadata = _result_metadata(item)

            if metadata.analysis_result_ref in seen_results:
                raise CaptureError('Cannot finish listing results: the API repeated a result reference.')

            if len(results) >= MAX_RESULTS:
                raise CaptureError('Cannot finish listing results: the Job exceeds the 10000-result download policy.')

            seen_results.add(metadata.analysis_result_ref)
            results.append(metadata)

        cursor = _next_cursor(document, seen_cursors)

        if cursor is None:
            return results

        del document

    raise CaptureError('Cannot finish listing results: pagination exceeds the 1000-page download policy.')


def resolve_provider_names(
    api_session: httpx.Client,
    *,
    project_ref: str,
    analysis_kind_ref: str,
    provider_refs: Sequence[str],
    provider_names: Mapping[str, str],
    capture_directory: Path,
    deadline: float,
) -> dict[str, str]:
    """Resolve advertised names or explicit labels, validating every selected name."""
    required = set(provider_refs)

    if not (provider_names.keys() <= required):
        raise CaptureError('Cannot select provider names: an override refers to a provider without a result in this Job.')

    names = dict(provider_names)

    if required - names.keys():
        names.update(
            _provider_directory_names(
                api_session,
                project_ref=project_ref,
                analysis_kind_ref=analysis_kind_ref,
                needed_refs=required - names.keys(),
                capture_directory=capture_directory,
                deadline=deadline,
            )
        )

    missing = sorted(required - names.keys())

    if missing:
        raise CaptureError(
            f'Cannot name all result directories: {len(missing)} providers are absent '
            f'from the current directory (first references: {", ".join(missing[:2])}); '
            f'supply --provider-name PROVIDER_REF=NAME for the missing providers.'
        )

    try:
        component_limit = os.pathconf(capture_directory, 'PC_NAME_MAX')
    except OSError as error:
        raise _io_failure('read the output filesystem name limit', error) from error

    seen_names: set[str] = set()

    for (provider_ref, name) in names.items():
        try:
            encoded_name = os.fsencode(name)
        except UnicodeError as error:
            raise CaptureError(
                f'Cannot name the directory for {provider_ref}: the name cannot be encoded by this filesystem; supply --provider-name.'
            ) from error

        if not (
            (name) and
            (name not in ('.', '..')) and
            ('/' not in name) and
            ('\\' not in name) and
            not any(
                unicodedata.category(character).startswith('C')
                for character in name
            ) and
            (len(encoded_name) <= component_limit)
        ):
            raise CaptureError(f'Cannot name the directory for {provider_ref}: require one filesystem component without control characters; supply --provider-name.')

        comparison_name = unicodedata.normalize('NFC', name).casefold()

        if comparison_name in seen_names:
            raise CaptureError('Cannot name provider directories: chosen names collide after Unicode/case comparison; supply distinct --provider-name assignments.')

        seen_names.add(comparison_name)

    return names


def _provider_directory_names(
    api_session: httpx.Client,
    *,
    project_ref: str,
    analysis_kind_ref: str,
    needed_refs: set[str],
    capture_directory: Path,
    deadline: float,
) -> dict[str, str]:
    """Traverse the scoped live directory, retaining only needed advertisements."""
    names: dict[str, str] = {}
    cursor: str | None = None
    seen_cursors: set[str] = set()
    seen_providers: set[str] = set()

    for page_number in range(1, MAX_PAGES + 1):
        query = [('project_ref', project_ref), ('analysis_kind_ref', analysis_kind_ref), ('limit', '100')]

        if cursor is not None:
            query.append(('cursor', cursor))

        document = read_api_json(
            api_session,
            raw_path='/v1/providers',
            raw_query=urlencode(query),
            response_file=capture_directory / f'api/providers-page-{page_number:04d}.json',
            capture_directory=capture_directory,
            deadline=deadline,
        )

        _schema(document, 'nmr.analysis_provider.list.response.v1')

        for item in _page_items(document, 'providers'):
            match item:
                case {'provider_ref': str(provider_ref), 'display_name': str(display_name)}:
                    _reference('provider_ref', provider_ref)
                case _:
                    raise CaptureError('Cannot read the provider directory: provider_ref and display_name must be strings.')

            if provider_ref in seen_providers:
                raise CaptureError('Cannot finish provider lookup: the directory repeated a provider reference.')

            seen_providers.add(provider_ref)

            if provider_ref in needed_refs:
                names[provider_ref] = display_name

        cursor = _next_cursor(document, seen_cursors)

        if cursor is None:
            return names

        del document

    raise CaptureError('Cannot finish provider lookup: pagination exceeds the 1000-page download policy.')


def read_analysis_result(
    api_session: httpx.Client,
    *,
    job_ref: str,
    result_metadata: ResultMetadata,
    capture_directory: Path,
    deadline: float,
) -> bytes:
    """Reconcile a result against every listed fact and return its original bytes."""

    document = read_api_json(
        api_session,
        raw_path=f'/v1/jobs/{job_ref}/analysis-results/{result_metadata.analysis_result_ref}',
        raw_query='',
        response_file=capture_directory / f'api/result-{result_metadata.result_id}.json',
        capture_directory=capture_directory,
        deadline=deadline,
    )

    _schema(document, 'nmr.job.analysis_result.read.response.v1')

    if not (
        (document.get('job_ref') == job_ref) and
        (_result_metadata(document) == result_metadata) and
        isinstance(document.get('canonical_result_base64'), str)
    ):
        raise CaptureError('Cannot save an analysis result: its Job identity or listed provenance differs from the read response.')

    result_bytes = _base64_bytes(
        cast('str', document['canonical_result_base64']),
        operation='decode the analysis result',
    )

    if not (
        (len(result_bytes) == result_metadata.result_byte_length) and
        (('sha256:' + sha256(result_bytes).hexdigest()) == result_metadata.result_fingerprint)
    ):
        raise CaptureError('Cannot save an analysis result: its decoded length or SHA-256 differs from the listed metadata.')

    return result_bytes


@contextmanager
def _new_capture_directory(*, output_directory: Path, job_ref: str) -> Iterator[Path]:
    """Reserve a private directory, cleaning failed work only before completion."""
    capture_directory = output_directory / job_ref

    try:
        output_directory.mkdir(parents=True, exist_ok=True)
        capture_directory.mkdir(mode=0o700)
    except FileExistsError as error:
        raise CaptureError(
            f'Cannot create the capture at {_safe_path(capture_directory)}: the destination already exists and was preserved; choose another --output parent.'
        ) from error
    except OSError as error:
        raise _io_failure(f'reserve a new capture directory at {_safe_path(capture_directory)}', error) from error

    try:
        yield capture_directory
    except BaseException as error:
        failure: BaseException = (
            _io_failure('save the capture files or completion marker', error) if isinstance(error, OSError) else error
        )

        _cleanup_failed_capture(capture_directory, failure)

        if failure is not error:
            raise failure from error

        raise


def _cleanup_failed_capture(capture_directory: Path, failure: BaseException) -> None:
    """Keep the filesystem completion marker authoritative across interruptions."""

    # A link can succeed immediately before Python receives an interruption.
    try:
        (capture_directory / 'source.json').lstat()
    except FileNotFoundError:
        pass
    except OSError as probe_error:
        failure.add_note(
            f'Completion could not be checked (errno={probe_error.errno}); '
            f'the capture was preserved at {_safe_path(capture_directory)}.'
        )

        return
    else:
        failure.add_note(
            f'The completion marker exists; the completed capture was preserved at {_safe_path(capture_directory)}.'
        )

        return

    try:
        shutil.rmtree(capture_directory)
    except OSError as cleanup_error:
        failure.add_note(
            f'Cleanup also failed (errno={cleanup_error.errno}); an incomplete capture may remain at {_safe_path(capture_directory)}.'
        )
    else:
        failure.add_note('The new incomplete capture was removed; its output parent may remain.')


def capture_job(
    api_session: httpx.Client,
    *,
    job_ref: str,
    output_directory: Path,
    provider_names: Mapping[str, str],
    deadline: float,
) -> Path:
    """Verify original result bytes, save indented JSON, then publish source.json."""
    _reference('job_ref', job_ref)
    _remaining(deadline)
    started_at = datetime.now(UTC).isoformat()

    with _new_capture_directory(output_directory=output_directory, job_ref=job_ref) as capture_directory:
        (capture_directory / 'api').mkdir(mode=0o700)
        (capture_directory / 'results').mkdir(mode=0o700)

        (input_bytes, project_ref, analysis_kind_ref) = read_job_input(
            api_session,
            job_ref=job_ref,
            capture_directory=capture_directory,
            deadline=deadline,
        )

        _write_capture_bytes(capture_directory, capture_directory / 'input.txt', input_bytes, deadline=deadline)

        results = list_analysis_results(
            api_session,
            job_ref=job_ref,
            capture_directory=capture_directory,
            deadline=deadline,
        )

        names = resolve_provider_names(
            api_session,
            project_ref=project_ref,
            analysis_kind_ref=analysis_kind_ref,
            provider_refs=sorted({
                result.provider_ref
                for result in results
            }),
            provider_names=provider_names,
            capture_directory=capture_directory,
            deadline=deadline,
        )

        for result in results:
            provider_directory = capture_directory / 'results' / names[result.provider_ref]

            provider_directory.mkdir(mode=0o700, exist_ok=True)

            result_bytes = read_analysis_result(
                api_session,
                job_ref=job_ref,
                result_metadata=result,
                capture_directory=capture_directory,
                deadline=deadline,
            )

            result_document = _json_value(result_bytes, operation='decode an analysis result')
            formatted_result = _indented_json(result_document, operation='format an analysis result')
            _write_capture_bytes(
                capture_directory,
                provider_directory / f'{result.result_id}.json',
                formatted_result,
                deadline=deadline,
            )

            del result_bytes, result_document, formatted_result

        source = {
            'state': 'complete',
            'origin': str(api_session.base_url).rstrip('/'),
            'job_ref': job_ref,
            'started_at_utc': started_at,
            'finished_at_utc': datetime.now(UTC).isoformat(),
            'result_count': len(results),
            'scope': 'Results observed during independent paginated reads; not a database snapshot.',
            'providers': {
                reference: {
                    'directory': name,
                    'name_source': 'caller' if reference in provider_names else 'advertisement',
                }
                for (reference, name) in sorted(names.items())
            },
            'results': [
                asdict(result)
                for result in results
            ],
        }

        source_bytes = _indented_json(source, operation='format the capture completion record')

        # Reserve both directory entries while pending and completion names coexist.
        check_capture_budget(
            capture_directory=capture_directory,
            deadline=deadline,
            additional_bytes=2 * len(source_bytes)
        )

        pending = capture_directory / '.source.pending'

        _write_capture_bytes(capture_directory, pending, source_bytes, deadline=deadline)
        os.link(pending, capture_directory / 'source.json')

        try:
            pending.unlink()
        except OSError as error:
            sys.stderr.write(
                f'Warning: capture is complete at {_safe_path(capture_directory)}, but its pending metadata link could not be removed (errno={error.errno}).\n'
            )

    return capture_directory


def main(argv: Sequence[str] | None = None) -> int:
    """Run one capture; only a completed directory goes to stdout."""
    previous_umask = os.umask(0o077)

    try:
        options = parse_arguments(argv)

        credential = select_user_credential(
            api_directory=options.api_directory,
            credential_file=options.credential_file,
        )

        deadline = monotonic() + CAPTURE_SECONDS

        with open_api_session(
            api_origin=options.api_origin,
            api_directory=options.api_directory,
            credential_file=credential,
            ca_file=options.ca_file,
            deadline=deadline,
        ) as api_session:
            destination = capture_job(
                api_session,
                job_ref=options.job_ref,
                output_directory=options.output_directory,
                provider_names=options.provider_names,
                deadline=deadline,
            )
    except CaptureError as error:
        sys.stderr.write(f'{error}\n')

        for note in getattr(error, '__notes__', ()):
            sys.stderr.write(f'{note}\n')

        return 1
    finally:
        os.umask(previous_umask)

    sys.stdout.write(f'{destination}\n')

    return 0


if __name__ == '__main__':
    raise SystemExit(main())
