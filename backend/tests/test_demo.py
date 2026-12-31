"""The interview demo must not import company seed rows or contact a workbook."""
from fastapi.testclient import TestClient

from app import database, main, schedule
from demo import seed


def test_isolated_demo(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("Demo cannot use live data")

    monkeypatch.setenv("PROCUREMENT_DB", str(tmp_path / "demo.db"))
    monkeypatch.delenv("PROCUREMENT_API_KEY", raising=False)
    monkeypatch.setattr(main.app.state, "demo_seed", seed, raising=False)
    monkeypatch.setattr(database, "_seed", unexpected)
    monkeypatch.setattr(schedule, "synchronize", unexpected)
    with TestClient(main.app) as client:
        state = client.get("/api/v1/state").json()
        assert state["demo"] and len(state["vendors"]) == 4 and state["mailboxActivity"] == []
        assert client.get("/api/v1/vessels").json()["can_sync"] is False
        assert client.post("/api/v1/schedule/sync").status_code == 403
        query = {"query": "stainless steel hex bolts", "quantity": 250, "vesselId": "demo", "useScheduleDate": True}
        delivery = client.post("/api/v1/assistant/ask", json={
            "question": "Check delivery", "shortcut": "delivery", "search": query,
        }).json()
        assert [row["delivery"]["status"] for row in delivery["vendors"]] == ["green", "yellow", "red"]
        assert delivery["vendors"][0]["quote"]["extra"] == 14
        tracked = client.post("/api/v1/assistant/ask", json={
            "question": "Compare", "shortcut": "compare", "trackingId": "demo",
        }).json()
        assert {row["id"] for row in tracked["vendors"]} == {"bay", "port", "dock"}
