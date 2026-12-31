"""Read-only case recall. Alias and text matches never establish commercial identity."""
from collections import Counter
from datetime import datetime, timezone
import math

from .normalization import normalize_impa, normalize_item
from .product_identity import Product


def _tfidf(terms: Counter, frequency: Counter, count: int) -> dict[str, float]:
    weights = {term: times * (1 + math.log((count + 1) / (frequency[term] + 1)))
               for term, times in terms.items()}
    norm = math.hypot(*weights.values())
    return {term: weight / norm for term, weight in weights.items()}


def _observed(event: dict) -> datetime:
    try:
        stamp = datetime.fromisoformat(event.get("observed_at") or event.get("created_at") or "")
    except ValueError:
        stamp = datetime.min
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def retrieve_cases(form: dict, cases: list[dict], outcomes: list[dict], *, limit=3) -> list[dict]:
    """Rank by match strength, TF-IDF cosine and recency. Only cite linked contacts."""
    wanted = Product(normalize_item(form.get("query")), normalize_item(form.get("specification")),
                      normalize_impa(form.get("impaCode")))
    if limit <= 0 or not (wanted.name or wanted.code):
        return []

    documents = []
    frequency = Counter()
    for row in cases:
        product = Product.from_row(row, "query")
        if wanted.conflicts(product):
            continue
        words = product.terms()
        documents.append((row, product, words))
        frequency.update(words.keys())

    query = _tfidf(wanted.terms(), frequency, len(documents))
    ranked = []
    for row, product, words in documents:
        vector = _tfidf(words, frequency, len(documents))
        cosine = sum(weight * vector.get(word, 0) for word, weight in query.items())
        shared = query.keys() & words.keys()
        if wanted.code and wanted.code == product.code:
            strength, match, reason = 4, "impa", f"Same IMPA code {wanted.code}."
        elif wanted.name and wanted.text == product.text:
            strength, match, reason = 3, "exact", "Same normalized product description."
        elif wanted.concept and wanted.concept == product.concept:
            strength, match, reason = 2, "semantic", f"Related name for {wanted.concept[0]}."
        elif not (wanted.concept or product.concept) and cosine >= 0.5 and len(shared) >= min(2, len(query)):
            strength, match, reason = 1, "lexical", "Shared product terms: " + ", ".join(sorted(shared))
        else:
            continue
        label = " · ".join(filter(None, (row["query"], row["specification"])))
        hit = {"caseId": row["id"], "product": label or f"IMPA {product.code}",
               "category": row["category"], "date": row["created_at"][:10],
               "match": match, "reason": reason, "contacts": []}
        ranked.append(((strength, cosine, row["created_at"], row["id"]), hit, product))

    selected = {hit["caseId"]: (hit, product) for _, hit, product in sorted(ranked, reverse=True)[:limit]}
    if not selected:
        return []
    latest = {}
    for event in outcomes:
        case_id = event.get("case_id")
        if case_id not in selected:
            continue
        observed = Product.from_row(event, "product_description")
        if wanted.conflicts(observed) or selected[case_id][1].conflicts(observed):
            continue
        key = (case_id, event["vendor_id"])
        stamp = _observed(event)
        if key not in latest or stamp > latest[key][0]:
            latest[key] = (stamp, event["result"])
    for (case_id, vendor_id), (_, result) in latest.items():
        selected[case_id][0]["contacts"].append({"vendorId": vendor_id, "result": result})
    return [hit for hit, _ in selected.values()]
