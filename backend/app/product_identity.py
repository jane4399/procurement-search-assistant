"""Shared product concepts and conflict checks for recall and exact matching."""
from collections import Counter
from dataclasses import dataclass
from functools import cached_property
import re

from .normalization import normalize_impa, normalize_item


# normalize_item already translates several Chinese product names and units.
_CONCEPTS = (
    ("dustpan", "Cleaning", re.compile(r"\b(?:dust ?pans?|cleaning scoops?)\b|簸箕|畚斗")),
    ("frying pan", "Galley", re.compile(r"\b(?:frying|cooking) pans?\b")),
    ("life jacket", "Safety", re.compile(r"\blife ?(?:jackets?|vests?)\b")),
    ("screwdriver", "Hardware", re.compile(r"\bscrew ?drivers?\b")),
    ("mop", "Cleaning", re.compile(r"\bmops?\b")),
    ("broom", "Cleaning", re.compile(r"\bbrooms?\b|扫把|掃把|扫帚|掃帚")),
)


def _concept(text: str) -> tuple[str, str] | None:
    return next(((name, category) for name, category, pattern in _CONCEPTS if pattern.search(text)), None)


def concept_category(product: str) -> str | None:
    concept = _concept(normalize_item(product))
    return concept[1] if concept else None


_MEASURE = re.compile(r"(?<![a-z\d./+-])[a-z./+-]*\d[a-z\d./+-]*(?: (?:mm|cm|m|in|ft|v|w|a|kg|g|lb|oz|ml|l|core)\b)?")
_ATTRIBUTES = (
    {"xs", "s", "m", "l", "xl", "xxl", "small", "medium", "large"},
    {"red", "green", "blue", "black", "white", "yellow"},
    {"steel", "aluminum", "brass", "copper", "plastic", "rubber", "wood"},
)
_MODIFIERS = {"stainless", "size", "x", "with", "for"}.union(*_ATTRIBUTES)


@dataclass(frozen=True)
class Product:
    name: str
    spec: str
    code: str

    @classmethod
    def from_row(cls, row: dict, name: str) -> "Product":
        return cls(normalize_item(row.get(name)), normalize_item(row.get("specification")),
                   normalize_impa(row.get("impa_code")))

    @property
    def text(self) -> str:
        return f"{self.name} {self.spec}".strip()

    @cached_property
    def concept(self) -> tuple[str, str] | None:
        return _concept(self.name)

    def terms(self) -> Counter[str]:
        return Counter(word for word in _MEASURE.sub(" ", self.name).split() if word not in _MODIFIERS)

    def conflicts(self, other: "Product") -> bool:
        if self.code and other.code and self.code != other.code:
            return True
        if self.spec and other.spec and self.spec != other.spec:
            return True
        if self.concept and other.concept and self.concept != other.concept:
            return True
        left, right = _MEASURE.findall(self.text), _MEASURE.findall(other.text)
        if left and right and left != right:
            return True
        words, theirs = set(self.text.split()), set(other.text.split())
        return any(words & group and theirs & group and words & group != theirs & group
                   for group in _ATTRIBUTES)
