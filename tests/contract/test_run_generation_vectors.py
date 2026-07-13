from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
import re
import unittest

from magnet_provider.canonical_json import canonical_json_bytes, parse_canonical_json_bytes
from magnet_provider.run_generation import (
    CreatedAtWindow,
    RunGenerationIdentity,
    run_generation_fingerprint,
)


VECTOR_PATH = Path("/contracts/vectors/run_generations.v1.json")
FINGERPRINT = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)


def _utc(value: str) -> datetime:
    if type(value) is not str or not value.endswith("Z"):
        raise ValueError("vector timestamp must be an exact UTC string")
    parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    if parsed.tzinfo is not UTC:
        raise ValueError("vector timestamp must parse to UTC")
    return parsed


def _vectors() -> list[dict[str, object]]:
    raw = VECTOR_PATH.read_bytes()
    if not raw.endswith(b"\n") or raw.endswith(b"\n\n"):
        raise ValueError("run-generation vectors must end with one LF")
    document = parse_canonical_json_bytes(raw[:-1])
    if type(document) is not dict or set(document) != {"schema_id", "vectors"}:
        raise ValueError("run-generation vector document has the wrong shape")
    if document["schema_id"] != "magnet.e01.run_generation_vectors.v1":
        raise ValueError("run-generation vector document has the wrong schema_id")
    vectors = document["vectors"]
    if type(vectors) is not list or not vectors:
        raise ValueError("run-generation vectors must be a non-empty list")
    return vectors  # type: ignore[return-value]


class RunGenerationVectorTests(unittest.TestCase):
    def test_normative_vectors_are_exact(self) -> None:
        expected_names = {
            "baseline",
            "bounded_window",
            "changed_analysis_kind",
            "changed_generation_id",
            "changed_provider_ref",
            "changed_provider_release",
            "fractional_not_before",
        }
        names: set[str] = set()
        fingerprints: set[str] = set()
        for vector in _vectors():
            self.assertIs(type(vector), dict)
            self.assertEqual(
                set(vector),
                {
                    "canonical_material",
                    "digest_hex",
                    "material",
                    "name",
                    "run_generation_fingerprint",
                },
            )
            name = vector["name"]
            self.assertIs(type(name), str)
            self.assertTrue(name)
            self.assertNotIn(name, names)
            names.add(name)

            material = vector["material"]
            self.assertIs(type(material), dict)
            self.assertEqual(
                set(material),
                {
                    "analysis_kind_ref",
                    "generation_id",
                    "provider_ref",
                    "provider_release_fingerprint",
                    "scope",
                },
            )
            scope = material["scope"]
            self.assertIs(type(scope), dict)
            self.assertEqual(set(scope), {"kind", "not_after", "not_before"})
            self.assertEqual(scope["kind"], "created_at_window")
            not_after = scope["not_after"]
            identity = RunGenerationIdentity(
                provider_ref=material["provider_ref"],  # type: ignore[arg-type]
                analysis_kind_ref=material["analysis_kind_ref"],  # type: ignore[arg-type]
                provider_release_fingerprint=material["provider_release_fingerprint"],  # type: ignore[arg-type]
                generation_id=material["generation_id"],  # type: ignore[arg-type]
                scope=CreatedAtWindow(
                    not_before=_utc(scope["not_before"]),  # type: ignore[arg-type]
                    not_after=None if not_after is None else _utc(not_after),  # type: ignore[arg-type]
                ),
            )
            canonical_material = canonical_json_bytes({"v": 1, **material})  # type: ignore[arg-type]
            self.assertEqual(
                canonical_material.decode("utf-8"),
                vector["canonical_material"],
            )
            digest = sha256(
                b"magnet.e01.run_generation.v1\0" + canonical_material
            ).hexdigest()
            self.assertEqual(digest, vector["digest_hex"])
            expected_fingerprint = "sha256:" + digest
            self.assertEqual(vector["run_generation_fingerprint"], expected_fingerprint)
            fingerprint = run_generation_fingerprint(identity)
            self.assertEqual(fingerprint, expected_fingerprint)
            self.assertIsNotNone(FINGERPRINT.fullmatch(fingerprint))
            self.assertNotIn(fingerprint, fingerprints)
            fingerprints.add(fingerprint)

        self.assertEqual(names, expected_names)


if __name__ == "__main__":
    unittest.main()
