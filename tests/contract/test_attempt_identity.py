from __future__ import annotations

from hashlib import sha256
from pathlib import Path
import re
import unittest

from magnet_provider.attempt_identity import (
    is_bounded_provider_attempt_key,
    provider_attempt_key,
)
from magnet_provider.canonical_json import canonical_json_bytes, parse_canonical_json_bytes
from magnet_provider.resource_ref import MAX_JOB_REF_CHARS, MAX_PROVIDER_REF_CHARS


VECTOR_PATH = Path("/contracts/vectors/attempt_keys.v1.json")
KEY_PATTERN = re.compile(r"magnet-provider\.v1:[0-9a-f]{64}", re.ASCII)


def _vectors() -> list[dict[str, object]]:
    raw = VECTOR_PATH.read_bytes()
    # The payload is canonical JSON; the sole trailing LF is the repository's
    # text-file terminator, not part of the normative protocol bytes.
    if not raw.endswith(b"\n") or raw.endswith(b"\n\n"):
        raise ValueError("attempt-key vector document must end with one LF")
    document = parse_canonical_json_bytes(raw[:-1])
    if type(document) is not dict or set(document) != {"schema_id", "vectors"}:
        raise ValueError("attempt-key vector document has the wrong shape")
    if document["schema_id"] != "magnet.provider_attempt_key_vectors.v1":
        raise ValueError("attempt-key vector document has the wrong schema_id")
    vectors = document["vectors"]
    if type(vectors) is not list or not vectors:
        raise ValueError("attempt-key vectors must be a non-empty list")
    names: list[str] = []
    for item in vectors:
        if type(item) is not dict:
            raise ValueError("each attempt-key vector must be an exact object")
        name = item.get("name")
        if type(name) is not str or not name:
            raise ValueError("attempt-key vector names must be non-empty exact strings")
        names.append(name)
    if len(set(names)) != len(names):
        raise ValueError("attempt-key vector names must be unique")
    return vectors  # type: ignore[return-value]


class AttemptIdentityVectorsTests(unittest.TestCase):
    def test_normative_vectors_are_exact(self) -> None:
        keys: set[str] = set()
        for vector in _vectors():
            self.assertEqual(
                set(vector),
                {
                    "canonical_material",
                    "digest_hex",
                    "material",
                    "name",
                    "provider_attempt_key",
                },
            )
            material = vector["material"]
            self.assertIs(type(material), dict)
            self.assertEqual(
                set(material),
                {
                    "provider_ref",
                    "run_generation_fingerprint",
                    "job_ref",
                    "input_fingerprint",
                },
            )
            canonical = canonical_json_bytes({"v": 1, **material})  # type: ignore[arg-type]
            self.assertEqual(canonical.decode("utf-8"), vector["canonical_material"])
            digest = sha256(b"magnet.provider_attempt.v1\0" + canonical).hexdigest()
            self.assertEqual(digest, vector["digest_hex"])
            key = provider_attempt_key(**material)  # type: ignore[arg-type]
            self.assertEqual(key, vector["provider_attempt_key"])
            self.assertEqual(len(key), 83)
            self.assertIsNotNone(KEY_PATTERN.fullmatch(key))
            keys.add(key)
        self.assertEqual(len(keys), len(_vectors()))

    def test_same_material_is_stable(self) -> None:
        material = _vectors()[0]["material"]
        self.assertEqual(
            provider_attempt_key(**material),  # type: ignore[arg-type]
            provider_attempt_key(**material),  # type: ignore[arg-type]
        )


class AttemptIdentityValidationTests(unittest.TestCase):
    BASE = {
        "provider_ref": "provider:magnet_e01",
        "run_generation_fingerprint": "sha256:" + "11" * 32,
        "job_ref": "job:example_001",
        "input_fingerprint": "sha256:" + "22" * 32,
    }

    def test_provider_attempt_key_grammar_and_bound(self) -> None:
        class Text(str):
            pass

        for accepted in ("a", "a" * 128, "A0._:-"):
            with self.subTest(accepted=accepted[:12]):
                self.assertTrue(is_bounded_provider_attempt_key(accepted))
        rejected_values = (None, Text("a"), "", "a" * 129, "private value", "é")
        for rejected in rejected_values:
            with self.subTest(rejected_type=type(rejected).__name__):
                self.assertFalse(is_bounded_provider_attempt_key(rejected))

    def test_rejects_non_exact_strings_without_echoing_values(self) -> None:
        class Text(str):
            pass

        for name in self.BASE:
            for bad in (None, 1, Text("private-value")):
                with self.subTest(name=name, bad_type=type(bad).__name__):
                    values = {**self.BASE, name: bad}
                    with self.assertRaises(TypeError) as caught:
                        provider_attempt_key(**values)  # type: ignore[arg-type]
                    self.assertNotIn("private-value", str(caught.exception))

    def test_rejects_malformed_resource_refs(self) -> None:
        bad_refs = {
            "provider_ref": (
                "",
                "Provider:magnet",
                "provider:",
                "provider:with space",
                "provider:confusable_\N{GREEK SMALL LETTER ALPHA}",
                "job:wrong_kind",
            ),
            "job_ref": (
                "",
                "Job:example",
                "job:",
                "job:with space",
                "job:confusable_\N{GREEK SMALL LETTER ALPHA}",
                "provider:wrong_kind",
            ),
        }
        for field, values in bad_refs.items():
            for bad in values:
                with self.subTest(field=field, bad=bad[:20]):
                    with self.assertRaises(ValueError) as caught:
                        provider_attempt_key(**{**self.BASE, field: bad})
                    if bad:
                        self.assertNotIn(bad, str(caught.exception))

    def test_resource_ref_ceiling_is_inclusive(self) -> None:
        values = {
            "provider_ref": (
                "provider:" + "a" * 119,
                MAX_PROVIDER_REF_CHARS,
            ),
            "job_ref": ("job:" + "a" * 124, MAX_JOB_REF_CHARS),
        }
        for field, (at_limit, maximum) in values.items():
            with self.subTest(field=field, boundary="accepted"):
                self.assertEqual(len(at_limit), maximum)
                provider_attempt_key(**{**self.BASE, field: at_limit})
            with self.subTest(field=field, boundary="rejected"):
                with self.assertRaises(ValueError):
                    provider_attempt_key(**{**self.BASE, field: at_limit + "a"})

    def test_rejects_malformed_fingerprints(self) -> None:
        bad_fingerprints = (
            "",
            "sha256:" + "1" * 63,
            "sha256:" + "A" * 64,
            "sha256:" + "g" * 64,
            " sha256:" + "1" * 64,
        )
        for field in ("run_generation_fingerprint", "input_fingerprint"):
            for bad in bad_fingerprints:
                with self.subTest(field=field, bad=bad[:12]):
                    with self.assertRaises(ValueError) as caught:
                        provider_attempt_key(**{**self.BASE, field: bad})
                    if bad:
                        self.assertNotIn(bad, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
