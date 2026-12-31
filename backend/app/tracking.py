"""Optional USO/item contact checklist, deliberately separate from sourcing evidence."""
from datetime import date, datetime, timezone
import json
from typing import Annotated
import unicodedata
import uuid

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import Field, field_validator, model_validator

from . import claims, database, search, vessel_watch
from . import tracking_store as store
from .concurrency import require_expected_version, version_conflict
from .models import Contract, Result
from .ranking import delivery_estimate, detect_category, rank_vendors

router = APIRouter(prefix="/api/v1/tracking", tags=["USO item tracking"])
VendorId = Annotated[str, Field(min_length=1, max_length=120)]


def identifier_display(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip()


def identifier_key(value: str) -> str:
    # Do not parse identifiers as numbers: item '001' is distinct from item '1'.
    return identifier_display(value).casefold()


class TrackingInput(Contract):
    uso_number: str = Field(min_length=1, max_length=120)
    item_number: str = Field(min_length=1, max_length=120)
    query: str = Field(default="", max_length=240)
    impa_code: str = Field(default="", max_length=40)
    specification: str = Field(default="", max_length=500)
    quantity: float | None = Field(default=None, gt=0, le=1e9)
    unit: str = Field(default="EA", min_length=1, max_length=16)
    category: str = Field(default="Unclassified", max_length=40)
    vessel_name: str = Field(default="", max_length=160)
    destination: str = Field(default="", max_length=160)
    due_date: str = Field(default="", max_length=10)
    vessel_id: str | None = Field(default=None, min_length=1, max_length=120)
    snapshot_id: str | None = Field(default=None, min_length=1, max_length=120)
    candidate_vendor_ids: list[VendorId] | None = Field(default=None, max_length=300)

    @field_validator("uso_number", "item_number", mode="before")
    @classmethod
    def normalized_identifier(cls, value):
        if not isinstance(value, str):
            return value
        value = identifier_display(value)
        if any(unicodedata.category(character) == "Cc" for character in value):
            raise ValueError("Identifiers cannot contain control characters")
        return value

    @field_validator("quantity", mode="before")
    @classmethod
    def optional_quantity(cls, value):
        if isinstance(value, bool):
            raise ValueError("Quantity must be a positive number")
        return None if value == "" else value

    @field_validator("due_date")
    @classmethod
    def valid_date(cls, value):
        return date.fromisoformat(value).isoformat() if value else value

    @model_validator(mode="after")
    def require_product(self):
        if bool(self.vessel_id) != bool(self.snapshot_id):
            raise ValueError("Select a vessel from a current schedule snapshot.")
        if not self.query and not self.impa_code:
            raise ValueError("Product description or IMPA code is required")
        return self


class VendorStateInput(Contract):
    tried: bool = Field(strict=True)
    result: Result | None = None
    expected_version: int | None = Field(default=None, ge=0, le=9007199254740991, strict=True)

    @field_validator("result", mode="before")
    @classmethod
    def canonical_result(cls, value):
        return "Doesn’t carry" if value == "Doesn't carry" else value

    @model_validator(mode="after")
    def untried_has_no_result(self):
        if not self.tried and self.result is not None:
            raise ValueError("An untried vendor cannot have a result")
        return self


class Revision(Contract):
    expected_version: int | None = Field(default=None, ge=0, le=9007199254740991, strict=True)


class ClaimInput(Revision):
    claim: bool = Field(strict=True)


class VesselInput(Revision):
    vessel_id: str = Field(min_length=1, max_length=120)
    snapshot_id: str = Field(min_length=1, max_length=120)


class CandidatesInput(Contract):
    vendor_ids: list[VendorId] = Field(max_length=300)


def require_item(db, item_id: str) -> dict:
    item = store.get_item(db, item_id)
    if item is None:
        raise HTTPException(404, "Tracked item not found")
    return item


def validate_vendor_ids(db, vendor_ids: list[str]) -> list[str]:
    unique = list(dict.fromkeys(vendor_ids))
    if not store.vendors_exist(db, unique):
        raise HTTPException(404, "One or more vendors were not found")
    return unique


def candidate_profiles(rows: list) -> list[dict]:
    return [json.loads(row["profile_json"]) | {
        "id": row["vendor_id"], "name": row["name"], "registered": bool(row["registered"]),
    } for row in rows]


def tracking_form(item: dict) -> dict:
    form = {"query": item["query"], "impaCode": item["impa_code"], "specification": item["specification"],
            "category": item["category"], "quantity": item["quantity"], "unit": item["unit"],
            "dueDate": item["due_date"], "destination": item["destination"],
            "registeredOnly": False, "includeExternal": True, "expandSearch": False, "sortBy": "likelihood"}
    search.apply_watch(form, item)
    return form


def delivery_impacts(item: dict, watch: dict, ranked: list[dict], contacts: dict, now: datetime) -> list[dict]:
    """Compare only known estimates to the same port. Never turn a preview into a promise."""
    previous = tracking_form(item)
    proposed = previous | {"dueDate": watch["manualDueDate"], "vesselDate": watch["proposed"]["schedule_date"],
                           "scheduleFresh": True, "vesselDateConfirmed": True}
    impacts = []
    for row in ranked:
        if contacts[row["id"]]["tried"] or not row["leadEvidence"]:
            continue
        old = delivery_estimate(row["leadEvidence"], previous, now)
        arrival = old["arrival_date"]
        if not arrival:
            continue
        before = old["status"]
        after = delivery_estimate(row["leadEvidence"], proposed, now)["status"]
        if before != after:
            impacts.append({"vendorId": row["id"], "name": row["name"], "arrival": arrival,
                            "before": before, "after": after})
    return impacts


def public_profile(result: dict) -> dict:
    return {"vendor_id": result["id"], "name": result["name"], "registered": result["registered"],
            "summary": result.get("summary", ""), "categories": result.get("categories", []),
            "score": result["score"], "reasons": result["reasons"], "breakdown": result["breakdown"]}


@router.get("")
def list_items(q: str = Query("", max_length=240), limit: int = Query(100, ge=1, le=500),
               offset: int = Query(0, ge=0), review_only: bool = Query(False, alias="reviewOnly")):
    with database.connection() as db:
        key = identifier_key(q)
        linked = store.linked_items(db, key)
        vessel_watch.decorate(db, linked)
        watches = {item["id"]: item["watch"] for item in linked}
        review = [key for key, watch in watches.items() if watch["status"] != "current"]
        page = store.list_items(db, key, limit, offset, ids=review if review_only else None)
        for item in page["items"]:
            if item["id"] in watches:
                item["watch"] = watches[item["id"]]
        return page | {"review_count": len(review)}


@router.post("", status_code=201)
def create_item(body: TrackingInput):
    uso_key, item_key = identifier_key(body.uso_number), identifier_key(body.item_number)
    candidates = body.candidate_vendor_ids
    data = body.model_dump(exclude={"candidate_vendor_ids", "vessel_id", "snapshot_id"})
    if data["category"] in ("", "Auto detect", "Unclassified"):
        data["category"] = detect_category(f"{body.query} {body.specification}", "Auto detect")
    if candidates is None:
        # Take a consistent input snapshot, then release SQLite before ranking.
        with database.connection() as db:
            existing = store.find_item(db, uso_key, item_key)
            if existing:
                return JSONResponse({"item": existing, "created": False}, status_code=200)
            profiles = database.read_vendors(db)
            outcomes = database.read_outcomes(db)
        form = {"query": body.query, "impaCode": body.impa_code, "specification": body.specification,
                "quantity": body.quantity, "unit": body.unit, "dueDate": body.due_date,
                "destination": body.destination,
                "category": "Auto detect" if body.category == "Unclassified" else body.category}
        ranked = rank_vendors(profiles, outcomes, form, now=datetime.now(timezone.utc))
        candidates = [vendor["id"] for vendor in ranked[:300]]

    with database.connection(write=True) as db:
        # Another editor may have created this USO line while we ranked it.
        existing = store.find_item(db, uso_key, item_key)
        if existing:
            return JSONResponse({"item": existing, "created": False}, status_code=200)
        candidates = validate_vendor_ids(db, candidates)
        now, item_id = database.utc_now(), str(uuid.uuid4())
        data.update(id=item_id, uso_key=uso_key, item_key=item_key, created_at=now, updated_at=now,
                    search_text=vessel_watch.search_text(data))
        store.insert_item(db, data)
        if body.vessel_id:
            vessel_watch.confirm(db, data, vessel_id=body.vessel_id, snapshot_id=body.snapshot_id,
                                 expected_version=0)
        store.add_candidates(db, item_id, candidates, now)
        return {"item": require_item(db, item_id), "created": True}


@router.get("/{item_id}")
def get_item(item_id: str, request: Request):
    with database.connection() as db:
        item = require_item(db, item_id)
        vessel_watch.decorate(db, [item], detail=True)
        rows = store.candidate_rows(db, item_id)
        active = claims.active(db, item_id, claims.actor(request))
        contacts = {row["vendor_id"]: store.public_contact(row) | {"claim": active.get(row["vendor_id"])}
                    for row in rows}
        outcomes = database.read_outcomes(db, vendor_ids=list(contacts)) if rows else []
        cases = search.recent_cases(db) if rows else []
    form = tracking_form(item)
    watch = item.pop("watch")
    data = search.Snapshot(candidate_profiles(rows), outcomes, form, datetime.now(timezone.utc), cases)
    ranked = rank_vendors(data.vendors, data.outcomes, form, now=data.now, include_unmatched=True) if rows else []
    if watch["status"] == "changed":
        watch["impacts"] = delivery_impacts(item, watch, ranked, contacts, data.now)
    vendors = [public_profile(row) | contacts[row["id"]] for row in ranked]
    untried = [row for row in ranked if not contacts[row["id"]]["tried"]
               and active.get(row["id"], {}).get("mine", True)]
    return {"item": item, "vendors": vendors, "watch": watch,
            "can_edit": (request.state.user or {}).get("role") != "viewer",
            "brief": data.brief(untried, tracked=True).model_dump(by_alias=True),
            "tried_count": item["tried_count"], "untried_count": item["untried_count"]}


@router.post("/{item_id}/candidates")
def append_candidates(item_id: str, body: CandidatesInput):
    with database.connection(write=True) as db:
        require_item(db, item_id)
        vendor_ids = validate_vendor_ids(db, body.vendor_ids)
        return {"added": store.add_candidates(db, item_id, vendor_ids, database.utc_now())}


@router.put("/{item_id}/vendors/{vendor_id}")
def update_vendor_state(item_id: str, vendor_id: str, body: VendorStateInput, request: Request):
    expected_version = require_expected_version(body.expected_version)
    # Contact edits never affect global evidence. Calculate the recommendation
    # before committing any change so a scoring failure cannot mask a saved edit.
    with database.connection() as db:
        item = require_item(db, item_id)
        profile = store.vendor_profile(db, vendor_id)
        if profile is None:
            raise HTTPException(404, "One or more vendors were not found")
        outcomes = database.read_outcomes(db, vendor_ids=[vendor_id])
    recommendation = public_profile(rank_vendors(candidate_profiles([profile]), outcomes, tracking_form(item),
                                                  now=datetime.now(timezone.utc), include_unmatched=True)[0])

    # Only the write transaction decides whether the contact revision is current.
    with database.connection(write=True) as db:
        matched, contact = claims.save_contact(
            db, item_id, vendor_id, claims.actor(request), expected_version=expected_version,
            tried=body.tried, result=body.result)
        vendor = recommendation | contact
        if not matched:
            raise version_conflict(vendor)
    return {"vendor": vendor}


@router.put("/{item_id}/vendors/{vendor_id}/claim")
def change_claim(item_id: str, vendor_id: str, body: ClaimInput, request: Request, response: Response):
    version = require_expected_version(body.expected_version)
    actor = claims.actor(request, response)
    with database.connection(write=True) as db:
        require_item(db, item_id)
        return {"vendor": claims.change(db, item_id, vendor_id, actor, expected_version=version, claim=body.claim)}


@router.put("/{item_id}/vessel")
def confirm_vessel(item_id: str, body: VesselInput):
    version = require_expected_version(body.expected_version)
    with database.connection(write=True) as db:
        vessel_watch.confirm(db, require_item(db, item_id), vessel_id=body.vessel_id,
                             snapshot_id=body.snapshot_id, expected_version=version)
        return {"item": require_item(db, item_id)}
