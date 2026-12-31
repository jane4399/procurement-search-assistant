"""Optional suggestions for a human reader. Never part of import identity or facts."""
from collections import Counter
from math import hypot
import re

# Sparse character trigrams tolerate vendor shorthand and spelling variation.
_EXAMPLES = {
    "temporary shortage": ("ran out of these", "nothing left on the shelf", "shelves are empty",
                           "waiting for the next shipment", "zero units on hand"),
    "outside the catalog": ("not part of our range", "we dropped this line", "not in our catalog",
                            "no longer in our product line"),
    "special sourcing": ("can bring these in from our distributor", "can order from the manufacturer",
                         "can get them from our factory"),
}


def _vector(text: str) -> dict[str, float]:
    padded = f" {text} "
    counts = Counter(padded[i:i+3] for i in range(len(padded)-2))
    length = hypot(*counts.values())
    return {gram: n / length for gram, n in counts.items()}


_INDEX = {label: [_vector(x) for x in examples] for label, examples in _EXAMPLES.items()}


def _hint(line: str) -> str | None:
    if "?" in line or re.search(r"\b(?:could|maybe|might|may|if|never|cannot|previously|was|were|"
                                r"don't|can't)\b|\bnot (?!part of|in our catalog)", line):
        return None
    vector = _vector(line)
    scores = []
    for label, examples in _INDEX.items():
        score = max(sum(weight * vector.get(gram, 0) for gram, weight in example.items()) for example in examples)
        scores.append((score, label))
    (score, topic), (other, _), *_ = sorted(scores, reverse=True)
    return topic if score >= 0.65 and score - other >= 0.15 else None


def for_review(observation: dict) -> dict:
    """Run on display only. Preserve all evidence, including the original unknown result."""
    if observation.get("result") is not None:
        return observation
    text = observation.get("evidence_text", "").casefold().replace("’", "'")
    flags = [msg for msg in observation.get("issues", []) if not msg.startswith("No explicit")]
    if len(text) > 1500 or "?" in text or any("stock" in msg.lower() for msg in flags):
        return observation
    phrases = [s.strip() for s in re.split("[;\n|]", text)]
    matches = [(line, topic) for line in phrases if 8 <= len(line) <= 200 and
               not re.match(r"^(product|description|item|impa)\b", line) and (topic := _hint(line))]
    if len(matches) != 1:
        return observation
    line, topic = matches[0]
    hint = f"Review hint: “{line}” resembles {topic} wording. Verify with the vendor."
    return observation | {"issues": [*observation.get("issues", []), hint], "confidence": "review"}
