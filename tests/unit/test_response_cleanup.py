"""Completed response releases must retire without relying on queued callbacks."""

import subprocess
import sys
import textwrap
import unittest


class ResponseCleanupTests(unittest.TestCase):
    def test_join_retires_completed_release_before_queued_callback(self):
        # A subprocess bounds a regression that otherwise spins the event loop.
        script = textwrap.dedent('''
            import asyncio
            import sys
            import httpx
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            from magnet_provider.openai_chat_interpreter import OpenAIChatEndpoints
            from magnet_provider.provider_http import ProviderHttpClient, ProviderHttpProfile

            async def main():
                task = asyncio.create_task(asyncio.sleep(0))
                await task
                pending = {task}
                async with httpx.AsyncClient(trust_env=False) as http:
                    if sys.argv[1] == "interpreter":
                        owner = OpenAIChatEndpoints((), pending)
                        join = owner.join_response_releases
                    else:
                        owner = ProviderHttpClient(
                            http_client=http,
                            profile=ProviderHttpProfile(
                                origin="https://api.example.test",
                                credential_ref="credential:fixture",
                                private_key=Ed25519PrivateKey.from_private_bytes(bytes(32)),
                                http_io_timeout_seconds=1,
                            ),
                            clock=lambda: 1,
                        )
                        owner._response_cleanup_tasks = pending
                        join = owner.join_response_cleanup
                    task.add_done_callback(pending.discard)
                    await join()
                assert not pending

            asyncio.run(main())
        ''')
        for owner in ("interpreter", "provider"):
            with self.subTest(owner=owner):
                subprocess.run([sys.executable, "-I", "-c", script, owner], check=True, timeout=5)
