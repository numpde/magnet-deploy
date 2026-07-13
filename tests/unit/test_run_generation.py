from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from magnet_provider.run_generation import (
    CreatedAtWindow,
    MAX_ANALYSIS_KIND_REF_BYTES,
    MAX_GENERATION_ID_BYTES,
    RunGenerationBinding,
    RunGenerationIdentity,
    bind_run_generation,
    run_generation_admits,
    run_generation_fingerprint,
)
from magnet_provider.attempt_identity import provider_attempt_key


NOT_BEFORE = datetime(2026, 7, 1, tzinfo=UTC)


def _identity(**changes: object) -> RunGenerationIdentity:
    values: dict[str, object] = {
        "provider_ref": "provider:magnet_e01",
        "analysis_kind_ref": "mol_from_1h_peaks",
        "provider_release_fingerprint": "sha256:" + "a" * 64,
        "generation_id": "initial-20260713",
        "scope": CreatedAtWindow(not_before=NOT_BEFORE),
    }
    values.update(changes)
    return RunGenerationIdentity(**values)  # type: ignore[arg-type]


class CreatedAtWindowTests(unittest.TestCase):
    def test_admission_is_lower_inclusive_and_upper_exclusive(self) -> None:
        identity = _identity(
            scope=CreatedAtWindow(
                not_before=NOT_BEFORE,
                not_after=NOT_BEFORE + timedelta(days=1),
            )
        )
        fingerprint = run_generation_fingerprint(identity)

        self.assertFalse(
            run_generation_admits(
                identity,
                expected_fingerprint=fingerprint,
                created_at=NOT_BEFORE - timedelta(microseconds=1),
            )
        )
        self.assertTrue(
            run_generation_admits(
                identity,
                expected_fingerprint=fingerprint,
                created_at=NOT_BEFORE,
            )
        )
        self.assertTrue(
            run_generation_admits(
                identity,
                expected_fingerprint=fingerprint,
                created_at=NOT_BEFORE + timedelta(days=1, microseconds=-1),
            )
        )
        self.assertFalse(
            run_generation_admits(
                identity,
                expected_fingerprint=fingerprint,
                created_at=NOT_BEFORE + timedelta(days=1),
            )
        )

    def test_rejects_non_utc_or_empty_windows(self) -> None:
        class Timestamp(datetime):
            pass

        invalid_times = (
            datetime(2026, 7, 1),
            datetime(2026, 7, 1, tzinfo=timezone(timedelta(hours=1))),
            Timestamp(2026, 7, 1, tzinfo=UTC),
            "2026-07-01T00:00:00Z",
        )
        for value in invalid_times:
            with self.subTest(value_type=type(value).__name__):
                with self.assertRaises(TypeError):
                    CreatedAtWindow(not_before=value)  # type: ignore[arg-type]

        for not_after in (NOT_BEFORE, NOT_BEFORE - timedelta(microseconds=1)):
            with self.subTest(not_after=not_after):
                with self.assertRaises(ValueError):
                    CreatedAtWindow(not_before=NOT_BEFORE, not_after=not_after)

        with self.assertRaises(TypeError):
            CreatedAtWindow(not_before=NOT_BEFORE, not_after="private")  # type: ignore[arg-type]

    def test_admits_rejects_non_utc_created_at(self) -> None:
        identity = _identity()
        with self.assertRaises(TypeError):
            run_generation_admits(
                identity,
                expected_fingerprint=run_generation_fingerprint(identity),
                created_at=datetime(2026, 7, 1),
            )

    def test_open_ended_window_admits_later_timestamp(self) -> None:
        identity = _identity()
        self.assertTrue(
            run_generation_admits(
                identity,
                expected_fingerprint=run_generation_fingerprint(identity),
                created_at=NOT_BEFORE + timedelta(days=365),
            )
        )

    def test_binding_retains_only_one_admitted_primitive_snapshot(self) -> None:
        identity = _identity()
        fingerprint = run_generation_fingerprint(identity)
        def mutate_after_measurement(measured: str, expected: str) -> bool:
            object.__setattr__(identity, "provider_ref", "provider:other")
            return measured == expected

        with patch(
            "magnet_provider.run_generation.compare_digest",
            side_effect=mutate_after_measurement,
        ):
            binding = bind_run_generation(
                identity,
                expected_fingerprint=fingerprint,
                created_at=NOT_BEFORE,
            )

        self.assertIs(type(binding), RunGenerationBinding)
        self.assertEqual(binding.provider_ref, "provider:magnet_e01")
        self.assertEqual(binding.analysis_kind_ref, "mol_from_1h_peaks")
        self.assertEqual(
            binding.provider_release_fingerprint,
            "sha256:" + "a" * 64,
        )
        self.assertEqual(binding.generation_fingerprint, fingerprint)

        # The binding comes from the measured snapshot, not a post-check reread
        # of the caller-owned carrier.
        self.assertEqual(binding.provider_ref, "provider:magnet_e01")

    def test_frozen_and_forged_window_is_rejected_at_admission(self) -> None:
        subject = CreatedAtWindow(not_before=NOT_BEFORE)
        with self.assertRaises(FrozenInstanceError):
            subject.not_before = NOT_BEFORE + timedelta(days=1)

        identity = _identity(scope=subject)
        fingerprint = run_generation_fingerprint(identity)
        object.__setattr__(subject, "not_before", datetime(2026, 7, 1))
        with self.assertRaises(TypeError):
            run_generation_admits(
                identity,
                expected_fingerprint=fingerprint,
                created_at=NOT_BEFORE,
            )

    def test_valid_scope_widening_cannot_drift_from_retained_fingerprint(self) -> None:
        scope = CreatedAtWindow(not_before=NOT_BEFORE)
        identity = _identity(scope=scope)
        fingerprint = run_generation_fingerprint(identity)
        object.__setattr__(scope, "not_before", NOT_BEFORE - timedelta(days=1))

        with self.assertRaises(ValueError):
            run_generation_admits(
                identity,
                expected_fingerprint=fingerprint,
                created_at=NOT_BEFORE - timedelta(hours=1),
            )

    def test_admission_uses_the_same_scope_snapshot_as_its_fingerprint(self) -> None:
        scope = CreatedAtWindow(not_before=NOT_BEFORE)
        identity = _identity(scope=scope)
        fingerprint = run_generation_fingerprint(identity)

        def widen_after_measurement(measured: str, expected: str) -> bool:
            object.__setattr__(scope, "not_before", NOT_BEFORE - timedelta(days=1))
            return measured == expected

        with patch(
            "magnet_provider.run_generation.compare_digest",
            side_effect=widen_after_measurement,
        ):
            self.assertFalse(
                run_generation_admits(
                    identity,
                    expected_fingerprint=fingerprint,
                    created_at=NOT_BEFORE - timedelta(hours=1),
                )
            )


class RunGenerationIdentityTests(unittest.TestCase):
    def test_same_identity_is_stable_and_each_identity_fact_matters(self) -> None:
        baseline = _identity()
        baseline_fingerprint = run_generation_fingerprint(baseline)
        self.assertEqual(
            baseline_fingerprint,
            run_generation_fingerprint(_identity()),
        )

        alternatives = (
            _identity(provider_ref="provider:magnet_e01_b"),
            _identity(analysis_kind_ref="mol_from_1h_peaks_v2"),
            _identity(provider_release_fingerprint="sha256:" + "b" * 64),
            _identity(generation_id="second-20260713"),
            _identity(scope=CreatedAtWindow(not_before=NOT_BEFORE + timedelta(days=1))),
            _identity(
                scope=CreatedAtWindow(
                    not_before=NOT_BEFORE,
                    not_after=NOT_BEFORE + timedelta(days=1),
                )
            ),
        )
        self.assertEqual(
            len({run_generation_fingerprint(value) for value in alternatives}),
            len(alternatives),
        )
        self.assertNotIn(
            baseline_fingerprint,
            {run_generation_fingerprint(value) for value in alternatives},
        )

    def test_rejects_invalid_identity_fields_without_echoing_values(self) -> None:
        class Text(str):
            pass

        cases = (
            ("provider_ref", None, TypeError),
            ("provider_ref", Text("provider:magnet_e01"), TypeError),
            ("provider_ref", "private value", ValueError),
            ("analysis_kind_ref", Text("mol_from_1h_peaks"), TypeError),
            ("analysis_kind_ref", " private-analysis", ValueError),
            ("analysis_kind_ref", "private\nanalysis", ValueError),
            ("analysis_kind_ref", "private\u2028analysis", ValueError),
            ("analysis_kind_ref", "private\u2029analysis", ValueError),
            ("provider_release_fingerprint", "sha256:" + "A" * 64, ValueError),
            ("provider_release_fingerprint", Text("sha256:" + "a" * 64), TypeError),
            ("generation_id", Text("initial-20260713"), TypeError),
            ("generation_id", "Private-Generation", ValueError),
            ("generation_id", "", ValueError),
            ("generation_id", "a" * 65, ValueError),
            ("generation_id", "-private", ValueError),
            ("generation_id", "private-", ValueError),
            ("scope", None, TypeError),
        )
        for field, bad, error in cases:
            with self.subTest(field=field, bad_type=type(bad).__name__):
                with self.assertRaises(error) as caught:
                    _identity(**{field: bad})
                self.assertNotIn("private", str(caught.exception).lower())

    def test_generation_id_bound_is_inclusive(self) -> None:
        self.assertEqual(
            len(_identity(generation_id="a" * MAX_GENERATION_ID_BYTES).generation_id),
            MAX_GENERATION_ID_BYTES,
        )
        with self.assertRaises(ValueError):
            _identity(generation_id="a" * (MAX_GENERATION_ID_BYTES + 1))

    def test_analysis_kind_ref_byte_bound_is_inclusive(self) -> None:
        self.assertEqual(
            len(
                _identity(
                    analysis_kind_ref="a" * MAX_ANALYSIS_KIND_REF_BYTES
                ).analysis_kind_ref
            ),
            MAX_ANALYSIS_KIND_REF_BYTES,
        )
        with self.assertRaises(ValueError):
            _identity(analysis_kind_ref="a" * (MAX_ANALYSIS_KIND_REF_BYTES + 1))

    def test_generated_fingerprint_drives_attempt_identity(self) -> None:
        first = run_generation_fingerprint(_identity())
        second = run_generation_fingerprint(_identity(generation_id="second-20260713"))
        common = {
            "provider_ref": "provider:magnet_e01",
            "job_ref": "job:example_001",
            "input_fingerprint": "sha256:" + "c" * 64,
        }
        self.assertNotEqual(
            provider_attempt_key(run_generation_fingerprint=first, **common),
            provider_attempt_key(run_generation_fingerprint=second, **common),
        )

    def test_rejects_subclass_identity(self) -> None:
        class Identity(RunGenerationIdentity):
            pass

        baseline = _identity()
        with self.assertRaises(TypeError):
            Identity(
                provider_ref=baseline.provider_ref,
                analysis_kind_ref=baseline.analysis_kind_ref,
                provider_release_fingerprint=baseline.provider_release_fingerprint,
                generation_id=baseline.generation_id,
                scope=baseline.scope,
            )

    def test_frozen_and_forged_identity_is_revalidated_before_hashing(self) -> None:
        subject = _identity()
        with self.assertRaises(FrozenInstanceError):
            subject.provider_ref = "provider:other"

        object.__setattr__(subject, "provider_ref", "private value")
        with self.assertRaises(ValueError) as caught:
            run_generation_fingerprint(subject)
        self.assertNotIn("private value", str(caught.exception))

        valid = _identity()
        object.__setattr__(valid.scope, "not_after", NOT_BEFORE)
        with self.assertRaises(ValueError):
            run_generation_fingerprint(valid)


if __name__ == "__main__":
    unittest.main()
