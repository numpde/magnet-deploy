"""Offline proofs for verbatim input, formatted JSON and capture failure effects."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import redirect_stderr, redirect_stdout
import errno
from hashlib import sha256
import importlib.util
import io
import json
from pathlib import Path
import signal
import sys
import tempfile
from time import monotonic, sleep
import unittest
from unittest.mock import patch

import httpx


SCRIPT = Path('/reviewed-root/scripts/fetch-nmr-job.py')
JOB = 'job:example'
PROJECT = 'project:example'
KIND = 'mol_from_1h_13c_peaks'
PROVIDER = 'provider:magnet'
ORIGIN = 'https://nmr.example'
INPUT = '  Vanillin — café\r\n\t1H: 9.461, 1, s\n\n'
RESULT = b'{ "number":1.2300, "unicode":"\\u00e9" }\r\n'


def encoded(document: object) -> bytes:
    """Produce deliberately noncanonical HTTP JSON bodies to test exact retention."""
    return json.dumps(document, ensure_ascii=True, indent=3).encode('utf-8')


def fingerprint(content: bytes) -> str:
    return 'sha256:' + sha256(content).hexdigest()


def credential_document() -> dict[str, str]:
    """Describe a synthetic shape-valid artifact without a usable signing key."""
    return {
        'schema_id': 'nmr.user.private_signing_credential.v1', 'profile': 'dev-local',
        'principal_ref': 'principal:user:demo', 'credential_ref': 'credential:user:demo:initial',
        'algorithm': 'ed25519', 'public_key_spki_der_b64': base64.b64encode(b'public').decode(),
        'private_key_pkcs8_pem': 'PRIVATE CREDENTIAL SENTINEL',
    }


class FetchJobTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        specification = importlib.util.spec_from_file_location('fetch_job_under_test', SCRIPT)
        assert specification is not None and specification.loader is not None
        cls.capture = importlib.util.module_from_spec(specification)
        sys.modules[specification.name] = cls.capture
        specification.loader.exec_module(cls.capture)

    def job_body(self) -> bytes:
        return encoded({
            'schema_id': 'nmr.job.read.response.v1',
            'job': {
                'job_ref': JOB, 'project_ref': PROJECT, 'analysis_kind_ref': KIND,
                'specification_fingerprint': fingerprint(INPUT.encode()),
            },
            'specification': INPUT,
        })

    def result_pair(self, seed: str = 'a', provider: str = PROVIDER) -> tuple[dict[str, object], dict[str, object]]:
        metadata = {
            'analysis_result_ref': 'analysis_result:sha256:' + seed * 64,
            'execution_attempt_ref': 'execution_attempt:sha256:' + 'b' * 64,
            'created_at': '2026-12-07T00:00:00Z', 'provider_ref': provider,
            'result_schema_id': 'example.v1', 'result_byte_length': len(RESULT),
            'result_fingerprint': fingerprint(RESULT),
        }
        document = dict(
            metadata, job_ref=JOB, schema_id='nmr.job.analysis_result.read.response.v1',
            canonical_result_base64=base64.b64encode(RESULT).decode(),
        )
        return metadata, document

    def page(self, items: list[dict[str, object]], cursor: str | None = None) -> bytes:
        return encoded({
            'schema_id': 'nmr.job.analysis_result.list.response.v1',
            'job_ref': JOB, 'results': items, 'next_cursor': cursor,
        })

    def providers(self, entries: list[tuple[str, str]]) -> bytes:
        return encoded({
            'schema_id': 'nmr.analysis_provider.list.response.v1',
            'providers': [{'provider_ref': reference, 'display_name': name} for reference, name in entries],
            'next_cursor': None,
        })

    def client(self, replies: list[bytes | tuple[int, bytes]], requests: list[httpx.Request]) -> httpx.Client:
        """Use the real stream/decoder/filesystem path with an in-process transport."""
        remaining = iter(replies)

        def respond(request: httpx.Request) -> httpx.Response:
            self.assertEqual('GET', request.method)
            requests.append(request)
            reply = next(remaining)
            status, body = reply if isinstance(reply, tuple) else (200, reply)
            return httpx.Response(status, stream=httpx.ByteStream(body), request=request)

        return httpx.Client(base_url=ORIGIN, transport=httpx.MockTransport(respond), trust_env=False)

    def run_capture(
        self, client: httpx.Client, output: Path, overrides: dict[str, str] | None = None,
    ) -> Path:
        return self.capture.capture_job(
            client, job_ref=JOB, output_directory=output,
            provider_names=overrides or {}, deadline=monotonic() + 10,
        )

    def test_indented_json_preserves_input_and_original_results_across_all_pages(self) -> None:
        first, first_read = self.result_pair()
        second, second_read = self.result_pair('c')
        requests: list[httpx.Request] = []
        raw_job = self.job_body()
        raw_result = encoded(first_read)
        replies = [
            raw_job, self.page([first], 'YQ'), self.page([second]),
            self.providers([(PROVIDER, 'Magnet-CHF')]), raw_result, encoded(second_read),
        ]
        with tempfile.TemporaryDirectory() as temporary, self.client(replies, requests) as client:
            destination = self.run_capture(client, Path(temporary))
            self.assertEqual(INPUT.encode(), (destination / 'input.txt').read_bytes())
            self.assertEqual(json.loads(raw_job), json.loads((destination / 'api/job.json').read_bytes()))
            envelope = json.loads((destination / ('api/result-' + 'a' * 64 + '.json')).read_bytes())
            self.assertEqual(json.loads(raw_result), envelope)
            self.assertEqual(RESULT, base64.b64decode(envelope['canonical_result_base64']))
            files = sorted((destination / 'results/Magnet-CHF').iterdir())
            self.assertEqual([seed * 64 + '.json' for seed in ('a', 'c')], [path.name for path in files])
            for path in files:
                self.assertEqual(json.loads(RESULT), json.loads(path.read_bytes()))
                self.assertEqual(0o600, path.stat().st_mode & 0o777)
            for path in destination.rglob('*.json'):
                expected = json.dumps(json.loads(path.read_bytes()), indent=2, ensure_ascii=False) + '\n'
                self.assertEqual(expected.encode('utf-8'), path.read_bytes())
            source = json.loads((destination / 'source.json').read_bytes())
            self.assertEqual('complete', source['state'])
            self.assertEqual(2, source['result_count'])
            self.assertEqual('advertisement', source['providers'][PROVIDER]['name_source'])
            self.assertFalse((destination / '.source.pending').exists())
            self.assertEqual([destination], list(Path(temporary).iterdir()))
        self.assertEqual(b'limit=100&cursor=YQ', requests[2].url.query)
        self.assertEqual(6, len(requests))

    def test_unformattable_result_removes_capture_and_keeps_payload_private(self) -> None:
        for content in (
            b'{"secret":"PRIVATE SENTINEL",',
            b'{"secret":"PRIVATE SENTINEL","n":1e999}',
            b'{"secret":"PRIVATE SENTINEL","text":"\\ud800"}',
        ):
            item, document = self.result_pair()
            item.update(result_byte_length=len(content), result_fingerprint=fingerprint(content))
            document.update(item, canonical_result_base64=base64.b64encode(content).decode())
            with self.subTest(content=content[-8:]), tempfile.TemporaryDirectory() as temporary:
                with self.client([self.job_body(), self.page([item]), encoded(document)], []) as client:
                    with self.assertRaises(self.capture.CaptureError) as raised:
                        self.run_capture(client, Path(temporary), {PROVIDER: 'Magnet'})
                self.assertIn('analysis result', str(raised.exception))
                self.assertNotIn('SENTINEL', str(raised.exception))
                self.assertEqual([], list(Path(temporary).iterdir()))

    def test_empty_results_and_existing_capture_preserved(self) -> None:
        requests: list[httpx.Request] = []
        with tempfile.TemporaryDirectory() as temporary, self.client([self.job_body(), self.page([])], requests) as client:
            destination = self.run_capture(client, Path(temporary))
            self.assertEqual([], list((destination / 'results').iterdir()))
            with self.assertRaisesRegex(self.capture.CaptureError, 'already exists'):
                self.run_capture(client, Path(temporary))
            self.assertEqual(INPUT.encode(), (destination / 'input.txt').read_bytes())
            self.assertEqual(2, len(requests))

    def test_integrity_or_provenance_failure_removes_new_capture(self) -> None:
        item, document = self.result_pair()
        for replacement in (
            dict(document, canonical_result_base64=base64.b64encode(b'changed').decode()),
            dict(document, provider_ref='provider:other'),
            dict(document, result_byte_length=True),
        ):
            with self.subTest(replacement=replacement.keys()), tempfile.TemporaryDirectory() as temporary:
                replies = [self.job_body(), self.page([item]), encoded(replacement)]
                with self.client(replies, []) as client:
                    with self.assertRaises(self.capture.CaptureError):
                        self.run_capture(client, Path(temporary), {PROVIDER: 'Magnet'})
                self.assertEqual([], list(Path(temporary).iterdir()))

    def test_late_http_failure_never_marks_a_partial_prefix_complete(self) -> None:
        requests: list[httpx.Request] = []
        replies = [self.job_body(), self.page([], 'YQ'), (403, b'PRIVATE RESPONSE SENTINEL')]
        with tempfile.TemporaryDirectory() as temporary, self.client(replies, requests) as client:
            with self.assertRaisesRegex(self.capture.CaptureError, 'HTTP 403'):
                self.run_capture(client, Path(temporary))
            self.assertEqual([], list(Path(temporary).iterdir()))
        self.assertEqual(3, len(requests))

    def test_invalid_or_repeated_cursor_fails_without_another_request(self) -> None:
        for cursor in ('A', 'AB', 'YQ=', 'x' * 4097, 'YQ'):
            replies = [self.job_body(), self.page([], 'YQ'), self.page([], cursor)]
            requests: list[httpx.Request] = []
            with self.subTest(cursor=cursor[:8]), tempfile.TemporaryDirectory() as temporary:
                with self.client(replies, requests) as client:
                    with self.assertRaisesRegex(self.capture.CaptureError, 'cursor'):
                        self.run_capture(client, Path(temporary))
                self.assertEqual([], list(Path(temporary).iterdir()))
                self.assertEqual(3, len(requests))

    def test_name_rules_also_apply_to_all_override_fast_path(self) -> None:
        item, _document = self.result_pair()
        for unsafe in ('../escape', '.', '', 'a\\b', 'bad\nname'):
            with self.subTest(name=ascii(unsafe)), tempfile.TemporaryDirectory() as temporary:
                requests: list[httpx.Request] = []
                with self.client([self.job_body(), self.page([item])], requests) as client:
                    with self.assertRaises(self.capture.CaptureError):
                        self.run_capture(client, Path(temporary), {PROVIDER: unsafe})
                self.assertEqual(2, len(requests))
                self.assertEqual([], list(Path(temporary).iterdir()))

    def test_colliding_names_from_distinct_providers_are_refused(self) -> None:
        first, _ = self.result_pair(provider='provider:first')
        second, _ = self.result_pair('c', 'provider:second')
        with tempfile.TemporaryDirectory() as temporary:
            with self.client([self.job_body(), self.page([first, second])], []) as client:
                with self.assertRaisesRegex(self.capture.CaptureError, 'collide'):
                    self.run_capture(client, Path(temporary), {'provider:first': 'Magnet', 'provider:second': 'MAGNET'})

    def test_missing_provider_diagnostic_is_bounded_and_actionable(self) -> None:
        references = ['provider:' + str(index).zfill(110) for index in range(100)]
        with tempfile.TemporaryDirectory() as temporary, self.client([self.providers([])], []) as client:
            (Path(temporary) / 'api').mkdir()
            with self.assertRaises(self.capture.CaptureError) as raised:
                self.capture.resolve_provider_names(
                    client, project_ref=PROJECT, analysis_kind_ref=KIND,
                    provider_refs=references, provider_names={},
                    capture_directory=Path(temporary), deadline=monotonic() + 5,
                )
            self.assertLess(len(str(raised.exception)), 512)
            self.assertIn('--provider-name', str(raised.exception))
            self.assertIn('100 providers', str(raised.exception))

    def test_credential_discovery_shape_permissions_and_private_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            credential = root / 'secrets/dev-local/users/demo/signing.private.json'
            credential.parent.mkdir(parents=True)
            credential.write_bytes(encoded(credential_document()))
            credential.chmod(0o600)
            self.assertEqual(credential, self.capture.select_user_credential(api_directory=root))
            second = root / 'secrets/run/users/demo/signing.private.json'
            second.parent.mkdir(parents=True)
            second.write_bytes(credential.read_bytes())
            second.chmod(0o600)
            with patch('sys.stdin.isatty', return_value=False), self.assertRaisesRegex(self.capture.CaptureError, '--credential'):
                self.capture.select_user_credential(api_directory=root)
            diagnostics = io.StringIO()
            with patch('sys.stdin.isatty', return_value=True), patch('builtins.input', return_value='2'), redirect_stderr(diagnostics):
                self.assertEqual(second, self.capture.select_user_credential(api_directory=root))
            self.assertNotIn('SENTINEL', diagnostics.getvalue())
            second.chmod(0o644)
            with self.assertRaises(self.capture.CaptureError):
                self.capture.select_user_credential(api_directory=root, credential_file=second)

    def test_credential_duplicate_keys_and_symlinks_are_refused(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            credential = root / 'credential.json'
            credential.write_bytes(b'{"private":"SECRET", "private":"SECRET"}')
            credential.chmod(0o600)
            with self.assertRaises(self.capture.CaptureError) as raised:
                self.capture.select_user_credential(api_directory=root, credential_file=credential)
            self.assertNotIn('SECRET', str(raised.exception))
            link = root / 'link.json'
            link.symlink_to(credential)
            with self.assertRaises(self.capture.CaptureError):
                self.capture.select_user_credential(api_directory=root, credential_file=link)

    def test_signer_preserves_raw_target_and_hides_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            signer = root / 'sign.py'
            signer.write_text(
                "import json, sys\nfrom pathlib import Path\n"
                "Path(__file__).with_suffix('.args').write_text(json.dumps(sys.argv[2:]))\n"
                "print('signature-input: sig1=(\"@method\");keyid=\"example\"')\n"
                "print('signature: sig1=:example:')\n",
            )
            request = httpx.Request(
                'GET', ORIGIN + '/v1/jobs/job:example?limit=100&cursor=YQ',
                extensions={'capture_deadline': monotonic() + 5},
            )
            self.capture.sign_api_request(
                request, api_origin=ORIGIN, signing_helper=signer,
                credential_file=root / 'credential.json', deadline=monotonic() + 5,
            )
            self.assertEqual(
                ['GET', 'nmr.example', '/v1/jobs/job:example', 'limit=100&cursor=YQ'],
                json.loads(signer.with_suffix('.args').read_text()),
            )
            self.assertIn('signature-input', request.headers)
            signer.write_text("import sys\nsys.stderr.write('PRIVATE SIGNER SENTINEL')\nsys.exit(1)\n")
            with self.assertRaises(self.capture.CaptureError) as raised:
                self.capture.sign_api_request(
                    request, api_origin=ORIGIN, signing_helper=signer,
                    credential_file=root / 'credential.json', deadline=monotonic() + 5,
                )
            self.assertNotIn('SENTINEL', str(raised.exception))

    def test_signer_overflow_is_bounded_and_child_is_reaped(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            signer = root / 'sign.py'
            signer.write_text("import sys, time\nsys.stdout.write('x' * 9000)\nsys.stdout.flush()\ntime.sleep(10)\n")
            request = httpx.Request('GET', ORIGIN + '/v1/jobs/' + JOB, extensions={'capture_deadline': monotonic() + 5})
            started = monotonic()
            with self.assertRaisesRegex(self.capture.CaptureError, 'output limit'):
                self.capture.sign_api_request(
                    request, api_origin=ORIGIN, signing_helper=signer,
                    credential_file=root / 'credential.json', deadline=monotonic() + 5,
                )
            self.assertLess(monotonic() - started, 2)

    def test_total_request_deadline_interrupts_a_trickle_stream_and_restores_timer(self) -> None:
        class SlowStream(httpx.SyncByteStream):
            closed = False

            def __iter__(self) -> Iterator[bytes]:
                for _ in range(100):
                    sleep(0.01)
                    yield b' '

            def close(self) -> None:
                self.closed = True

        stream = SlowStream()
        transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=stream, request=request))
        old_handler = signal.getsignal(signal.SIGALRM)
        with tempfile.TemporaryDirectory() as temporary, httpx.Client(base_url=ORIGIN, transport=transport) as client:
            with patch.object(self.capture, 'REQUEST_SECONDS', 0.05):
                with self.assertRaisesRegex(self.capture.CaptureError, 'total request deadline'):
                    self.capture.read_api_json(
                        client, raw_path='/v1/jobs/' + JOB, raw_query='',
                        response_file=Path(temporary) / 'response.json',
                        capture_directory=Path(temporary), deadline=monotonic() + 5,
                    )
            self.assertEqual([], list(Path(temporary).iterdir()))
        self.assertTrue(stream.closed)
        self.assertEqual(old_handler, signal.getsignal(signal.SIGALRM))
        self.assertEqual(0, signal.getitimer(signal.ITIMER_REAL)[0])

    def test_interrupt_immediately_after_completion_link_preserves_capture(self) -> None:
        real_link = self.capture.os.link

        def link_then_interrupt(source: Path, destination: Path) -> None:
            real_link(source, destination)
            raise KeyboardInterrupt

        with tempfile.TemporaryDirectory() as temporary, self.client([self.job_body(), self.page([])], []) as client:
            with patch.object(self.capture.os, 'link', side_effect=link_then_interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    self.run_capture(client, Path(temporary))
            destination = Path(temporary) / JOB
            self.assertEqual('complete', json.loads((destination / 'source.json').read_bytes())['state'])
            self.assertEqual(INPUT.encode(), (destination / 'input.txt').read_bytes())

    def test_rendered_cli_failure_preserves_primary_and_cleanup_facts_without_private_body(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            credential = root / 'credential.json'
            credential.write_bytes(encoded(credential_document()))
            credential.chmod(0o600)
            output, diagnostics = io.StringIO(), io.StringIO()
            client = self.client([(403, b'PRIVATE RESPONSE SENTINEL')], [])
            with patch.object(self.capture, 'open_api_session', return_value=client), \
                    patch.object(self.capture.shutil, 'rmtree', side_effect=OSError(errno.EACCES, 'PRIVATE CLEANUP SENTINEL')), \
                    redirect_stdout(output), redirect_stderr(diagnostics):
                status = self.capture.main([
                    '--origin', ORIGIN, '--job-ref', JOB,
                    '--credential', str(credential), '--output', str(root / 'capture'),
                ])
            self.assertEqual(1, status)
            self.assertEqual('', output.getvalue())
            self.assertIn('HTTP 403', diagnostics.getvalue())
            self.assertIn('Cleanup also failed', diagnostics.getvalue())
            self.assertIn('incomplete capture may remain', diagnostics.getvalue())
            self.assertNotIn('SENTINEL', diagnostics.getvalue())

    def test_response_budget_failure_is_local_and_leaves_no_capture(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, self.client([self.job_body()], []) as client:
            with patch.object(self.capture, 'MAX_RESPONSE_BYTES', 10):
                with self.assertRaisesRegex(self.capture.CaptureError, '8 MiB'):
                    self.run_capture(client, Path(temporary))
            self.assertEqual([], list(Path(temporary).iterdir()))

    def test_file_write_failure_names_the_destination_without_private_cause(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            destination = root / 'input.txt'
            with patch.object(self.capture.os, 'open', side_effect=PermissionError(errno.EACCES, 'PRIVATE OS SENTINEL')):
                with self.assertRaises(self.capture.CaptureError) as raised:
                    self.capture._write_capture_bytes(
                        root, destination, b'PRIVATE INPUT SENTINEL', deadline=monotonic() + 5,
                    )
            self.assertIn(str(destination), str(raised.exception))
            self.assertIn('errno=13', str(raised.exception))
            self.assertNotIn('SENTINEL', str(raised.exception))


if __name__ == '__main__':
    unittest.main()
