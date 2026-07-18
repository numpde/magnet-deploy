from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from magnet_provider.interpreter import InterpreterTransportError
from magnet_provider.openai_chat_interpreter import (
    load_openai_chat_endpoints,
)


class OpenAIChatInterpreterTests(unittest.IsolatedAsyncioTestCase):
    async def test_ordered_configs_make_standard_chat_completion_calls(self) -> None:
        requests: list[httpx.Request] = []

        async def handle(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json=_completion(
                    "submit_interpretation",
                    {"value": {"answer": 1}},
                ),
            )

        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            _write_config(
                directory / "20-local.toml",
                configuration_id="local",
                base_url="http://127.0.0.1:8000/v1/",
                api_key="local-secret",
                model="local-model",
            )
            _write_config(
                directory / "10-remote.toml",
                configuration_id="remote",
                base_url="https://models.example/v1",
                api_key="remote-secret",
                model="remote-model",
                reasoning_effort="none",
            )
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handle)
            ) as client:
                endpoints = load_openai_chat_endpoints(
                    directory,
                    http_client=client,
                    turn_timeout_seconds=10,
                )
                turn = await endpoints[0].call(
                    [
                        {"role": "system", "content": "generic"},
                        {"role": "user", "content": "runner"},
                        {"role": "user", "content": "source"},
                    ]
                )
                await endpoints[1].call(
                    [{"role": "system", "content": "generic"}]
                )

        self.assertEqual(
            [endpoint.configuration_id for endpoint in endpoints],
            ["remote", "local"],
        )
        self.assertEqual(endpoints[0].model, "remote-model")
        self.assertEqual(
            str(requests[0].url),
            "https://models.example/v1/chat/completions",
        )
        self.assertEqual(
            requests[0].headers["authorization"],
            "Bearer remote-secret",
        )
        body = json.loads(requests[0].content)
        self.assertEqual(body["model"], "remote-model")
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertTrue(
            all(value is None for value in requests[0].extensions["timeout"].values())
        )
        self.assertEqual(body["tool_choice"], "required")
        self.assertEqual(
            [tool["function"]["name"] for tool in body["tools"]],
            ["submit_interpretation", "report_input_problem"],
        )
        self.assertEqual(
            [message["role"] for message in body["messages"]],
            ["system", "user", "user"],
        )
        self.assertNotIn("reasoning_effort", json.loads(requests[1].content))
        self.assertEqual(turn.invocation.name, "submit_interpretation")
        self.assertEqual(turn.invocation.arguments, {"value": {"answer": 1}})
        self.assertNotIn("remote-secret", repr(endpoints))

    async def test_invalid_arguments_keep_repairable_assistant_turn(self) -> None:
        message = _completion_message(
            "submit_interpretation",
            "not JSON",
            call_id="broken-call",
        )

        async def handle(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"choices": [{"message": message}]})

        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            _write_config(directory / "10-only.toml")
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handle)
            ) as client:
                endpoint = load_openai_chat_endpoints(
                    directory,
                    http_client=client,
                    turn_timeout_seconds=10,
                )[0]
                turn = await endpoint.call(
                    [{"role": "system", "content": "generic"}]
                )

        self.assertIsNone(turn.invocation)
        self.assertEqual(turn.tool_call_ids, ("broken-call",))
        self.assertEqual(turn.assistant_message, message)

    async def test_retries_operational_failures_at_most_once(self) -> None:
        ambiguous_401 = {
            "error": {
                "type": "invalid_request_error",
                "code": None,
                "param": None,
                "message": "private",
            }
        }
        cases = (
            (
                "intermittent 401 recovers",
                (
                    (401, ambiguous_401),
                    (200, _completion("submit_interpretation", {"value": 7})),
                ),
                None,
            ),
            (
                "connection failure recovers",
                (None, (200, _completion("submit_interpretation", {"value": 7}))),
                None,
            ),
            (
                "persistent 401 is bounded",
                ((401, ambiguous_401),) * 2,
                "http_401",
            ),
            (
                "repeated server failure is bounded",
                ((503, {"error": {"message": "private"}}),) * 2,
                "http_503",
            ),
            (
                "bad request fails immediately",
                ((400, {"error": {"message": "private"}}),),
                "http_400",
            ),
        )

        for name, responses, expected_reason in cases:
            with self.subTest(name):
                requests = 0

                async def handle(_request: httpx.Request) -> httpx.Response:
                    nonlocal requests
                    response = responses[requests]
                    requests += 1
                    if response is None:
                        raise httpx.ConnectError("private", request=_request)
                    status, document = response
                    return httpx.Response(status, json=document)

                with tempfile.TemporaryDirectory() as temporary_directory:
                    directory = Path(temporary_directory)
                    _write_config(directory / "10-only.toml")
                    async with httpx.AsyncClient(
                        transport=httpx.MockTransport(handle)
                    ) as client:
                        endpoint = load_openai_chat_endpoints(
                            directory,
                            http_client=client,
                            turn_timeout_seconds=10,
                        )[0]
                        with patch(
                            "magnet_provider.openai_chat_interpreter.asyncio.sleep",
                            new=AsyncMock(),
                        ) as sleep:
                            if expected_reason is None:
                                turn = await endpoint.call(
                                    [{"role": "system", "content": "generic"}]
                                )
                                self.assertEqual(
                                    turn.invocation.arguments,
                                    {"value": 7},
                                )
                            else:
                                with self.assertRaises(
                                    InterpreterTransportError
                                ) as raised:
                                    await endpoint.call(
                                        [{"role": "system", "content": "generic"}]
                                    )
                                self.assertEqual(
                                    raised.exception.reason,
                                    expected_reason,
                                )
                                self.assertNotIn("private", str(raised.exception))

                self.assertEqual(requests, len(responses))
                self.assertEqual(sleep.await_count, len(responses) - 1)

    async def test_rejects_unknown_reasoning_effort(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            _write_config(
                directory / "10-only.toml",
                reasoning_effort="turbo",
            )
            async with httpx.AsyncClient() as client:
                with self.assertRaisesRegex(
                    ValueError,
                    "invalid interpreter reasoning effort",
                ):
                    load_openai_chat_endpoints(
                        directory,
                        http_client=client,
                        turn_timeout_seconds=10,
                    )

    async def test_rejects_unusable_base_urls_while_loading_config(self) -> None:
        for base_url in (
            " https://models.example/v1",
            "https://models.example/v1\t",
            "https://models.exa\tmple/v1",
            "https://models.exa mple/v1",
            "https://models.example:bad/v1",
            "https://models.example:0/v1",
            "https://models.example:65536/v1",
            "https://models.exa\u00a0mple/v1",
            "https://models.exa\u200bmple/v1",
        ):
            with self.subTest(base_url=base_url):
                with tempfile.TemporaryDirectory() as temporary_directory:
                    directory = Path(temporary_directory)
                    _write_config(directory / "10-only.toml", base_url=base_url)
                    async with httpx.AsyncClient() as client:
                        with self.assertRaisesRegex(
                            ValueError,
                            "invalid interpreter base URL",
                        ):
                            load_openai_chat_endpoints(
                                directory,
                                http_client=client,
                                turn_timeout_seconds=10,
                            )

    async def test_rejects_invalid_generic_endpoint_identity(self) -> None:
        for configuration_id, model in (("UPPER", "model"), ("only", " ")):
            with self.subTest(configuration_id=configuration_id, model=model):
                with tempfile.TemporaryDirectory() as temporary_directory:
                    directory = Path(temporary_directory)
                    _write_config(
                        directory / "10-only.toml",
                        configuration_id=configuration_id,
                        model=model,
                    )
                    async with httpx.AsyncClient() as client:
                        with self.assertRaisesRegex(
                            ValueError,
                            "invalid interpreter endpoint identity",
                        ):
                            load_openai_chat_endpoints(
                                directory,
                                http_client=client,
                                turn_timeout_seconds=10,
                            )

    async def test_rejects_non_regular_and_oversized_endpoint_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            path = directory / "10-only.toml"
            async with httpx.AsyncClient() as client:
                def assert_rejected() -> None:
                    with self.assertRaisesRegex(
                        ValueError,
                        "invalid interpreter endpoint configuration",
                    ):
                        load_openai_chat_endpoints(
                            directory,
                            http_client=client,
                            turn_timeout_seconds=10,
                        )

                os.mkfifo(path)
                assert_rejected()
                path.unlink()

                target = directory / "config-target"
                _write_config(target)
                path.symlink_to(target)
                assert_rejected()
                path.unlink()
                target.unlink()

                path.write_bytes(b"#" * (1024 * 1024))
                assert_rejected()


def _write_config(
    path: Path,
    *,
    configuration_id: str = "only",
    base_url: str = "http://127.0.0.1:8000/v1",
    api_key: str = "secret",
    model: str = "model",
    reasoning_effort: str | None = None,
) -> None:
    optional = (
        ()
        if reasoning_effort is None
        else (f'reasoning_effort = "{reasoning_effort}"',)
    )
    path.write_text(
        "\n".join(
            (
                f'id = "{configuration_id}"',
                f'base_url = "{base_url}"',
                f'api_key = "{api_key}"',
                f'model = "{model}"',
                *optional,
                "",
            )
        ),
        encoding="utf-8",
    )


def _completion(name: str, arguments: object) -> dict[str, object]:
    return {
        "choices": [
            {
                "message": _completion_message(
                    name,
                    json.dumps(arguments),
                )
            }
        ]
    }


def _completion_message(
    name: str,
    arguments: str,
    *,
    call_id: str = "call-1",
) -> dict[str, object]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": arguments},
            }
        ],
    }


if __name__ == "__main__":
    unittest.main()
