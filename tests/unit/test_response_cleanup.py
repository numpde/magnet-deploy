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
            from magnet_provider.openai_chat_interpreter import OpenAIChatEndpoints

            async def main():
                task = asyncio.create_task(asyncio.sleep(0))
                await task
                pending = {task}
                owner = OpenAIChatEndpoints((), pending)
                task.add_done_callback(pending.discard)
                await owner.join_response_releases()
                assert not pending

            asyncio.run(main())
        ''')
        subprocess.run([sys.executable, "-I", "-c", script], check=True, timeout=5)
