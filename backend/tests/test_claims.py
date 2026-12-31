"""Buyer coordination through the public REST API, using only offline demo data."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from threading import Barrier
import time

from fastapi.testclient import TestClient
import pytest

from app import main
from demo import seed

ITEM = "/api/v1/tracking/demo"
BAY = ITEM + "/vendors/bay"
CLAIM = BAY + "/claim"
ORIGIN = "http://127.0.0.1"
PASSWORD = "isolated demo password"


@pytest.fixture
def demo(tmp_path, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_DB", str(tmp_path / "claims.db"))
    monkeypatch.delenv("PROCUREMENT_API_KEY", raising=False)
    monkeypatch.delenv("PROCUREMENT_ALLOWED_ORIGINS", raising=False)
    monkeypatch.setattr(main.app.state, "demo_seed", seed, raising=False)


@pytest.fixture
def browsers(demo):
    # A single lifespan seeds the demo once; the two browsers have separate cookie jars.
    with TestClient(main.app, base_url="https://testserver") as first, \
            closing(TestClient(main.app, base_url="https://testserver")) as second:
        yield first, second


def local_client():
    return TestClient(main.app, base_url=ORIGIN, client=("127.0.0.1", 5000), headers={"Origin": ORIGIN})


@pytest.fixture
def admin(demo, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_AUTH_REQUIRED", "1")
    monkeypatch.setenv("PROCUREMENT_ALLOW_LOCAL_AUTH", "1")
    with local_client() as client:
        setup = client.post("/api/v1/auth/setup", json={
            "username": "admin", "displayName": "Manager", "password": PASSWORD,
        })
        assert setup.status_code == 200, setup.text
        yield client


def join(admin, browser, name, role="editor"):
    invitation = admin.post("/api/v1/auth/invites", json={
        "username": name.lower(), "displayName": name, "role": role,
    })
    assert invitation.status_code == 200, invitation.text
    accepted = browser.post("/api/v1/auth/accept-invite", json={
        "token": invitation.json()["token"], "password": PASSWORD,
    })
    assert accepted.status_code == 200, accepted.text


@pytest.fixture
def editors(admin):
    with closing(local_client()) as alice, closing(local_client()) as boris:
        join(admin, alice, "Alice")
        join(admin, boris, "Boris")
        yield alice, boris


def contact(client, vendor_id="bay"):
    detail = client.get(ITEM).json()
    return next(row for row in detail["vendors"] if row["vendor_id"] == vendor_id)


def test_anonymous_claim_belongs_only_to_the_claiming_browser(browsers):
    first, second = browsers
    assert "set-cookie" not in first.get(ITEM).headers
    response = first.put(CLAIM, json={"claim": True, "expectedVersion": 1})
    assert response.status_code == 200, response.text
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=strict" in cookie
    mine = contact(first)["claim"]
    assert mine["mine"] is True
    assert contact(second)["claim"] == {
        "mine": False, "ownerName": "Another buyer", "expiresAt": mine["expiresAt"],
    }
    assert second.put(CLAIM, json={"claim": False, "expectedVersion": 2}).status_code == 409
    assert first.put(CLAIM, json={"claim": False, "expectedVersion": 2}).status_code == 200
    assert contact(second)["claim"] is None


def test_checklist_keeps_claimed_vendors_visible_but_recommends_another_buyer_a_different_contact(browsers):
    first, second = browsers
    detail = second.get(ITEM).json()
    recommended = detail["brief"]["next"]["vendorId"]
    claimed = first.put(f"{ITEM}/vendors/{recommended}/claim", json={"claim": True, "expectedVersion": 1})
    assert claimed.status_code == 200
    assert first.get(ITEM).json()["brief"]["next"]["vendorId"] == recommended
    refreshed = second.get(ITEM).json()
    assert refreshed["brief"]["next"]["vendorId"] != recommended
    assert refreshed["untried_count"] == detail["untried_count"] == 3
    assert contact(second, recommended)["claim"]["mine"] is False


def test_finding_backups_cannot_reintroduce_another_buyers_claim(browsers):
    first, second = browsers

    def backups():
        response = second.post("/api/v1/assistant/ask", json={
            "question": "Find backups", "shortcut": "alternatives", "trackingId": "demo",
        })
        assert response.status_code == 200, response.text
        return [row["id"] for row in response.json()["vendors"]]

    options = backups()
    assert options
    vendor_id = options[0]
    claim = first.put(f"{ITEM}/vendors/{vendor_id}/claim", json={"claim": True, "expectedVersion": 1})
    assert claim.status_code == 200
    assert vendor_id not in backups()


def test_tracked_assistant_compares_only_available_candidates_for_the_requesting_buyer(browsers):
    first, second = browsers
    assert first.put(CLAIM, json={"claim": True, "expectedVersion": 1}).status_code == 200

    def compared(client):
        response = client.post("/api/v1/assistant/ask", json={
            "question": "Compare", "shortcut": "compare", "trackingId": "demo",
        })
        assert response.status_code == 200, response.text
        return {row["id"] for row in response.json()["vendors"]}

    assert compared(first) == {"bay", "port", "dock"}
    assert compared(second) == {"port", "dock"}
    assert first.put(CLAIM, json={"claim": False, "expectedVersion": 2}).status_code == 200
    assert compared(second) == {"bay", "port", "dock"}


def test_scoped_search_hides_only_other_buyers_claims_and_tried_candidates(browsers):
    first, second = browsers
    assert first.put(CLAIM, json={"claim": True, "expectedVersion": 1}).status_code == 200

    def results(client, **scope):
        response = client.post("/api/v1/search", json={"query": "stainless steel hex bolts", **scope})
        assert response.status_code == 200, response.text
        return {vendor["id"] for vendor in response.json()["vendors"]}

    assert {"harbor", "bay"} <= results(second)
    assert {"bay", "port"} <= results(first, excludeTriedFor="demo")
    available = results(second, excludeTriedFor="demo")
    assert "port" in available and "bay" not in available and "harbor" not in available


def test_same_vendor_on_another_line_and_other_vendors_remain_independent(browsers):
    first, second = browsers
    assert first.put(CLAIM, json={"claim": True, "expectedVersion": 1}).status_code == 200
    line = second.post("/api/v1/tracking", json={
        "usoNumber": "USO-DEMO", "itemNumber": "002", "query": "bolts", "candidateVendorIds": ["bay"],
    })
    assert line.status_code == 201
    other_bay = f"/api/v1/tracking/{line.json()['item']['id']}/vendors/bay"
    for vendor in [ITEM + "/vendors/port", other_bay]:
        claim = second.put(vendor + "/claim", json={"claim": True, "expectedVersion": 1})
        assert claim.status_code == 200
        assert claim.json()["vendor"]["claim"]["mine"] is True
    assert second.put(other_bay, json={"tried": True, "expectedVersion": 2}).status_code == 200
    assert contact(first)["claim"]["mine"] is True
    assert contact(second, "port")["claim"]["mine"] is True
    assert contact(second)["tried"] is False


def test_exact_fifteen_minute_expiry_frees_untried_vendor_for_another_editor(editors, monkeypatch):
    alice, boris = editors
    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    response = alice.put(CLAIM, json={"claim": True, "expectedVersion": 1})
    expires = response.json()["vendor"]["claim"]["expiresAt"]
    assert datetime.fromisoformat(expires) == datetime.fromtimestamp(now + 900, timezone.utc)
    now += 899
    assert boris.put(CLAIM, json={"claim": True, "expectedVersion": 2}).status_code == 409
    now += 1
    expired = contact(boris)
    assert expired["claim"] is None and not expired["tried"] and expired["tried_at"] is None
    reclaimed = boris.put(CLAIM, json={"claim": True, "expectedVersion": expired["version"]})
    assert reclaimed.status_code == 200
    assert contact(alice)["claim"]["ownerName"] == "Boris"
    assert alice.put(BAY, json={"tried": True, "expectedVersion": 2}).status_code == 409
    assert not contact(boris)["tried"]


def test_owner_marking_tried_clears_the_claim_and_prevents_reclaiming(editors):
    alice, boris = editors
    assert alice.put(CLAIM, json={"claim": True, "expectedVersion": 1}).status_code == 200
    tried = alice.put(BAY, json={"tried": True, "result": "No response", "expectedVersion": 2})
    assert tried.status_code == 200
    assert tried.json()["vendor"]["claim"] is None
    saved = contact(boris)
    assert saved["claim"] is None and saved["version"] == 3
    assert saved["tried"] and saved["result"] == "No response"
    assert boris.put(CLAIM, json={"claim": True, "expectedVersion": 3}).status_code == 409
    assert contact(alice) == saved


def test_owner_release_frees_the_vendor_but_does_not_revive_stale_edits(admin):
    assert admin.put(CLAIM, json={"claim": True, "expectedVersion": 1}).status_code == 200
    stale = admin.put(CLAIM, json={"claim": False, "expectedVersion": 1})
    assert stale.status_code == 409
    assert stale.json()["detail"]["current"]["claim"]["mine"] is True
    released = admin.put(CLAIM, json={"claim": False, "expectedVersion": 2})
    assert released.status_code == 200
    assert released.json()["vendor"]["version"] == 3
    assert admin.put(BAY, json={"tried": True, "expectedVersion": 1}).status_code == 409
    assert admin.put(CLAIM, json={"claim": True, "expectedVersion": 1}).status_code == 409
    saved = contact(admin)
    assert saved["claim"] is None and saved["tried"] is False and saved["version"] == 3


def test_concurrent_editors_only_one_claims_the_same_contact_revision(editors):
    barrier = Barrier(2)

    def claim(editor):
        barrier.wait(timeout=5)
        return editor.put(CLAIM, json={"claim": True, "expectedVersion": 1})

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(claim, editors))
    statuses = [response.status_code for response in responses]
    assert sorted(statuses) == [200, 409]
    winner, loser = statuses.index(200), statuses.index(409)
    saved = responses[winner].json()["vendor"]
    assert saved["version"] == 2 and saved["tried"] is False
    assert saved["claim"]["ownerName"] == ("Alice", "Boris")[winner]
    assert saved["claim"]["mine"] is True
    conflict = responses[loser].json()["detail"]
    assert conflict["code"] == "version_conflict"
    assert conflict["current"]["version"] == 2
    assert conflict["current"]["claim"] == saved["claim"] | {"mine": False}
    assert contact(editors[loser])["claim"] == conflict["current"]["claim"]


@pytest.mark.parametrize(("url", "edit"), [
    (CLAIM, {"claim": False}), (CLAIM, {"claim": True}),
    (BAY, {"tried": True, "result": "No response"}), (BAY, {"tried": False}),
])
def test_another_editor_cannot_change_a_claimed_vendor_even_on_the_latest_version(editors, url, edit):
    alice, boris = editors
    assert alice.put(CLAIM, json={"claim": True, "expectedVersion": 1}).status_code == 200
    before = contact(boris)
    denied = boris.put(url, json=edit | {"expectedVersion": before["version"]})
    assert denied.status_code == 409
    current = denied.json()["detail"]["current"]
    assert current["claim"] == before["claim"]
    assert contact(boris) == before


def test_viewer_can_see_claims_but_cannot_claim_or_release(admin):
    with closing(local_client()) as viewer:
        join(admin, viewer, "Vera", role="viewer")
        assert viewer.get(ITEM).json()["can_edit"] is False
        acquire = {"claim": True, "expectedVersion": 1}
        assert viewer.put(CLAIM, json=acquire).status_code == 403
        assert admin.put(CLAIM, json=acquire).status_code == 200
        assert contact(viewer)["claim"]["ownerName"] == "Manager"
        assert viewer.put(CLAIM, json={"claim": False, "expectedVersion": 2}).status_code == 403
        assert contact(admin)["claim"]["mine"] is True


@pytest.mark.parametrize(("fields", "status"), [
    ({}, 428),
    ({"expectedVersion": 1, "ownerName": "Manager"}, 422),
    ({"expectedVersion": 1, "ownerId": "someone-else"}, 422),
])
def test_claim_requires_version_and_rejects_client_supplied_ownership(browsers, fields, status):
    first, second = browsers
    rejected = first.put(CLAIM, json={"claim": True, **fields})
    assert rejected.status_code == status
    assert "set-cookie" not in rejected.headers
    assert contact(second)["version"] == 1
    assert contact(second)["claim"] is None
