"""Conservative, deterministic item normalization (no lossy product stemming).

Dimensions, material grades, and model numbers are retained. These functions
normalize representation, not product equivalence: 316 must never become 304.
"""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

MAX_INPUT_CHARS = 8192
_UNIT_ALIASES = {
    "ea": "ea", "each": "ea", "pc": "ea", "pcs": "ea", "piece": "ea", "pieces": "ea",
    "cs": "cs", "case": "cs", "cases": "cs", "ctn": "cs", "carton": "cs", "cartons": "cs",
    "pk": "pk", "pack": "pk", "packs": "pk", "pkg": "pk", "package": "pk", "packages": "pk",
    "bx": "bx", "box": "bx", "boxes": "bx", "dz": "dz", "dozen": "dz",
    "pr": "pr", "pair": "pr", "pairs": "pr", "set": "set", "sets": "set",
    "kg": "kg", "kgs": "kg", "kilogram": "kg", "kilograms": "kg",
    "g": "g", "gram": "g", "grams": "g", "lb": "lb", "lbs": "lb", "pound": "lb", "pounds": "lb",
    "l": "l", "ltr": "l", "liter": "l", "liters": "l", "litre": "l", "litres": "l",
    "ml": "ml", "milliliter": "ml", "milliliters": "ml",
    "mm": "mm", "millimeter": "mm", "millimeters": "mm", "millimetre": "mm", "millimetres": "mm",
    "cm": "cm", "centimeter": "cm", "centimeters": "cm", "centimetre": "cm", "centimetres": "cm",
    "m": "m", "meter": "m", "meters": "m", "metre": "m", "metres": "m",
    "in": "in", "inch": "in", "inches": "in", '"': "in", "″": "in",
    "ft": "ft", "foot": "ft", "feet": "ft", "'": "ft", "′": "ft",
}
_UNIT_PATTERN = "|".join(sorted((re.escape(u) for u in _UNIT_ALIASES if u.isalpha()), key=len, reverse=True))
_CHINESE_ALIASES = {
    "不锈钢": " stainless steel ", "不銹鋼": " stainless steel ",
    "平底锅": " frying pan ", "平底鍋": " frying pan ",
    "螺丝刀": " screwdriver ", "螺絲刀": " screwdriver ",
    "救生衣": " life jacket ", "清洁剂": " detergent ", "清潔劑": " detergent ",
    "螺丝": " screw ", "螺絲": " screw ", "螺栓": " bolt ", "手套": " glove ",
    "拖把": " mop ", "电缆": " cable ", "電纜": " cable ",
    "毫米": " mm ", "厘米": " cm ", "公斤": " kg ", "千克": " kg ",
    "英寸": " in ", "个": " ea ", "個": " ea ", "箱": " cs ",
}
_FRACTIONS = {"¼": "1/4", "½": "1/2", "¾": "3/4", "⅛": "1/8", "⅜": "3/8", "⅝": "5/8", "⅞": "7/8"}


def _text(value: object) -> str:
    if value is None:
        return ""
    result = str(value)
    if len(result) > MAX_INPUT_CHARS:
        raise ValueError(f"Input exceeds {MAX_INPUT_CHARS} characters")
    return result


def normalize_unit(value: object) -> str:
    """Canonicalize a unit without converting its physical quantity."""
    value = unicodedata.normalize("NFKC", _text(value)).casefold().strip().rstrip(".")
    return _UNIT_ALIASES.get(value, value)


def normalize_impa(value: object) -> str:
    """Return a six-digit IMPA code, or an empty string for invalid input.

    Leading zeroes are significant. This deliberately does not strip arbitrary
    characters and accidentally turn a model number into an IMPA code.
    """
    value = unicodedata.normalize("NFKC", _text(value)).strip()
    value = re.sub(r"^impa\s*(?:code)?\s*[:#-]?\s*", "", value, flags=re.I)
    if not re.fullmatch(r"[0-9][0-9\s-]*", value):
        return ""
    code = re.sub(r"[\s-]", "", value)
    return code if len(code) == 6 else ""


def normalize_item(value: object) -> str:
    """NFKC + casefold + bounded vocabulary/units, preserving specifications."""
    return _normalize_item(_text(value))


@lru_cache(maxsize=4096)
def _normalize_item(value: str) -> str:
    for fraction, ascii_fraction in _FRACTIONS.items():
        value = value.replace(fraction, " " + ascii_fraction)
    value = unicodedata.normalize("NFKC", value).casefold().replace("⁄", "/")
    for source, target in _CHINESE_ALIASES.items():
        value = value.replace(source, target)
    value = re.sub(r"(?<=\d)\s*[\"″]", " in ", value)
    value = re.sub(r"(?<=\d)\s*['′]", " ft ", value)
    value = value.replace("×", " x ").replace("✕", " x ")
    value = re.sub(r"(?<=\d)\s*x\s*(?=\d)", " x ", value)
    value = re.sub(r"\bss\s*[- ]?\s*(304|316|316l)\b", r"stainless steel \1", value)
    value = re.sub(r"\b(?:s/s|s\.s\.)\b", " stainless steel ", value)
    value = re.sub(r"\bskillets?\b", "frying pan", value)
    value = re.sub(r"\b(?:stainless[-\s]+steel)\b", "stainless steel", value)
    # Split numeric quantity from known units, not model tokens such as M12.
    value = re.sub(rf"(?<=\d)({_UNIT_PATTERN})\b", r" \1", value)
    # Keep decimal points, fractions, and numeric signs; other punctuation
    # separates words. A -20 degree rating must not normalize to +20.
    value = re.sub(r"(?<!\d)\.|\.(?!\d)", " ", value)
    value = re.sub(r"(?<=\w)[+-]|[+-](?!\d)", " ", value)
    value = re.sub(r"[^\w\s./%+-]", " ", value, flags=re.UNICODE)
    value = value.replace("_", " ")
    return " ".join(normalize_unit(token) for token in value.split())


normalize_item_name = normalize_item
