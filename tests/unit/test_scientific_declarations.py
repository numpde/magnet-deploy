"""Exercise the real SDK codecs against Magnet's pinned scientific value types."""

import unittest
from unittest.mock import patch

from provider_core.interpreter_settings import InterpreterSettings
from provider_core.shared_grants import SharedGrants
from provider_core.validation.errors import ValueRejected

from provider_core.payload import JsonDataclassCodec, PayloadRejected
from provider_core.scientific import HostedContribution
from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput, Client1HNmrPeak

from magnet.stairway.e_02_ch_nmrexp.client_input import (
    ClientAtomInventoryEntry,
    ClientNmrInput,
    ClientNmrPeak,
    ClientNmrSpectrum,
)

from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet_provider.scientific_generation import Candidate, DecodeOptions, Generation
from magnet_provider_bindings.e_01_jvae_nmrexp import scientific as e01
from magnet_provider_bindings.e_02_ch_nmrexp import scientific as e02
from magnet_provider_bindings.g_01_nmr_forward import scientific as g01


class ScientificDeclarationsTests(unittest.TestCase):
    def test_native_codecs_preserve_client_values_and_candidates(self):
        """Mapping-backed E01 input and nullable E02 peaks survive SDK transport."""

        e01_input = e01.NmrInput(
            peaks=(Client1HNmrPeak(1.2, 1.2, 3.0, (), "s"),),
            atom_counts={"C": 2, "H": 6, "O": 1},
            solvent="cdcl3",
            mhz=400.0,
            smiles=None,
        )

        e02_input = ClientNmrInput(
            atom_inventory=(ClientAtomInventoryEntry(6, 0, 0, 2),),
            spectra=(ClientNmrSpectrum("1H", "cdcl3", 400.0, (ClientNmrPeak(None, None, 3.0, (None,), None),)),),
        )

        decode = DecodeOptions(32, 1, 1, 1, False, None, None, 1.0, True)
        candidate = Candidate((1, 2), ("C", "O"), -1.5, 2, True)

        self.assertIsInstance(e01_input.semantic_input(), Client1HNmrInput)

        for (module, request, result) in (
            (e01, e01.GenerationRequest(e01_input, decode, 17), Generation((candidate,))),
            (e02, e02.GenerationRequest(e02_input, decode, 23), Generation((candidate,))),
            (
                g01,
                ForwardInput("CO", "cdcl3", None),
                g01.Prediction("CO", (2,), (1.2,), ((7.0,),), ((1.0,),), ("d",), (), ()),
            ),
        ):
            with self.subTest(module=module.__name__):
                HostedContribution(
                    contribution=None,
                    contribution_type=module.Inference,
                    host="declaration",
                    allocation_name="model",
                    requirements=frozenset(),
                )

                for value in (request, result):
                    codec = JsonDataclassCodec(format="magnet.native-test.v1", value_type=type(value))

                    self.assertEqual(codec.decode(codec.encode(value)), value)

    def test_malformed_native_input_is_rejected_before_science(self):
        codec = JsonDataclassCodec(format="magnet.native-test.v1", value_type=ForwardInput)

        with self.assertRaises(PayloadRejected):
            codec.decode(b'{"smiles":"CO","h_solvent":null,"c_solvent":null}')

        with self.assertRaises(PayloadRejected):
            codec.decode(b'{"smiles":42,"h_solvent":"cdcl3","c_solvent":null}')


class SDKOfferingConfigurationTests(unittest.TestCase):
    def test_existing_ordered_endpoint_files_feed_sdk_settings_for_every_offering(self):
        """Use the selected model policies and real SDK secret reader, without I/O."""
        from pathlib import Path
        import tempfile
        import tomllib
        from magnet_provider.provider_process import OfferingSettings
        from magnet_provider_products.proart import PRODUCT

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            key = directory / 'primary.key'

            key.write_text('synthetic-header-safe-key')
            key.chmod(0o400)

            for name in ('10-secondary', '00-primary'):
                (directory / f'{name}.toml').write_text(
                    'url = "https://interpreter.example.test/v1/chat/completions"\n'
                    'key_file = "primary.key"\n'
                    'model = "fixture-model"\n'
                )

            for application in PRODUCT.implementations:
                with self.subTest(offering=application.IMPLEMENTATION_REF):
                    path = (
                        Path('/reviewed-root/models')
                        / application.RUNNER_REF
                        / 'provider'
                        / f'{application.IMPLEMENTATION_REF}.toml.example'
                    )

                    configuration = tomllib.loads(path.read_text())
                    configuration['interpreter']['directory'] = str(directory)
                    grants = SharedGrants("nmr-api-delivery", 1000)

                    with patch.object(
                        InterpreterSettings,
                        'from_config',
                        wraps=InterpreterSettings.from_config
                    ) as configure:
                        captured = OfferingSettings.capture(application, configuration, grants=grants)

                    self.assertEqual(str(grants.proxy_socket), configure.call_args.args[0]['transport']['proxy_socket'])
                    self.assertEqual(2.0, captured.execution.host['control_exchange_seconds'])

                    self.assertEqual(
                        ['00-primary', '10-secondary'],
                        [
                            item['configuration_id']
                            for item in captured.endpoints
                        ]
                    )

                    self.assertEqual(2, len(captured.interpreter.services))
                    self.assertEqual(application.ANALYSIS_KIND_REF, captured.announcement.analysis_kind_ref)
                    self.assertNotIn('api_key', captured.endpoints[0])

    def test_offering_cannot_override_shared_interpreter_route(self):
        from magnet_provider.provider_process import OfferingSettings

        configuration = {
            'runner': {},
            'execution': {},
            'interpreter': {'transport': {'proxy_socket': '/private/fixture-only.sock'}},
        }

        with patch('magnet_provider.provider_process.read_interpreter_endpoints') as read_endpoints:
            with self.assertRaises(ValueRejected) as rejected:
                OfferingSettings.capture(object(), configuration, grants=SharedGrants('nmr-api-delivery', 1000))

        read_endpoints.assert_not_called()
        self.assertIn('shared deployment owns proxy_socket', str(rejected.exception))
        self.assertIn('remove the per-offering setting', str(rejected.exception))
        self.assertNotIn('/private/fixture-only.sock', str(rejected.exception))

    def test_selected_interpreter_key_cannot_escape_its_provider_directory(self):
        from pathlib import Path
        import tempfile
        from provider_core.interpreter_settings import read_interpreter_endpoints

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)

            (directory / '00-primary.toml').write_text(
                'url = "https://interpreter.example.test/v1/chat/completions"\n'
                'key_file = "../other-provider.key"\n'
                'model = "fixture-model"\n'
            )

            with self.assertRaisesRegex(ValueError, 'sibling file'):
                read_interpreter_endpoints(directory)


if __name__ == "__main__":
    unittest.main()
