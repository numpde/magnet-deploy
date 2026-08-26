"""Dependency-light semantic input for the E02 NMR inference capability.

The values here contain only facts supplied by a caller: an exact counted atom
inventory and one spectrum for each reported nucleus.  The loaded inference
codec owns vocabulary lookup, measurement-status classification, padding, and
tensor construction, so provider-side request parsing does not need Torch,
NumPy, RDKit, OmegaConf, or model code.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
import reprlib
from typing import Any


class ClientInputError(ValueError):
    """A JSON value cannot construct the public E02 client input."""


def _describe_value(value: object) -> str:
    return f"{reprlib.repr(value)} (type={type(value).__name__})"


def _require_finite_number_or_none(value: object, *, name: str) -> None:
    if value is None:
        return
    if type(value) not in (float, int):
        raise TypeError(
            f"{name} must be numeric or None, but value = {_describe_value(value)}"
        )
    try:
        finite = isfinite(value)
    except OverflowError:
        finite = False
    if not finite:
        raise ValueError(
            f"{name} must be finite or None, but value = {_describe_value(value)}"
        )


def _require_text(value: object, *, name: str, allow_none: bool = False) -> None:
    if allow_none and value is None:
        return
    if type(value) is not str:
        raise TypeError(
            f"{name} must be text, but value = {_describe_value(value)}"
        )
    if not value:
        raise ValueError(
            f"{name} must be non-empty text, but value = {_describe_value(value)}"
        )
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError as error:
        raise ValueError(
            f"{name} must be valid UTF-8, but value = {_describe_value(value)}"
        ) from error


@dataclass(frozen=True, slots=True)
class ClientAtomInventoryEntry:
    """A count of atoms sharing one atomic number, isotope, and formal charge."""

    atomic_number: int
    isotope: int
    formal_charge: int
    count: int

    def __post_init__(self) -> None:
        for name in ("atomic_number", "isotope", "formal_charge", "count"):
            value = getattr(self, name)
            if type(value) is not int:
                raise TypeError(
                    f"{name} must be an int, but value = {_describe_value(value)}"
                )
        if not 1 <= self.atomic_number <= 118:
            raise ValueError(
                "atomic_number must be in [1, 118], but "
                f"value = {_describe_value(self.atomic_number)}"
            )
        if self.isotope < 0:
            raise ValueError(
                f"isotope must be non-negative, but value = {_describe_value(self.isotope)}"
            )
        if self.count < 1:
            raise ValueError(
                f"count must be positive, but value = {_describe_value(self.count)}"
            )

    @classmethod
    def from_json_dict(cls, payload: Mapping[str, Any]) -> ClientAtomInventoryEntry:
        if not isinstance(payload, Mapping):
            raise TypeError(
                "atom inventory entry must be an object, but "
                f"value = {_describe_value(payload)}"
            )
        if set(payload) != {"atomic_number", "isotope", "formal_charge", "count"}:
            raise ValueError(
                "atom inventory entry has unexpected fields, but "
                f"fields = {reprlib.repr(tuple(payload))}"
            )
        return cls(**payload)

    def as_json_dict(self) -> dict[str, int]:
        return {
            "atomic_number": self.atomic_number,
            "isotope": self.isotope,
            "formal_charge": self.formal_charge,
            "count": self.count,
        }


@dataclass(frozen=True, slots=True)
class ClientNmrPeak:
    """One unassigned NMR peak before model-owned status classification."""

    shift_lo: float | None
    shift_hi: float | None
    integral: float | None
    j_vals: tuple[float | None, ...]
    multiplicity: str | None

    def __post_init__(self) -> None:
        for name in ("shift_lo", "shift_hi", "integral"):
            _require_finite_number_or_none(getattr(self, name), name=name)
        if type(self.j_vals) not in (list, tuple):
            raise TypeError(
                f"j_vals must be a sequence, but value = {_describe_value(self.j_vals)}"
            )
        for value in self.j_vals:
            _require_finite_number_or_none(value, name="J coupling")
        if any(value == 0 for value in self.j_vals if value is not None):
            raise ValueError(
                "omit absent trailing J couplings instead of supplying zero, but "
                f"j_vals = {_describe_value(self.j_vals)}"
            )
        _require_text(self.multiplicity, name="multiplicity", allow_none=True)
        object.__setattr__(self, "j_vals", tuple(self.j_vals))

    @classmethod
    def from_json_dict(cls, payload: Mapping[str, Any]) -> ClientNmrPeak:
        if not isinstance(payload, Mapping):
            raise TypeError(f"peak must be an object, but value = {_describe_value(payload)}")
        if set(payload) != {"shift_lo", "shift_hi", "integral", "j_vals", "multiplicity"}:
            raise ValueError(
                f"peak has unexpected fields, but fields = "
                f"{reprlib.repr(tuple(payload))}"
            )
        if type(payload["j_vals"]) is not list:
            raise TypeError(
                "j_vals must be an array, but "
                f"value = {_describe_value(payload['j_vals'])}"
            )
        return cls(**payload)

    def as_json_dict(self) -> dict[str, Any]:
        return {
            "shift_lo": self.shift_lo,
            "shift_hi": self.shift_hi,
            "integral": self.integral,
            "j_vals": list(self.j_vals),
            "multiplicity": self.multiplicity,
        }


@dataclass(frozen=True, slots=True)
class ClientNmrSpectrum:
    """One reported nucleus with its own acquisition facts and peaks."""

    nucleus: str
    solvent: str | None
    mhz: float | None
    peaks: tuple[ClientNmrPeak, ...]

    def __post_init__(self) -> None:
        _require_text(self.nucleus, name="nucleus")
        if self.nucleus not in ("1H", "13C"):
            raise ValueError(
                "nucleus must be '1H' or '13C', but "
                f"value = {_describe_value(self.nucleus)}"
            )
        _require_text(self.solvent, name="solvent", allow_none=True)
        _require_finite_number_or_none(self.mhz, name="mhz")
        if type(self.peaks) not in (list, tuple):
            raise TypeError(
                f"peaks must be a sequence, but value = {_describe_value(self.peaks)}"
            )
        if not self.peaks:
            raise ValueError(
                "spectrum must contain at least one peak, but "
                f"peaks = {_describe_value(self.peaks)}"
            )
        if any(not isinstance(peak, ClientNmrPeak) for peak in self.peaks):
            raise TypeError(
                "peaks must contain ClientNmrPeak values, but "
                f"value = {_describe_value(self.peaks)}"
            )
        object.__setattr__(self, "peaks", tuple(self.peaks))

    @classmethod
    def from_json_dict(cls, nucleus: str, payload: Mapping[str, Any]) -> ClientNmrSpectrum:
        if not isinstance(payload, Mapping):
            raise TypeError(
                f"spectrum must be an object, but value = {_describe_value(payload)}"
            )
        if set(payload) != {"solvent", "mhz", "peaks"}:
            raise ValueError(
                f"spectrum has unexpected fields, but fields = "
                f"{reprlib.repr(tuple(payload))}"
            )
        if type(payload["peaks"]) is not list:
            raise TypeError(
                "peaks must be an array, but "
                f"value = {_describe_value(payload['peaks'])}"
            )
        return cls(
            nucleus=nucleus,
            solvent=payload["solvent"],
            mhz=payload["mhz"],
            peaks=[ClientNmrPeak.from_json_dict(peak) for peak in payload["peaks"]],
        )

    def as_json_dict(self) -> dict[str, Any]:
        return {
            "solvent": self.solvent,
            "mhz": self.mhz,
            "peaks": [peak.as_json_dict() for peak in self.peaks],
        }


@dataclass(frozen=True, slots=True)
class ClientNmrInput:
    """The complete caller-supplied atom inventory and reported NMR spectra."""

    atom_inventory: tuple[ClientAtomInventoryEntry, ...]
    spectra: tuple[ClientNmrSpectrum, ...]

    def __post_init__(self) -> None:
        if type(self.atom_inventory) not in (list, tuple):
            raise TypeError(
                "atom_inventory must be a sequence, but "
                f"value = {_describe_value(self.atom_inventory)}"
            )
        if not self.atom_inventory:
            raise ValueError(
                "atom_inventory must not be empty, but "
                f"value = {_describe_value(self.atom_inventory)}"
            )
        if any(not isinstance(entry, ClientAtomInventoryEntry) for entry in self.atom_inventory):
            raise TypeError(
                "atom_inventory contains an unexpected value, but "
                f"value = {_describe_value(self.atom_inventory)}"
            )
        identities = [
            (entry.atomic_number, entry.isotope, entry.formal_charge)
            for entry in self.atom_inventory
        ]
        if len(identities) != len(set(identities)):
            raise ValueError(
                "atom_inventory contains a duplicate identity, but "
                f"value = {_describe_value(self.atom_inventory)}"
            )

        if type(self.spectra) not in (list, tuple):
            raise TypeError(
                f"spectra must be a sequence, but value = {_describe_value(self.spectra)}"
            )
        if not self.spectra:
            raise ValueError(
                "at least one NMR spectrum is required, but "
                f"spectra = {_describe_value(self.spectra)}"
            )
        if any(not isinstance(spectrum, ClientNmrSpectrum) for spectrum in self.spectra):
            raise TypeError(
                "spectra contains an unexpected value, but "
                f"value = {_describe_value(self.spectra)}"
            )
        nuclei = [spectrum.nucleus for spectrum in self.spectra]
        if len(nuclei) != len(set(nuclei)):
            raise ValueError(
                "spectra contains a duplicate nucleus, but "
                f"value = {_describe_value(self.spectra)}"
            )

        object.__setattr__(self, "atom_inventory", tuple(sorted(
            self.atom_inventory,
            key=lambda entry: (entry.atomic_number, entry.isotope, entry.formal_charge),
        )))
        object.__setattr__(self, "spectra", tuple(sorted(
            self.spectra,
            key=lambda spectrum: ("1H", "13C").index(spectrum.nucleus),
        )))

    @classmethod
    def from_json_dict(cls, payload: Mapping[str, Any]) -> ClientNmrInput:
        """Construct semantic input with one detailed rejection and no duplicate cause."""

        try:
            return cls._from_json_dict(payload)
        except (KeyError, TypeError, ValueError) as error:
            raise ClientInputError(str(error)) from None

    @classmethod
    def _from_json_dict(cls, payload: Mapping[str, Any]) -> ClientNmrInput:
        if not isinstance(payload, Mapping):
            raise TypeError(
                f"input must be an object, but value = {_describe_value(payload)}"
            )
        if set(payload) != {"atom_inventory", "nmr"}:
            raise ValueError(
                f"input has unexpected fields, but fields = "
                f"{reprlib.repr(tuple(payload))}"
            )
        if type(payload["atom_inventory"]) is not list:
            raise TypeError(
                "atom_inventory must be an array, but "
                f"value = {_describe_value(payload['atom_inventory'])}"
            )
        nmr = payload["nmr"]
        if not isinstance(nmr, Mapping):
            raise TypeError(
                f"nmr must be an object, but value = {_describe_value(nmr)}"
            )
        return cls(
            atom_inventory=[
                ClientAtomInventoryEntry.from_json_dict(entry)
                for entry in payload["atom_inventory"]
            ],
            spectra=[
                ClientNmrSpectrum.from_json_dict(nucleus, spectrum)
                for nucleus, spectrum in nmr.items()
            ],
        )

    def as_json_dict(self) -> dict[str, Any]:
        return {
            "atom_inventory": [entry.as_json_dict() for entry in self.atom_inventory],
            "nmr": {
                spectrum.nucleus: spectrum.as_json_dict()
                for spectrum in self.spectra
            },
        }
