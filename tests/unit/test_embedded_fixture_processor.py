"""Exercise exact embedded product bytes through the installed SDK session port."""

from unittest.mock import AsyncMock
import unittest

from provider_core.analysis import AnalysisFailure, AnalysisSuccess
from magnet_provider_bindings.embedded_fixture.binding_config_v1 import EmbeddedFixtureBindingConfig
from magnet_provider_bindings.embedded_fixture.processor import EmbeddedFixtureProcessor
from test_g01_embedded_live_sessions import _admission, _authority


class EmbeddedFixtureProcessorTests(unittest.IsolatedAsyncioTestCase):
    def session(self, processor):
        return processor.create_session(
            authority=_authority(processor.analysis_kind_ref, "magnet.embedded_fixture.result.v1", "blank_input"),
            report_availability=AsyncMock(return_value=True), wait_before_retry=AsyncMock(return_value=True),
        )

    async def test_ready_processor_returns_exact_canonical_result(self):
        processor = EmbeddedFixtureProcessor(EmbeddedFixtureBindingConfig("configured result"))
        session = self.session(processor)
        acknowledged, instructions = _admission(processor.analysis_kind_ref, "fixture input")
        self.assertTrue(await processor.ensure_ready())
        prepared = await session.prepare(acknowledged, instructions, report_condition=AsyncMock())
        outcome = await session.execute(prepared, report_condition=AsyncMock())
        await session.retire()
        self.assertIs(type(outcome), AnalysisSuccess)
        self.assertEqual(outcome.result_schema_id, "magnet.embedded_fixture.result.v1")
        self.assertEqual(outcome.content, (
            b'{"job_ref":"job:session","result_text":"configured result",'
            b'"schema_id":"magnet.embedded_fixture.result.v1"}'
        ))

    async def test_blank_input_uses_the_declared_failure(self):
        processor = EmbeddedFixtureProcessor(EmbeddedFixtureBindingConfig("result"))
        session = self.session(processor)
        acknowledged, instructions = _admission(processor.analysis_kind_ref, "   ")
        outcome = await session.prepare(acknowledged, instructions, report_condition=AsyncMock())
        await session.retire()
        self.assertIs(type(outcome), AnalysisFailure)
        self.assertEqual((outcome.code, outcome.message), ("input_rejected", "Reviewed failure"))
