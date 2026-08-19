"""
Read ordered categorical vocabularies stored with generated datasets.

Dataset category ids are positions in an ordered value list. The ordered list
is the source of truth; reverse lookup is derived from it so nullable values do
not depend on lossy JSON object keys.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from magnet.utils.misc import Require

CategoryValue = str | None


@dataclass(frozen=True, slots=True)
class CategoricalVocabulary:
    """Map exact string-or-null category values to contiguous integer ids."""

    id_to_value: tuple[CategoryValue, ...]

    def __post_init__(self) -> None:
        class_name = self.__class__.__name__

        Require(type(self.id_to_value) is tuple) | TypeError(
            f"{class_name}: expected tuple, but {type(self.id_to_value) = }",
        )

        Require(bool(self.id_to_value)) | ValueError(
            f"{class_name}: vocabulary must not be empty",
        )

        for value in self.id_to_value:
            Require((value is None) or (type(value) is str)) | TypeError(
                f"{class_name}: expected str or None, but {value = }",
            )

        Require(len(set(self.id_to_value)) == len(self.id_to_value)) | ValueError(
            f"{class_name}: duplicate category values",
        )

    @classmethod
    def from_json(cls, path: Path) -> CategoricalVocabulary:
        """
        Load the ordered category values from a dataset vocabulary artifact.

        The existing artifact schema calls the ordered values `id_to_label`.
        Its persisted `label_to_id` map is intentionally ignored because it is
        redundant and JSON cannot represent `None` as an object key.

        Args:
            path: Vocabulary JSON containing an `id_to_label` list.

        Returns:
            Vocabulary whose category ids are positions in that list.
        """

        class_name = cls.__name__

        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            raise ValueError(f"{class_name}: invalid JSON, but {path = }") from error

        Require(type(payload) is dict) | TypeError(f"{class_name}: expected JSON object, but {path = }")
        Require("id_to_label" in payload) | KeyError(f"{class_name}: missing 'id_to_label', but {path = }")

        id_to_value = payload["id_to_label"]

        Require(type(id_to_value) is list) | TypeError(f"{class_name}: expected 'id_to_label' list, but {path = }")

        return cls(id_to_value=tuple(id_to_value))

    def __len__(self) -> int:
        return len(self.id_to_value)

    def id_for(self, value: CategoryValue) -> int:
        """Return the category id for one exact value."""

        Require((value is None) or (type(value) is str)) | TypeError(f"{value = }")

        try:
            return self.id_to_value.index(value)
        except ValueError as error:
            raise KeyError(f"{self.__class__.__name__}: {value = } ∉ vocabulary") from error

    def value_for(self, category_id: int) -> CategoryValue:
        """Return the category value at one integer id."""

        Require(type(category_id) is int) | TypeError(f"{category_id = }")
        Require(0 <= category_id < len(self)) | IndexError(f"{category_id = }")

        return self.id_to_value[category_id]
