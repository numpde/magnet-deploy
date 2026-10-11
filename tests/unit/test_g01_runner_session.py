"""Prove the installed G01 input wire without loading its scientific runtime."""

from importlib import metadata
from pathlib import Path
import subprocess
import sys
import unittest

from magnet.stairway.g_01_nmr_forward import client_input
from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet_runner_contracts.runner_g_01_nmr_forward import session
from magnet_runner_contracts.runner_g_01_nmr_forward.session import (
    decode_model_input,
    encode_model_input,
)


class G01InputWireTests(unittest.TestCase):
    def test_installed_input_is_the_authoritative_leaf_only(self) -> None:
        distribution = metadata.distribution("magnet-runner-contract-g01")
        scientific_sources = {
            str(path)
            for path in distribution.files
            if str(path).startswith("magnet/") and path.suffix == ".py"
        }
        self.assertEqual(
            scientific_sources,
            {"magnet/stairway/g_01_nmr_forward/client_input.py"},
        )
        for module in (client_input, session):
            origin = Path(module.__file__).resolve()
            self.assertTrue(origin.is_relative_to(Path(sys.prefix).resolve()))

    def test_fresh_import_needs_no_heavy_runtime(self) -> None:
        result = subprocess.run(
            [sys.executable, "-B", "-P", "-c", """
import sys
for name in ('torch', 'torch_geometric', 'rdkit', 'omegaconf', 'numpy', 'inclusive'):
    sys.modules[name] = None
from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet_runner_contracts.runner_g_01_nmr_forward.session import (
    decode_model_input, encode_model_input,
)
value = ForwardInput('CCO', 'CDCl3', None)
assert type(decode_model_input(encode_model_input(value))) is ForwardInput
assert decode_model_input(encode_model_input(value)) == value
"""],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")

    def test_independent_heads_and_strings_round_trip_unchanged(self) -> None:
        for h_solvent, c_solvent in (("CDCl3", None), (None, "DMSO"), ("H", "C")):
            with self.subTest(h=h_solvent, c=c_solvent):
                value = ForwardInput("  [13CH3:81]CO  ", h_solvent, c_solvent)
                encoded = encode_model_input(value)
                self.assertEqual(set(encoded), {"smiles", "h_solvent", "c_solvent"})
                decoded = decode_model_input(encoded)
                self.assertIs(type(decoded), ForwardInput)
                self.assertEqual(decoded, value)
        # Transport does not claim chemistry or solvent-vocabulary admission.
        value = ForwardInput("", " \n未知", None)
        self.assertEqual(decode_model_input(encode_model_input(value)), value)

    def test_wrong_containers_are_type_errors_without_value_rendering(self) -> None:
        class Hostile:
            def __repr__(self):
                raise AssertionError("received values must not be rendered")

        for value in (None, True, [], "private-input-marker", Hostile()):
            with self.subTest(type=type(value).__name__):
                with self.assertRaises(TypeError) as caught:
                    decode_model_input(value)
                self.assertIn("decode G01 prediction input", str(caught.exception))
                self.assertIn("object", str(caught.exception))
                self.assertNotIn("private-input-marker", str(caught.exception))
                with self.assertRaises(TypeError) as caught:
                    encode_model_input(value)
                self.assertIn("ForwardInput", str(caught.exception))

    def test_missing_and_extra_fields_are_value_errors_without_key_disclosure(self) -> None:
        encoded = encode_model_input(ForwardInput("CCO", "CDCl3", None))
        for value in (
            {},
            {key: item for key, item in encoded.items() if key != "c_solvent"},
            encoded | {"private-input-marker": "private-input-marker"},
        ):
            with self.subTest(keys=len(value)), self.assertRaises(ValueError) as caught:
                decode_model_input(value)
            message = str(caught.exception)
            self.assertIn("decode G01 prediction input", message)
            for name in ("smiles", "h_solvent", "c_solvent"):
                self.assertIn(name, message)
            self.assertNotIn("private-input-marker", message)

    def test_field_rejections_preserve_constructor_class_and_safe_evidence(self) -> None:
        encoded = encode_model_input(ForwardInput("private-input-marker", "H", "C"))
        for name in ("smiles", "h_solvent", "c_solvent"):
            with self.subTest(name=name):
                value = encoded | {name: {"private-input-marker": "private-input-marker"}}
                with self.assertRaises(TypeError) as expected:
                    ForwardInput(**value)
                with self.assertRaises(TypeError) as actual:
                    decode_model_input(value)
                self.assertEqual(str(actual.exception), str(expected.exception))
                self.assertIn(name, str(actual.exception))
                self.assertIn("dict", str(actual.exception))
                self.assertNotIn("private-input-marker", str(actual.exception))

    def test_no_requested_head_preserves_constructor_value_error(self) -> None:
        with self.assertRaises(ValueError) as caught:
            decode_model_input({"smiles": "private-input-marker", "h_solvent": None, "c_solvent": None})
        message = str(caught.exception)
        self.assertIn("neither hydrogen nor carbon", message)
        self.assertNotIn("private-input-marker", message)
