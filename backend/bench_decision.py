"""Synthetic CPU-only smoke benchmark. Run from the repository root with the backend Python."""
from datetime import datetime, timezone, timedelta
from statistics import median
from time import perf_counter

from app import decisions, ranking


def run():
    now = datetime.now(timezone.utc)
    vendors = [{"id": str(i), "name": f"Test {i}", "registered": True, "categories": ["Hardware"]}
               for i in range(100)]
    form = {"query": "hex bolt", "category": "Hardware", "unit": "EA", "quantity": 250,
            "dueDate": (now.date() + timedelta(days=3)).isoformat(), "destination": "Demo Port"}
    cases = [{"id": str(i), "query": "hex bolt" if i % 3 == 0 else "deck brush", "specification": "",
              "impa_code": "", "category": "Hardware", "created_at": (now - timedelta(days=i)).isoformat()}
             for i in range(300)]
    events = [{"vendor_id": str(i % 100), "id": f"p{i}", "case_id": str(i % 300),
               "product_description": cases[i % 300]["query"], "result": "Bought", "quantity": 250, "unit": "EA",
               "category": "Hardware", "currency": "USD", "actual_price": 15, "pack_size": 24, "pack_unit": "EA/CS",
               "observed_at": (now - timedelta(days=i // 100)).isoformat()} for i in range(3000)]
    durations = {"ranking": [], "brief": []}
    for sample in range(21):
        start = perf_counter()
        rows = ranking.rank_vendors(vendors, events, form, now=now)
        scored = perf_counter()
        answer = decisions.assess(rows, events, cases, form, now=now, tracked=False, deadline=form["dueDate"])
        end = perf_counter()
        assert len(rows) == 100 and len(answer.cases) == 3 and answer.next is not None
        if sample:
            durations["ranking"].append((scored - start) * 1000)
            durations["brief"].append((end - scored) * 1000)
    for stage, values in durations.items():
        print(f"{stage} (20 warm samples) median={median(values):.2f}ms p95={sorted(values)[18]:.2f}ms")


if __name__ == "__main__":
    run()
