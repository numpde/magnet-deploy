"""Summarize vanillin recovery from captured provider results.

make job/counts writes counts/summary.json beside the selected capture;
make check/job-counts compares that report without writing it.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from dataclasses import asdict, dataclass

from rdkit import Chem, rdBase
from rdkit.Chem.rdMolDescriptors import CalcMolFormula

REFERENCE_SMILES = 'COc1cc(C=O)ccc1O'
REFERENCE_FORMULA = 'C8H8O3'


@dataclass(frozen=True, slots=True)
class Candidate:
    """A returned structure and its multiplicity in the provider's samples."""

    smiles: str
    weight: int


@dataclass(frozen=True, slots=True)
class ProviderReport:
    """Normalize provider field names without losing votes or return order."""

    provider: str
    candidates: tuple[Candidate, ...]


@dataclass(frozen=True, slots=True)
class Counts:
    """The manuscript's filtering counts and retained structure frequencies."""

    provider: str
    before: int
    invalid: int
    wrong_formula: int
    retained: int
    distinct: int
    exact: int
    first_returned: str | None
    structures: list[tuple[str, int]]


def parse_report(document: object) -> ProviderReport:
    """Validate consumed provider fields before performing chemical analysis."""

    match document:
        case {'elucidation': {'candidates': list(rows), 'n_samples': int(samples)}}:
            provider = 'ChefNMR2'
            smiles_field = 'smiles'
        case {'schema_id': 'magnet.e02.generation_observation.v3', 'candidates': list(rows)}:
            provider = 'Magnet-CHF'
            smiles_field = 'smiles'
            samples = None
        case {'schema_id': 'nmrpeak.structure_candidates.result.v1', 'candidates': list(rows)}:
            provider = 'NMRPeak'
            smiles_field = 'generated_smiles'
            samples = None
        case _:
            raise ValueError('Cannot count provider results: a supported report with a candidate list is required.')

    candidates = []

    for (index, row) in enumerate(rows, start=1):
        if not isinstance(row, dict) or not isinstance(row.get(smiles_field), str):
            raise ValueError(f'Cannot count {provider} candidate {index}: its SMILES field must be a string.')

        weight = row.get('votes') if provider == 'ChefNMR2' else 1

        if (type(weight) is not int) or (weight <= 0):
            raise ValueError(f'Cannot count {provider} candidate {index}: votes must be a positive integer.')

        candidates.append(Candidate(smiles=row[smiles_field], weight=weight))

    if (
        (provider == 'ChefNMR2') and
        (
            (type(samples) is not int) or
            (samples < 0) or
            (sum(
                candidate.weight
                for candidate in candidates
            ) != samples)
        )
    ):
        raise ValueError('Cannot count ChefNMR2 samples: candidate votes must sum to the reported nonnegative sample count.')

    return ProviderReport(provider=provider, candidates=tuple(candidates))


def count_report(report: ProviderReport) -> Counts:
    """Count invalid, wrong-formula and retained draws as disjoint outcomes.

    Canonical SMILES merge equivalent serializations. Counter insertion order
    preserves first appearance when retained structures have equal frequencies.
    """
    invalid = 0
    wrong_formula = 0
    structures: Counter[str] = Counter()

    for candidate in report.candidates:
        # Invalid SMILES are an expected counted outcome, not CLI diagnostics.
        with rdBase.BlockLogs():
            molecule = Chem.MolFromSmiles(candidate.smiles)

        if molecule is None:
            invalid += candidate.weight
        elif CalcMolFormula(molecule) != REFERENCE_FORMULA:
            wrong_formula += candidate.weight
        else:
            structures[Chem.MolToSmiles(molecule)] += candidate.weight

    return Counts(
        provider=report.provider,
        before=sum(
            candidate.weight
            for candidate in report.candidates
        ),
        invalid=invalid,
        wrong_formula=wrong_formula,
        retained=structures.total(),
        distinct=len(structures),
        exact=structures[REFERENCE_SMILES],
        first_returned=report.candidates[0].smiles if report.candidates else None,
        structures=structures.most_common(),
    )


def analyze(documents: object) -> list[Counts]:
    """Require the three manuscript providers once each and retain input order."""

    if not isinstance(documents, list):
        raise ValueError('Cannot count the Job: stdin must contain a JSON array of provider reports.')

    reports = [parse_report(document) for document in documents]

    if (len(reports) != 3) or ({report.provider for report in reports} != {'ChefNMR2', 'Magnet-CHF', 'NMRPeak'}):
        raise ValueError('Cannot count the Job: supply one report each from ChefNMR2, Magnet-CHF and NMRPeak.')

    return [count_report(report) for report in reports]


def main() -> int:
    """Read reports from stdin; emit one complete JSON summary or a safe error."""

    try:
        documents = json.load(sys.stdin)
    except (ValueError, UnicodeError):
        print('Cannot count the Job: stdin must contain valid UTF-8 JSON.', file=sys.stderr)

        return 1

    try:
        counts = analyze(documents)
    except ValueError as error:
        print(error, file=sys.stderr)

        return 1

    print(json.dumps([asdict(count) for count in counts], indent=2))

    return 0


if __name__ == '__main__':
    raise SystemExit(main())
