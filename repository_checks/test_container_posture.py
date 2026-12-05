"""Admit the product's closed implementation-to-runner manifest shapes."""

from pathlib import Path
import subprocess
import tempfile
import unittest

REVIEWED_ROOT = Path(__file__).resolve().parents[1]


class ProductManifestTests(unittest.TestCase):
    def test_implementation_manifest_has_two_closed_shapes(self) -> None:
        parser = REVIEWED_ROOT / "scripts/provider-implementation-manifest.py"

        cases = (
            ('implementation_ref = "embedded"\n', 0),
            (
                'implementation_ref = "e01"\n'
                'runner_ref = "e_01_jvae_nmrexp"\n',
                0,
            ),
            ('runner_ref = "runner"\n', 2),
            ('implementation_ref = ""\n', 2),
            (
                'implementation_ref = "embedded"\n'
                'runner_ref = ""\n',
                2
            ),
            (
                'implementation_ref = "embedded"\n'
                'extra = "fact"\n',
                2
            ),
            ('implementation_ref = ["embedded"]\n', 2),
            (
                'implementation_ref = "embedded"\n'
                '[runner_ref]\n',
                2
            ),
            (
                'implementation_ref = """e01\n'
                'runner_ref=forged"""\n',
                2
            ),
            ('implementation_ref = "bad-ref"\n', 2),
            ('implementation_ref = "' + "a" * 129 + '"\n', 2),
            (
                'implementation_ref = "embedded"\n'
                'runner_ref = "bad-ref"\n',
                2
            ),
        )

        with tempfile.TemporaryDirectory() as temporary_directory:
            manifest = Path(temporary_directory) / "deployment.toml"

            for (document, expected_status) in cases:
                with self.subTest(document=document):
                    manifest.write_text(document, encoding="ascii")

                    result = subprocess.run(
                        [
                            "python3",
                            "-B",
                            "-P",
                            str(parser),
                            str(manifest),
                        ],
                        check=False,
                        capture_output=True,
                        text=True,
                    )

                    self.assertEqual(result.returncode, expected_status, result.stderr)
