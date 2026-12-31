"""Validated public API contracts. Unknown fields are rejected, not silently dropped."""
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.alias_generators import to_camel


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, alias_generator=to_camel,
                              str_strip_whitespace=True, allow_inf_nan=False)


Result = Literal["Bought", "Has it / Quoted", "Can source", "Out of stock", "Doesn’t carry", "No response"]


def iso_date(value: str) -> str:
    if value:
        date.fromisoformat(value)
    return value


class CaseInput(Contract):
    query: str = Field(default="", max_length=240)
    impa_code: str = Field(default="", max_length=40)
    specification: str = Field(default="", max_length=500)
    quantity: float = Field(default=0, ge=0, le=1e9)
    unit: str = Field(default="EA", min_length=1, max_length=16)
    due_date: str = Field(default="", max_length=10)
    category: str = Field(default="Unclassified", max_length=40)
    expand_search: bool = False

    _date = field_validator("due_date")(iso_date)

    @model_validator(mode="after")
    def has_product(self):
        if not self.query and not self.impa_code:
            raise ValueError("Product description or IMPA code is required")
        return self


class OutcomeInput(Contract):
    case_id: str | None = Field(default=None, max_length=120)
    vendor_id: str = Field(min_length=1, max_length=120)
    product_description: str = Field(default="", max_length=240)
    impa_code: str = Field(default="", max_length=40)
    specification: str = Field(default="", max_length=500)
    category: str = Field(default="Unclassified", max_length=40)
    result: Result
    actual_price: float | None = Field(default=None, ge=0, le=1e12)
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    quantity: float | None = Field(default=None, gt=0, le=1e9)
    unit: str = Field(default="EA", min_length=1, max_length=16)
    pack_size: float | None = Field(default=None, gt=0, le=1e9)
    pack_unit: str = Field(default="EA/CS", max_length=24)
    price_basis: Literal["per_pack", "per_unit", "unknown"] = "per_pack"
    lead_days: int | None = Field(default=None, ge=0, le=3650)
    lead_scope: Literal["unknown", "delivered", "supplier_ready"] = "unknown"
    lead_basis: Literal["unknown", "calendar", "business"] = "unknown"
    destination: str = Field(default="", max_length=160)
    observed_at: str | None = Field(default=None, max_length=40)
    valid_until: str | None = Field(default=None, max_length=40)
    notes: str = Field(default="", max_length=2000)

    @field_validator("case_id", "actual_price", "quantity", "pack_size", "lead_days", "observed_at", "valid_until", mode="before")
    @classmethod
    def blank_to_none(cls, value):
        return None if value == "" else value

    @field_validator("observed_at", "valid_until")
    @classmethod
    def valid_timestamp(cls, value):
        if value:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value

    @field_validator("result", mode="before")
    @classmethod
    def canonical_result(cls, value):
        return "Doesn’t carry" if value == "Doesn't carry" else value


class NoteInput(Contract):
    note: str = Field(default="", max_length=2000)
    expected_version: int | None = Field(default=None, ge=0, le=9007199254740991, strict=True)


class LegacyNoteInput(NoteInput):
    vendor_id: str = Field(min_length=1, max_length=120)


class SearchInput(Contract):
    exclude_tried_for: str | None = Field(default=None, min_length=1, max_length=120)
    query: str = Field(default="", max_length=240)
    impa_code: str = Field(default="", max_length=40)
    specification: str = Field(default="", max_length=500)
    quantity: float = Field(default=1, gt=0, le=1e9)
    unit: str = Field(default="EA", min_length=1, max_length=16)
    due_date: str = Field(default="", max_length=10)
    category: str = Field(default="Auto detect", max_length=40)
    expand_search: bool = False
    registered_only: bool = False
    include_external: bool = True
    sort_by: Literal["likelihood", "price", "lead"] = "likelihood"
    vessel_id: str | None = Field(default=None, max_length=120)
    use_schedule_date: bool = False
    destination: str = Field(default="", max_length=160)

    _date = field_validator("due_date")(iso_date)
