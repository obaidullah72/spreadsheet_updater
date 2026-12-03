"""Organization API contracts and shared EIN validation."""

import re
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, field_validator

from app.core.exceptions import SpreadsheetError

OrganizationId = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_:-]*$")]


def normalize_ein(value: object, *, from_sheet: bool = False) -> str:
    if from_sheet and type(value) in (int, float) and 0 <= value <= 999999999 and int(value) == value:
        value = str(int(value)).zfill(9)
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9]{9}|[0-9]{2}-[0-9]{7})", value.strip()):
        raise SpreadsheetError("EIN must contain nine digits, optionally with a hyphen after the second digit")
    return value.strip().replace("-", "")


class OrganizationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    ein: str
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    address: str | None = None
    city: str | None = None
    state: str | None = None
    zip_code: str | None = None
    website: str | None = None
    email: str | None = None
    phone: str | None = None
    ntee_code: str | None = None
    category: str | None = None
    mission_description: str | None = None
    filing: dict[str, JsonValue] = Field(default_factory=dict)
    historical_filings: list[dict[str, JsonValue]] = Field(default_factory=list)
    source_records: dict[str, JsonValue] = Field(default_factory=dict)
    generated_report: dict[str, JsonValue] = Field(default_factory=dict)
    verification_dataenrichmentjobrow: dict[str, JsonValue] = Field(default_factory=dict)
    verification_einsyncstatus: dict[str, JsonValue] = Field(default_factory=dict)

    @field_validator("ein")
    @classmethod
    def validate_ein(cls, value: str) -> str:
        try:
            normalized = normalize_ein(value)
        except SpreadsheetError as exc:
            raise ValueError(str(exc)) from None
        if normalized.startswith("00"):
            raise ValueError("EIN prefix 00 is reserved for synthetic records")
        return normalized


class SyncState(BaseModel):
    status: str
    synced_at: datetime | None = None
    error: str | None = None


class OrganizationResponse(BaseModel):
    organization_id: OrganizationId
    ein: str
    name: str
    is_demo: bool
    created_at: datetime
    data: dict[str, JsonValue]
    database: SyncState
    google_sheets: SyncState


class SyncResult(BaseModel):
    success: bool = True
    message: str
    organization_id: OrganizationId
    ein: str
    database_status: str | None = None
    sheet_status: str | None = None
    spreadsheet_id: str | None = None
    worksheet: str | None = None
    worksheet_updated_at: str | None = None
