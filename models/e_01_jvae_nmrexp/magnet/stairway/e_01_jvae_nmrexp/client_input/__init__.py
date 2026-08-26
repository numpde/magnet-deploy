"""Dependency-light semantic client input for the E01 1H NMR capability.

This module owns the caller-visible value and JSON conversion without loading
Torch, RDKit, OmegaConf, or the model implementation.  Heavy inference code
may depend on this boundary; provider-side interpretation can therefore call
the same constructor without acquiring the runner's dependency graph.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP, localcontext
from math import isfinite
import reprlib
from types import MappingProxyType
from typing import Any


# Atomic numbers are the stable chemistry identity used by the model.  Keeping
# the complete IUPAC symbol table here avoids making semantic input validation
# depend on RDKit; a heavy parity test guards this table against the model lane.
_ELEMENT_SYMBOLS = (
    "H", "He", "Li", "Be", "B", "C", "N", "O", "F", "Ne",
    "Na", "Mg", "Al", "Si", "P", "S", "Cl", "Ar", "K", "Ca",
    "Sc", "Ti", "V", "Cr", "Mn", "Fe", "Co", "Ni", "Cu", "Zn",
    "Ga", "Ge", "As", "Se", "Br", "Kr", "Rb", "Sr", "Y", "Zr",
    "Nb", "Mo", "Tc", "Ru", "Rh", "Pd", "Ag", "Cd", "In", "Sn",
    "Sb", "Te", "I", "Xe", "Cs", "Ba", "La", "Ce", "Pr", "Nd",
    "Pm", "Sm", "Eu", "Gd", "Tb", "Dy", "Ho", "Er", "Tm", "Yb",
    "Lu", "Hf", "Ta", "W", "Re", "Os", "Ir", "Pt", "Au", "Hg",
    "Tl", "Pb", "Bi", "Po", "At", "Rn", "Fr", "Ra", "Ac", "Th",
    "Pa", "U", "Np", "Pu", "Am", "Cm", "Bk", "Cf", "Es", "Fm",
    "Md", "No", "Lr", "Rf", "Db", "Sg", "Bh", "Hs", "Mt", "Ds",
    "Rg", "Cn", "Nh", "Fl", "Mc", "Lv", "Ts", "Og",
)
_ATOMIC_NUMBER_BY_SYMBOL = {
    symbol: atomic_number
    for atomic_number, symbol in enumerate(_ELEMENT_SYMBOLS, start=1)
}


class ClientInputError(ValueError):
    """A JSON value cannot construct the public E01 client input."""


def _describe_value(value: object) -> str:
    return f"{reprlib.repr(value)} (type={type(value).__name__})"


def _require_utf8(value: str, *, name: str) -> None:
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError as error:
        raise ValueError(
            f"{name} must be valid UTF-8, but value = {_describe_value(value)}"
        ) from error


def _is_plain_number(value: object) -> bool:
    return type(value) in (float, int)


def _is_finite_plain_number(value: float | int) -> bool:
    # math.isfinite coerces integers to float and raises for valid JSON integers
    # outside binary-float range. They are unsupported numeric values, not a
    # different failure channel.
    try:
        return isfinite(value)
    except OverflowError:
        return False


def _is_plain_int(value: object) -> bool:
    return type(value) is int


def _atom_z_from_symbol(symbol: str) -> int:
    """Return the atomic number for one exact canonical element symbol."""

    if type(symbol) is not str:
        raise TypeError(
            "atom_counts expects element-symbol keys, but "
            f"symbol = {_describe_value(symbol)}"
        )
    if not symbol:
        raise ValueError(
            "atom_counts expects non-empty element symbols, but "
            f"symbol = {_describe_value(symbol)}"
        )
    _require_utf8(symbol, name="element symbol")
    if not (
        symbol.isalpha()
        and symbol[0].isupper()
        and (len(symbol) == 1 or symbol[1:].islower())
    ):
        raise ValueError(
            "atom_counts keys must use canonical element symbols, but "
            f"symbol = {_describe_value(symbol)}"
        )
    try:
        return _ATOMIC_NUMBER_BY_SYMBOL[symbol]
    except KeyError as error:
        raise ValueError(
            "atom_counts contains an unknown element symbol, but "
            f"symbol = {_describe_value(symbol)}"
        ) from error


def _atom_symbol_from_z(atom_z: int) -> str:
    """Return the canonical element symbol for one chemical atomic number."""

    if not _is_plain_int(atom_z):
        raise TypeError(
            f"expected atomic number int, but atom_z = {_describe_value(atom_z)}"
        )
    if not 1 <= atom_z <= len(_ELEMENT_SYMBOLS):
        raise ValueError(
            "expected atomic number in model vocabulary, but "
            f"atom_z = {_describe_value(atom_z)}"
        )
    return _ELEMENT_SYMBOLS[atom_z - 1]


def _round_significant(value: float, *, digits: int) -> float:
    """Match the locked sigfig half-up behavior without its dependency tree."""

    if digits < 1:
        raise ValueError("digits must be >= 1")
    if not isfinite(value):
        return value
    if value == 0.0:
        return 0.0

    decimal_value = Decimal(str(value))
    quantum = Decimal(1).scaleb(decimal_value.adjusted() - digits + 1)
    # The input is a finite binary float rendered with Python's shortest exact
    # decimal.  This precision is sufficient for that coefficient plus a carry.
    with localcontext() as context:
        context.prec = max(digits + 1, len(decimal_value.as_tuple().digits) + 1)
        rounded = float(
            decimal_value.quantize(quantum, rounding=ROUND_HALF_UP)
        )
    return 0.0 if rounded == 0.0 else rounded


def _compact_j_vals(values: list[float]) -> list[float]:
    n = len(values)
    while n > 0 and values[n - 1] == 0.0:
        n -= 1
    return values[:n]


@dataclass(frozen=True, slots=True)
class Client1HNmrPeak:
    """One row of client-visible, unassigned 1H NMR annotations."""

    shift_lo: float
    shift_hi: float
    integral: float
    j_vals: tuple[float, ...]
    multiplicity: str | None

    def __post_init__(self) -> None:
        class_name = self.__class__.__name__
        for name in ("shift_lo", "shift_hi", "integral"):
            value = getattr(self, name)
            if not _is_plain_number(value):
                raise TypeError(
                    f"{class_name}: expected numeric peak scalar, but {name = }, "
                    f"value = {_describe_value(value)}"
                )
            if not _is_finite_plain_number(value):
                raise ValueError(
                    f"{class_name}: expected finite peak scalar, but "
                    f"{name = }, value = {_describe_value(value)}"
                )

        source_j_vals = self.j_vals
        if type(source_j_vals) not in (list, tuple):
            raise TypeError(
                f"{class_name}: expected a J-coupling sequence, "
                f"but j_vals = {_describe_value(source_j_vals)}"
            )
        for value in source_j_vals:
            if not _is_plain_number(value):
                raise TypeError(
                    f"{class_name}: expected numeric J-coupling value, "
                    f"but value = {_describe_value(value)}"
                )
            if not _is_finite_plain_number(value):
                raise ValueError(
                    f"{class_name}: expected finite J-coupling value, but "
                    f"value = {_describe_value(value)}"
                )
        if self.multiplicity is not None and type(self.multiplicity) is not str:
            raise TypeError(
                f"{class_name}: expected str or None multiplicity, "
                f"but multiplicity = {_describe_value(self.multiplicity)}"
            )
        if self.multiplicity is not None:
            _require_utf8(self.multiplicity, name="multiplicity")
        object.__setattr__(self, "j_vals", tuple(source_j_vals))

    @classmethod
    def from_json_dict(cls, payload: Mapping[str, Any]) -> Client1HNmrPeak:
        if not isinstance(payload, Mapping):
            raise TypeError(
                f"{cls.__name__}: expected JSON object for one peak, but "
                f"payload = {_describe_value(payload)}"
            )
        if set(payload) != {
            "integral",
            "j_vals",
            "multiplicity",
            "shift_hi",
            "shift_lo",
        }:
            raise ValueError(
                f"{cls.__name__}: unexpected JSON object fields, but "
                f"fields = {reprlib.repr(tuple(payload))}"
            )
        return cls(
            shift_lo=payload["shift_lo"],
            shift_hi=payload["shift_hi"],
            integral=payload["integral"],
            j_vals=payload["j_vals"],
            multiplicity=payload["multiplicity"],
        )

    def as_json_dict(self) -> dict[str, Any]:
        j_vals = _compact_j_vals(
            [_round_significant(float(value), digits=6) for value in self.j_vals]
        )
        return {
            "shift_lo": _round_significant(float(self.shift_lo), digits=6),
            "shift_hi": _round_significant(float(self.shift_hi), digits=6),
            "integral": _round_significant(float(self.integral), digits=6),
            "j_vals": j_vals,
            "multiplicity": self.multiplicity,
        }


@dataclass(frozen=True, slots=True)
class Client1HNmrInput:
    """Client-visible unassigned 1H NMR peaks plus molecular formula."""

    peaks: tuple[Client1HNmrPeak, ...]
    atom_counts: Mapping[str, int]
    solvent: str
    mhz: float
    smiles: str | None = None

    def __post_init__(self) -> None:
        class_name = self.__class__.__name__
        source_peaks = self.peaks
        if type(source_peaks) not in (list, tuple):
            raise TypeError(
                f"{class_name}: expected a peak sequence, but "
                f"peaks = {_describe_value(source_peaks)}"
            )
        if not source_peaks:
            raise ValueError(
                f"{class_name}: expected at least one peak, but {source_peaks = }"
            )
        for peak in source_peaks:
            if not isinstance(peak, Client1HNmrPeak):
                raise TypeError(
                    f"{class_name}: expected Client1HNmrPeak rows, but "
                    f"peak = {_describe_value(peak)}"
                )

        if type(self.solvent) is not str:
            raise TypeError(
                f"{class_name}: expected solvent str, but "
                f"solvent = {_describe_value(self.solvent)}"
            )
        if not self.solvent:
            raise ValueError(
                f"{class_name}: expected non-empty solvent str, but "
                f"{self.solvent = }"
            )
        _require_utf8(self.solvent, name="solvent")
        if not _is_plain_number(self.mhz):
            raise TypeError(
                f"{class_name}: expected numeric MHz, but "
                f"mhz = {_describe_value(self.mhz)}"
            )
        if not _is_finite_plain_number(self.mhz):
            raise ValueError(
                f"{class_name}: expected finite MHz, but "
                f"mhz = {_describe_value(self.mhz)}"
            )
        if self.mhz <= 0:
            raise ValueError(
                f"{class_name}: expected positive MHz, but "
                f"mhz = {_describe_value(self.mhz)}"
            )

        source_atom_counts = self.atom_counts
        if not isinstance(source_atom_counts, Mapping):
            raise TypeError(
                f"{class_name}: expected atom_counts object like {{'C': 16, 'O': 1}}, "
                f"but atom_counts = {_describe_value(source_atom_counts)}"
            )
        if not source_atom_counts:
            raise ValueError(
                f"{class_name}: expected at least one element count, but "
                f"{source_atom_counts = }"
            )
        for symbol, count in source_atom_counts.items():
            _atom_z_from_symbol(symbol)
            if not _is_plain_int(count):
                raise TypeError(
                    f"{class_name}: expected plain int atom count, but "
                    f"{symbol = }, count = {_describe_value(count)}"
                )
            if count < 1:
                raise ValueError(
                    f"{class_name}: expected positive atom count; omit zero-count "
                    f"elements instead, but {symbol = }, "
                    f"count = {_describe_value(count)}"
                )

        if self.smiles is not None and type(self.smiles) is not str:
            raise TypeError(
                f"{class_name}: expected optional SMILES string, "
                f"but smiles = {_describe_value(self.smiles)}"
            )
        if self.smiles is not None and not self.smiles:
            raise ValueError(
                f"{class_name}: expected non-empty SMILES when provided, "
                f"but smiles = {_describe_value(self.smiles)}"
            )
        if self.smiles is not None:
            _require_utf8(self.smiles, name="smiles")

        # Frozen dataclasses do not freeze caller-owned containers.  Snapshot
        # them here so a validated interpretation cannot change underneath a
        # runner request or a retained response fact.
        object.__setattr__(self, "peaks", tuple(source_peaks))
        object.__setattr__(
            self,
            "atom_counts",
            MappingProxyType(dict(source_atom_counts)),
        )

    @classmethod
    def from_json_dict(cls, payload: Mapping[str, Any]) -> Client1HNmrInput:
        """Construct semantic input with one detailed rejection and no duplicate cause."""

        try:
            return cls._from_json_dict(payload)
        except (KeyError, TypeError, ValueError) as error:
            raise ClientInputError(str(error)) from None

    @classmethod
    def _from_json_dict(cls, payload: Mapping[str, Any]) -> Client1HNmrInput:
        if not isinstance(payload, Mapping):
            raise TypeError(
                f"Client1HNmrInput: expected a JSON object, "
                f"but value = {_describe_value(payload)}"
            )
        if set(payload) not in (
            {"atom_counts", "nmr"},
            {"atom_counts", "nmr", "smiles"},
        ):
            raise ValueError(
                "Client1HNmrInput: expected only atom_counts, nmr, and optional "
                f"smiles fields, but fields = {reprlib.repr(tuple(payload))}"
            )
        nmr = payload["nmr"]
        if not isinstance(nmr, Mapping):
            raise TypeError(
                f"Client1HNmrInput: expected nmr to be a JSON object, "
                f"but nmr = {_describe_value(nmr)}"
            )
        if set(nmr) != {"mhz", "peaks", "solvent"}:
            raise ValueError(
                "Client1HNmrInput: expected nmr to contain exactly mhz, peaks, "
                f"and solvent, but nmr = {_describe_value(nmr)}"
            )
        peaks = nmr["peaks"]
        if type(peaks) is not list:
            raise TypeError(
                f"Client1HNmrInput: expected nmr.peaks to be a JSON array, "
                f"but nmr.peaks = {_describe_value(peaks)}"
            )
        return cls(
            smiles=payload.get("smiles"),
            atom_counts=payload["atom_counts"],
            solvent=nmr["solvent"],
            mhz=nmr["mhz"],
            peaks=[Client1HNmrPeak.from_json_dict(peak) for peak in peaks],
        )

    def as_json_dict(self) -> dict[str, Any]:
        atom_counts = {
            symbol: self.atom_counts[symbol]
            for symbol in sorted(self.atom_counts, key=_atom_z_from_symbol)
        }
        payload: dict[str, Any] = {
            "atom_counts": atom_counts,
            "nmr": {
                "solvent": self.solvent,
                "mhz": _round_significant(float(self.mhz), digits=6),
                "peaks": [peak.as_json_dict() for peak in self.peaks],
            },
        }
        if self.smiles is not None:
            payload["smiles"] = self.smiles
        return payload
