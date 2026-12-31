"""Bounded Unicode token matching. Cache text comparisons, never vendor decisions."""
from collections import Counter
from functools import lru_cache

from rapidfuzz.distance import OSA

from .normalization import normalize_item


def engine_status() -> dict[str, object]:
    # The legacy fields refer to the application's retired shared-library ABI.
    return {"engine": "rapidfuzz", "algorithm": "unicode-osa-token-trigram-v1",
            "native_available": False, "abi_version": None, "load_error": None}


def _edit(a: str, b: str) -> float:
    return 1.0 - OSA.distance(a, b) / max(len(a), len(b), 1)


@lru_cache(maxsize=2048)
def _grams(value: str, width: int) -> Counter[str]:
    return Counter(value[i:i + width] for i in range(len(value) - width + 1))


def _trigram(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    width = min(3, len(a), len(b))
    ca, cb = _grams(a, width), _grams(b, width)
    return 2.0 * sum((ca & cb).values()) / (len(a) + len(b) - 2 * width + 2)


def _numeric(token: str) -> bool:
    return any("0" <= char <= "9" for char in token)


def _token_similarity(query: str, text: str) -> float:
    if not query or not text:
        return 0.0
    if query == text:
        return 1.0
    qt, tt = query.split(), text.split()
    used: set[int] = set()
    coverage, missing_numeric = 0.0, False
    for q in qt:
        best, index = 0.0, -1
        for j, t in enumerate(tt):
            if j in used:
                continue
            similarity = 1.0 if q == t else 0.0 if _numeric(q) or _numeric(t) else 0.65 * _edit(q, t) + 0.35 * _trigram(q, t)
            if similarity == 1.0:
                best, index = similarity, j
                break
            if similarity > best:
                best, index = similarity, j
        if best >= 0.45 and index >= 0:
            used.add(index)
            coverage += best
        if _numeric(q) and best < 1.0:
            missing_numeric = True
    coverage /= len(qt)
    result = 0.70 * coverage + 0.20 * _trigram(query, text) + 0.10 * _edit(query, text)
    if coverage == 1.0:
        result = max(result, 0.94)
    if missing_numeric:
        result = min(result, 0.55)
    return max(0.0, min(1.0, result))


def fuzzy_similarity(query: str, text: str) -> float:
    """Asymmetric query-to-document relevance in [0, 1], not probability.

    Inputs are conservatively normalized; explicit errors are preferable to silent truncation of specs.
    """
    query, text = normalize_item(query), normalize_item(text)
    if len(query) > 512 or len(text) > 2048 or len(query.split()) > 256 or len(text.split()) > 256:
        raise ValueError("Fuzzy input exceeds 512 query / 2048 document characters or 256 tokens")
    qbytes, tbytes = query.encode("utf-8"), text.encode("utf-8")
    if len(qbytes) > 8192 or len(tbytes) > 8192:
        raise ValueError("Fuzzy input exceeds 8192 UTF-8 bytes")
    return _token_similarity(query, text)


def _chunks(text: str, limit: int) -> list[str]:
    chunks, words, length = [], [], 0
    for word in text.split():
        if len(word) > limit:
            raise ValueError("A product token exceeds the search input limit")
        if words and (length + len(word) + 1 > limit or len(words) >= 256):
            chunks.append(" ".join(words))
            words, length = [], 0
        words.append(word)
        length += len(word) + 1
    if words:
        chunks.append(" ".join(words))
    return chunks


@lru_cache(maxsize=4096)
def similarity(query: str, candidate: str) -> float:
    if not query or not candidate:
        return 0.0
    # Valid API query + specification can exceed the matcher's 512-character
    # query bound. Score all chunks instead of silently discarding dimensions.
    queries, documents = _chunks(query, 512), _chunks(candidate, 2048)
    weighted = sum(max(float(fuzzy_similarity(part, document)) for document in documents) * len(part.split()) for part in queries)
    return max(0.0, min(1.0, weighted / len(query.split())))
