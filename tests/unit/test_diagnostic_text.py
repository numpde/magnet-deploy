"""Check credential exclusion and readable evidence at bounded diagnostic sinks."""

import json
import unittest

from magnet_provider.diagnostic_text import core_failure_diagnostic, diagnostic_text, exception_diagnostic


class DiagnosticTextTests(unittest.TestCase):
    def test_remote_execution_failure_survives_controller_projection_privately(self):
        from magnet_provider.runner_session import RunnerExecutionFailed
        from provider_core.controller import ControllerFailed
        from provider_core.execution import ExecutionFailed

        key = "fixture-unlabelled-runner-secret"
        diagnostic = "Predicted value is not finite. " + key + "\x1b" + " details" * 100
        original = RunnerExecutionFailed(diagnostic)
        execution = ExecutionFailed(cause=original, outcome=None, api_failure=None,
                                    cleanup_failures=(), attempt=None)
        failure = ControllerFailed(execution, ())
        self.assertIs(original, failure.cause.cause)
        self.assertIs(diagnostic, original.diagnostic)
        self.assertIsNone(original.__cause__)
        self.assertNotIn(diagnostic, str(original))
        for maximum in (512, 4096):
            with self.subTest(maximum=maximum):
                rendered = core_failure_diagnostic(failure, secrets=(key,), maximum_chars=maximum)
                self.assertIn("RunnerExecutionFailed", rendered)
                self.assertNotIn(key, rendered)
                self.assertNotIn("\x1b", rendered)
                self.assertLessEqual(len(rendered), maximum)
                if maximum == 4096:
                    self.assertIn("Predicted value is not finite", rendered)
                    self.assertIn("[redacted]", rendered)

    def test_chat_failure_shows_status_without_private_service_text(self):
        from provider_core.chat_errors import ChatFailed
        from provider_core.transport import HttpResponse

        failure = ChatFailed(
            'http_status', 'private input', response=HttpResponse(429, (), b'private body'),
            endpoint_error={'message': 'private model response'},
        )
        rendered = core_failure_diagnostic(failure)
        self.assertIn('http_status', rendered)
        self.assertIn('429', rendered)
        self.assertNotIn('private', rendered)
        deadline = core_failure_diagnostic(ChatFailed('model_deadline', 'private deadline'))
        self.assertIn('model_deadline', deadline)
        self.assertNotIn('private deadline', deadline)

    def test_core_request_metadata_redacts_known_endpoint_keys_before_graph_bounds(self):
        from provider_core.transport import ExchangeFailed, HttpResponseHead

        key = "fixture-unlabelled-chat-key-suffix"
        failure = ExchangeFailed(
            "Cannot finish HTTPS exchange.",
            primary=PermissionError(13, "private-input", "/private/path"),
            response_head=HttpResponseHead(503, ((b"x-request-id", key.encode("ascii")),)),
        )
        for maximum in (512, 4096):
            with self.subTest(maximum=maximum):
                rendered = core_failure_diagnostic(failure, secrets=(key,), maximum_chars=maximum)
                self.assertNotIn("fixture-unlabelled", rendered)
                self.assertNotIn("private-input", rendered)
                self.assertNotIn("/private/path", rendered)
                self.assertIn("[redacted]", rendered)
                self.assertLessEqual(len(rendered), maximum)

    def test_message_free_mode_preserves_locations_and_causes_without_values(self):
        """Startup lacks a complete secret set, so even innocent-looking text is omitted."""

        class HostileError(RuntimeError):
            def __str__(self):
                raise AssertionError("must not render private exception values")

        try:
            try:
                raise ValueError("unlabelled-private-input")
            except ValueError as cause:
                raise HostileError("api_key=private-key") from cause
        except HostileError as error:
            rendered = exception_diagnostic(error, include_messages=False)
            error.__cause__.__cause__ = error
            cyclic = exception_diagnostic(error, include_messages=False, maximum_chars=512)
        self.assertIn("HostileError at ", rendered)
        self.assertIn("caused by ValueError at ", rendered)
        self.assertIn("test_message_free_mode", rendered)
        self.assertNotIn("private", rendered)
        self.assertNotIn("api_key", rendered)
        self.assertNotIn(__file__, rendered)
        self.assertIn("cyclic", cyclic)
        self.assertLessEqual(len(cyclic), 512)

    def test_credentials_are_removed_before_display_truncation(self):
        key = "fixture-key-with-a-long-secret-suffix"
        rendered = diagnostic_text("Cause: " + key + " details " * 20, secrets=(key,), maximum_chars=48)
        self.assertIn("Cause: [redacted]", rendered)
        self.assertIn("[truncated]", rendered)
        self.assertNotIn("fixture-key", rendered)

    def test_known_secret_json_and_repr_spellings_are_redacted_before_bounds(self):
        key = 'fixture-secret-"quoted"\\path-☃'
        arguments = json.dumps({"value": {"echo": key}})
        examples = {
            "plain": key,
            "repr": repr(key),
            "JSON string": json.dumps(key),
            "tool arguments": arguments,
            "assistant containing JSON arguments": json.dumps({"function": {"arguments": arguments}}),
        }
        for seam, text in examples.items():
            with self.subTest(seam=seam):
                rendered = diagnostic_text("Reason: " + text + " details" * 20,
                                           secrets=(key,), maximum_chars=100)
                self.assertIn("Reason:", rendered)
                self.assertIn("[redacted]", rendered)
                self.assertNotIn("fixture-secret", rendered)
                self.assertIn("[truncated]", rendered)

    def test_obvious_credentials_survive_neither_structured_nor_freeform_text(self):
        for value in (
            'Reason remains; {"api_key": "fixture-private-value"}',
            r'Reason remains; {"password": "prefix\"fixture-private-value"}',
            r'Reason remains; {"password": "prefix\"fixture-private-value',
            'Reason remains; {"authorization": "Basic fixture-private-value"}',
            'Reason remains; Bearer fixture-private-value',
            'Reason remains; password="fixture-private-value"',
            'Reason remains; https://user:fixture-private-value@example.test/path',
            'Reason remains; https://example.test/?X-Amz-Signature=fixture-private-value',
            'Reason remains; https://example.test/?sig=fixture-private-value',
            'Reason remains; Cookie: session=fixture-private-value; other=fixture-private-value',
            'Reason remains; -----BEGIN PRIVATE KEY-----\nfixture-private-value\n-----END PRIVATE KEY-----',
        ):
            with self.subTest(value=value):
                rendered = diagnostic_text(value)
                self.assertIn("Reason remains", rendered)
                self.assertIn("redacted", rendered)
                self.assertNotIn("fixture-private-value", rendered)

    def test_controls_and_surrogates_remain_literal_text(self):
        rendered = diagnostic_text("Constraint\x1b[31m\n\0\ud800 failed")
        self.assertIn("Constraint", rendered)
        self.assertIn("failed", rendered)
        self.assertNotIn("\x1b", rendered)
        self.assertNotIn("\n", rendered)
        self.assertNotIn("\0", rendered)
        rendered.encode("utf-8", errors="strict")

    def test_cause_and_context_are_distinct_and_cycles_cannot_hang(self):
        cause = ValueError("field count was 3")
        error = RuntimeError("operation stopped")
        error.__cause__ = cause
        self.assertIn("caused by ValueError: field count was 3", exception_diagnostic(error))
        error.__cause__ = None
        error.__suppress_context__ = False
        error.__context__ = cause
        self.assertIn("while handling ValueError: field count was 3", exception_diagnostic(error))
        cause.__cause__ = error
        self.assertIn("cyclic", exception_diagnostic(error))

    def test_message_free_groups_keep_independent_causes_without_private_values(self):
        class HostileError(RuntimeError):
            def __str__(self):
                raise AssertionError("Private exception text must not be rendered")

        native = ConnectionResetError("unlabelled-private-input")
        observer = HostileError("api_key=private-key")
        group = ExceptionGroup("private-group-text", (native, observer))
        native.__cause__ = group
        rendered = exception_diagnostic(group, include_messages=False, maximum_chars=2048)
        self.assertIn("ConnectionResetError", rendered)
        self.assertIn("HostileError", rendered)
        self.assertIn("cyclic", rendered)
        self.assertNotIn("private", rendered)
        self.assertNotIn("api_key", rendered)
        self.assertNotIn(__file__, rendered)
        wide = ExceptionGroup("private-wide-group", [ValueError("private-value") for _ in range(64)])
        bounded = exception_diagnostic(wide, include_messages=False, maximum_chars=4096)
        self.assertLessEqual(bounded.count("ValueError"), 15)
        self.assertIn("truncated", bounded)
        self.assertNotIn("private", bounded)
        self.assertLessEqual(len(bounded), 4096)

    def test_group_messages_use_the_existing_redaction_and_display_bound(self):
        key = "fixture-unlabelled-private-key"
        group = ExceptionGroup("native transport and observer failed", (ValueError(key), OSError("api_key=" + key)))
        rendered = exception_diagnostic(group, secrets=(key,), maximum_chars=256)
        self.assertIn("ValueError", rendered)
        self.assertIn("OSError", rendered)
        self.assertIn("[redacted]", rendered)
        self.assertNotIn(key, rendered)
        self.assertLessEqual(len(rendered), 256)
