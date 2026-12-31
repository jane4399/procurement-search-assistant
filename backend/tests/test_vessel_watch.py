"""Schedule-to-tracking behavior through the REST API, with synthetic workbooks only."""
from datetime import datetime, timedelta
from io import BytesIO

from fastapi.testclient import TestClient
from openpyxl import Workbook
import pytest

from app import database, main, schedule


TRACKING = "/api/v1/tracking"
SYNC = "/api/v1/schedule/sync"
ITEM = {"usoNumber": "USO-7", "itemNumber": "03", "query": "bolts", "candidateVendorIds": []}
ORIGINAL = ("Test Star", "Houston", "2030-10-15")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_DB", str(tmp_path / "watch.db"))
    monkeypatch.delenv("PROCUREMENT_API_KEY", raising=False)
    monkeypatch.delenv("PLANNING_SOURCE_URL", raising=False)
    monkeypatch.setattr(database, "_seed", lambda db: None)
    with TestClient(main.app) as api:
        yield api


@pytest.fixture
def publish(client, monkeypatch):
    def sync(*rows):
        book = Workbook()
        sheet = book.active
        sheet.title = "OCT 2030"
        sheet.append(["VESSEL", "DESTINATION", "DATE"])
        for row in rows:
            sheet.append(row)
        data = BytesIO()
        book.save(data)
        book.close()
        monkeypatch.setattr(schedule, "download_workbook", data.getvalue)
        assert client.post(SYNC).status_code == 200
        return client.get("/api/v1/vessels?upcoming=false").json()["vessels"]
    return sync


def selection(row):
    return {"vesselId": row["id"], "snapshotId": row["snapshot_id"]}


def create(client, **options):
    response = client.post(TRACKING, json=ITEM | options)
    assert response.status_code == 201
    return TRACKING + "/" + response.json()["item"]["id"]


def test_tracking_a_schedule_row_keeps_its_source_and_deadline(client, publish):
    row, = publish(ORIGINAL)
    url = create(client, **selection(row))
    detail = client.get(url).json()
    item, watch = detail["item"], detail["watch"]
    assert (item["vessel_name"], item["destination"], item["due_date"]) == ("Test Star", "Houston", "2030-10-15")
    assert (watch["status"], watch["version"], watch["manualDueDate"]) == ("current", 1, "")
    assert watch["confirmed"] == {
        "id": row["id"], "snapshot_id": row["snapshot_id"], "name": "Test Star", "destination": "Houston",
        "schedule_date": "2030-10-15", "date_kind": "planned_delivery", "source_sheet": "OCT 2030", "source_row": 2,
    }


def test_a_new_date_is_only_a_proposal_until_explicitly_confirmed(client, publish):
    original, = publish(ORIGINAL)
    url = create(client, **selection(original))
    before = client.get(url).json()["item"]
    changed, = publish(("Test Star", "Houston", "2030-10-12"))
    listed, = client.get(TRACKING).json()["items"]
    detail = client.get(url).json()
    for watch in (listed["watch"], detail["watch"]):
        assert watch["status"] == "changed"
        assert watch["confirmed"]["schedule_date"] == "2030-10-15"
        assert watch["proposed"]["schedule_date"] == "2030-10-12"
        assert selection(watch["proposed"]) == selection(changed)
    assert detail["item"] == before
    assert client.put(url + "/vessel", json=selection(changed) | {"expectedVersion": 1}).status_code == 200
    saved = client.get(url).json()
    assert saved["item"]["due_date"] == "2030-10-12"
    assert (saved["watch"]["status"], saved["watch"]["version"]) == ("current", 2)


def test_review_queue_finds_older_lines_before_paginating_and_clears_on_confirmation(client, publish):
    row, = publish(ORIGINAL)
    url = create(client, **selection(row))
    create(client, usoNumber="USO-8", vesselName="Test Star")  # free text is not a link
    change, = publish(("Test Star", "Houston", "2030-10-12"))
    page = client.get(TRACKING, params={"limit": 1}).json()
    assert page["total"] == 2 and page["review_count"] == 1
    queue = client.get(TRACKING, params={"limit": 1, "reviewOnly": True}).json()
    assert queue["total"] == 1 and queue["items"][0]["uso_number"] == "USO-7"
    assert client.get(TRACKING, params={"q": "USO-8", "reviewOnly": True}).json()["total"] == 0
    assert client.put(url + "/vessel", json=selection(change) | {"expectedVersion": 1}).status_code == 200
    assert client.get(TRACKING, params={"reviewOnly": True}).json()["items"] == []


def test_manual_deadline_survives_an_earlier_date_then_a_delay(client, publish):
    row, = publish(ORIGINAL)
    url = create(client, dueDate="2030-10-14", **selection(row))
    assert client.get(url).json()["item"]["due_date"] == "2030-10-14"
    for version, day, expected in [(1, "2030-10-10", "2030-10-10"), (2, "2030-10-19", "2030-10-14")]:
        row, = publish(("Test Star", "Houston", day))
        assert client.put(url + "/vessel", json=selection(row) | {"expectedVersion": version}).status_code == 200
        detail = client.get(url).json()
        assert detail["item"]["due_date"] == expected
        assert detail["watch"]["confirmed"]["schedule_date"] == day
        assert detail["watch"]["manualDueDate"] == "2030-10-14"


def test_a_new_snapshot_invalidates_an_open_selection_even_if_the_row_id_survives(client, publish):
    row, = publish(ORIGINAL)
    url = create(client, **selection(row))
    proposed = ("Test Star", "Houston", "2030-10-12")
    viewed, = publish(proposed)
    latest, _ = publish(proposed, ("Other", "Osaka", "2030-10-21"))
    assert latest["id"] == viewed["id"] and latest["snapshot_id"] != viewed["snapshot_id"]
    assert client.put(url + "/vessel", json=selection(viewed) | {"expectedVersion": 1}).status_code == 409
    assert client.get(url).json()["item"]["due_date"] == "2030-10-15"
    assert client.put(url + "/vessel", json=selection(latest) | {"expectedVersion": 1}).status_code == 200


def test_another_buyers_confirmation_cannot_be_overwritten_from_an_old_version(client, publish):
    original, other = publish(ORIGINAL, ("Test Star", "Osaka", "2030-10-17"))
    url = create(client, **selection(original))
    assert client.put(url + "/vessel", json=selection(other)).status_code == 428
    assert client.put(url + "/vessel", json=selection(other) | {"expectedVersion": 1}).status_code == 200
    conflict = client.put(url + "/vessel", json=selection(original) | {"expectedVersion": 1})
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["current"]["version"] == 2
    detail = client.get(url).json()
    assert detail["watch"]["status"] == "current"
    assert detail["item"]["destination"] == "Osaka"
    assert client.get(TRACKING, params={"q": "osaka"}).json()["total"] == 1
    assert client.get(TRACKING, params={"q": "Houston"}).json()["total"] == 0


@pytest.mark.parametrize(("rows", "candidate_dates"), [
    pytest.param([("Test Star", "Houston", "2030-10-11"), ("Test Star", "Houston", "2030-10-12")],
                 ["2030-10-11", "2030-10-12"], id="duplicate-name"),
    pytest.param([("Other", "Houston", "2030-10-11")], [], id="missing-vessel"),
    pytest.param([("Test Star", "Houston", None), ("Other", "Houston", "2030-10-12")], [], id="unknown-date"),
    pytest.param([("Test Star", "Osaka", "2030-10-11")], ["2030-10-11"], id="changed-port"),
])
def test_ambiguous_or_missing_calls_require_review_without_suggesting_a_date(client, publish, rows, candidate_dates):
    row, = publish(ORIGINAL)
    url = create(client, **selection(row))
    publish(*rows)
    detail = client.get(url).json()
    watch = detail["watch"]
    assert watch["status"] == "review" and watch["proposed"] is None
    assert sorted(row["schedule_date"] for row in watch["candidates"]) == candidate_dates
    assert (detail["item"]["destination"], detail["item"]["due_date"]) == ("Houston", "2030-10-15")


def test_failed_sync_keeps_saved_date_but_blocks_confirmation_of_retained_rows(client, publish, monkeypatch):
    row, = publish(ORIGINAL)
    url = create(client, **selection(row))
    proposed, = publish(("Test Star", "Houston", "2030-10-11"))
    monkeypatch.setattr(schedule, "download_workbook", lambda: b"<html>Unavailable</html>")
    assert client.post(SYNC).status_code == 502
    assert client.put(url + "/vessel", json=selection(proposed) | {"expectedVersion": 1}).status_code == 409
    detail = client.get(url).json()
    assert detail["item"]["due_date"] == "2030-10-15"
    watch = detail["watch"]
    assert watch["status"] == "stale" and watch["proposed"] is None and watch["candidates"] == []


def test_an_expired_schedule_cannot_create_a_partially_linked_item(client, publish, monkeypatch):
    class Earlier(datetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) - timedelta(hours=2)

    with monkeypatch.context() as clock:
        clock.setattr(schedule, "datetime", Earlier)
        row, = publish(ORIGINAL)
    assert client.get("/api/v1/vessels").json()["fresh"] is False
    assert client.post(TRACKING, json=ITEM | selection(row)).status_code == 409
    assert client.get(TRACKING).json()["total"] == 0


def test_legacy_name_matches_are_optional_and_never_auto_linked(client, publish):
    url = create(client, vesselName="ＴＥＳＴ    star", dueDate="2030-10-20")
    match, other, undated = publish(ORIGINAL, ("Test Star 2", "Houston", "2030-10-16"), ("Test Star", "Houston", None))
    detail = client.get(url).json()
    watch = detail["watch"]
    assert (watch["status"], watch["version"], watch["confirmed"]) == ("unlinked", 0, None)
    assert detail["item"]["due_date"] == "2030-10-20"
    assert [selection(row) for row in watch["candidates"]] == [selection(match)]
    for invalid in (other, undated):
        assert client.put(url + "/vessel", json=selection(invalid) | {"expectedVersion": 0}).status_code == 409
    assert client.put(url + "/vessel", json=selection(match) | {"expectedVersion": 0}).status_code == 200
    linked = client.get(url).json()
    assert linked["item"]["due_date"] == "2030-10-15"
    assert linked["watch"]["manualDueDate"] == "2030-10-20"


def test_a_row_move_with_no_new_date_or_port_does_not_raise_a_change(client, publish):
    original, = publish(ORIGINAL)
    url = create(client, **selection(original))
    moved, _ = publish(("Other", "Houston", "2030-10-16"), ORIGINAL)
    assert moved["id"] != original["id"]
    watch = client.get(url).json()["watch"]
    assert watch["status"] == "current" and watch["proposed"] is None
    assert selection(watch["confirmed"]) == selection(original)


def test_unnamed_item_can_link_a_selected_row_after_an_unchanged_refresh(client, publish):
    url = create(client)
    row, = publish(ORIGINAL)
    watch = client.get(url).json()["watch"]
    assert watch["status"] == "unlinked" and watch["candidates"] == []
    assert client.post(SYNC).json()["changed"] is False
    assert client.put(url + "/vessel", json=selection(row) | {"expectedVersion": 0}).status_code == 200
    assert client.get(url).json()["item"]["vessel_name"] == "Test Star"
