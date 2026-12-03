"""Organization contract and integration coverage with an in-memory Google API."""

import os
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from googleapiclient.errors import HttpError
from httplib2 import Response
from sqlalchemy import text

from app.core.config import Settings
from app.core.exceptions import SpreadsheetError
from app.main import create_app
from app.schemas.spreadsheet import Source, SourceType
from app.services.google_sheets_service import GoogleSheetsService, _entered_value
from app.services.organization_service import DEMO_ID
from app.services.organization_sheet import OrganizationSheet

BASE = "/api/v1/organizations"
HEADERS = [
    "organization_key", "ein", "filing.filer_business_name", "filing.total_revenue",
    "source_records.irs_data_990", "source_records.irs_data_990 [part 2]", "computed",
]


class FakeSheets:
    def __init__(self, rows):
        self.cells = [[{"userEnteredValue": _entered_value(value)} for value in row] for row in rows]
        self.cells[1][6] = {
            "userEnteredValue": {"formulaValue": "=D2+1"}, "effectiveValue": {"numberValue": 51},
        }
        self.denied = False
        self.deny_write = False
        self.formula_error = False
        self.writes = 0
        self.capacity = 2

    def spreadsheets(self):
        return self

    def get(self, **kwargs):
        if self.denied:
            raise HttpError(Response({"status": "403"}), b"secret returned by Google")
        return Mock(execute=Mock(return_value={"sheets": [{
            "properties": {
                "title": "Org", "sheetId": 42, "sheetType": "GRID",
                "gridProperties": {"rowCount": self.capacity, "columnCount": 12},
            },
            "data": [{"rowData": [{"values": deepcopy(row)} for row in self.cells]}],
        }]}))

    def batchUpdate(self, **kwargs):
        if self.deny_write:
            raise HttpError(Response({"status": "403"}), b"secret returned by Google")
        self.writes += 1
        for entry in kwargs["body"]["requests"]:
            if "appendDimension" in entry:
                self.capacity += entry["appendDimension"]["length"]
                continue
            update = entry["updateCells"]
            row, col = update["range"]["startRowIndex"], update["range"]["startColumnIndex"]
            while len(self.cells) <= row:
                self.cells.append([])
            while len(self.cells[row]) <= col:
                self.cells[row].append({})
            assert "formulaValue" not in self.cells[row][col].get("userEnteredValue", {})
            self.cells[row][col] = update["rows"][0]["values"][0]
        if self.formula_error:
            self.cells[1][6]["effectiveValue"] = {"errorValue": {"type": "REF"}}
        return Mock(execute=Mock(return_value={}))


@pytest.fixture
def google(monkeypatch):
    ein = "12" + str(uuid4().int % 10_000_000).zfill(7)
    key = f"ein:{ein}"
    api = FakeSheets([HEADERS, [key, int(ein), "Example organization", 50, '[{"id":', '1}]', None]])
    monkeypatch.setattr("app.services.google_sheets_service.build_client", lambda *_: api)
    monkeypatch.setattr("app.services.google_sheets_service.google_credentials", lambda *_: object())
    monkeypatch.setattr("app.services.google_sheets_service.refresh_credentials", lambda *_: None)
    monkeypatch.setattr("app.services.google_sheets_service.sheets_client", lambda *_args, **_kwargs: api)
    return SimpleNamespace(api=api, key=key, ein=ein)


@pytest.fixture
def settings():
    return Settings(_env_file=None, google_spreadsheet_id="test-org", google_worksheet_name="Org")


@pytest.fixture
def client(settings, google):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL must point to a migrated disposable PostgreSQL database")
    app = create_app(settings.model_copy(update={"database_url": Settings(_env_file=None, database_url=url).database_url}))
    with TestClient(app) as client:
        try:
            yield client
        finally:
            with app.state.organizations.database.transaction() as session:
                session.execute(text("DELETE FROM spreadsheet_organizations WHERE organization_id IN (:key, :demo)"),
                                {"key": google.key, "demo": DEMO_ID})


def test_status_and_database_failure(settings, google):
    with TestClient(create_app(settings)) as client:
        result = client.get("/api/v1/status").json()
        assert result["status"] == "degraded"
        assert result["database"]["status"] == "unavailable"
        assert result["google_sheets"]["status"] == "connected"
        assert client.get(f"{BASE}/{google.key}").status_code == 503
        assert client.post(f"{BASE}/{google.key}/sync/db").status_code == 503
        assert client.get(f"{BASE}/invalid!id").status_code == 422
        assert client.post(BASE, json={"ein": "bad", "name": "Example"}).status_code == 422
        google.api.denied = True
        result = client.get("/api/v1/status").json()
        assert result["google_sheets"]["status"] == "unavailable"
        assert result["google_sheets"]["authentication"] == "authenticated"
        assert "secret" not in str(result)


def test_sheet_mapping_and_invalid_headers(google):
    sheet = OrganizationSheet(GoogleSheetsService(None), Source(SourceType.GOOGLE_SHEETS, "test-org", "Org"))
    item = sheet.get(google.key)
    assert item.ein == google.ein
    assert item.data["source_records"]["irs_data_990"] == [{"id": 1}]
    google.api.cells[0][2] = {}
    with pytest.raises(SpreadsheetError, match="missing required"):
        sheet.get(google.key)


def test_database_sync_inserts_updates_and_preserves_history(client, google):
    assert client.get("/api/v1/status").json()["database"]["status"] == "connected"
    endpoint = f"{BASE}/{google.key}"
    assert client.post(f"{endpoint}/sync/sheet").status_code == 404
    assert client.post(f"{endpoint}/sync/db").json()["database_status"] == "synced"
    item = client.get(endpoint).json()
    assert item["data"]["filing"]["total_revenue"] == 50
    assert item["google_sheets"]["status"] == "pending"
    google.api.cells[1][3]["userEnteredValue"] = {"numberValue": 65}
    assert client.post(f"{endpoint}/sync/db").status_code == 200
    assert client.post(f"{endpoint}/sync/db").status_code == 200
    item = client.get(endpoint).json()
    assert item["data"]["filing"]["total_revenue"] == 65
    assert [f["total_revenue"] for f in item["data"]["historical_filings"]] == [50]
    assert google.api.writes == 0
    assert client.post(BASE, json={"ein": google.ein, "name": "Duplicate"}).status_code == 409


def test_create_writes_sheet_and_tracks_partial_failure(client, google):
    header, previous = google.api.cells
    google.api.cells = [header, deepcopy(previous)]
    google.api.cells[1][0]["userEnteredValue"] = {"stringValue": "other"}
    google.api.cells[1][1]["userEnteredValue"] = {"numberValue": 999999999}
    google.api.deny_write = True
    result = client.post(BASE, json={"ein": f"{google.ein[:2]}-{google.ein[2:]}", "name": "New organization"})
    assert result.status_code == 201
    assert result.json()["database"]["status"] == "synced"
    assert result.json()["google_sheets"]["status"] == "failed"
    endpoint = f"{BASE}/{google.key}"
    google.api.deny_write = False
    assert client.post(f"{endpoint}/sync/sheet").status_code == 200
    assert client.post(f"{endpoint}/sync/sheet").status_code == 200
    assert len(google.api.cells) == 3
    assert google.api.writes == 1
    assert google.api.capacity == 3
    assert google.api.cells[1][6]["userEnteredValue"]["formulaValue"] == "=D2+1"


def test_independent_failure_states_and_duplicate_sheet_ein(client, google):
    endpoint = f"{BASE}/{google.key}"
    assert client.post(f"{endpoint}/sync/db").status_code == 200
    assert client.post(f"{endpoint}/sync/sheet").status_code == 200
    google.api.cells.append(deepcopy(google.api.cells[1]))
    google.api.cells[-1][0]["userEnteredValue"] = {"stringValue": "another"}
    assert client.post(f"{endpoint}/sync/db").status_code == 409
    assert client.get(endpoint).json()["google_sheets"]["status"] == "synced"
    google.api.cells.pop()
    google.api.denied = True
    assert client.post(f"{endpoint}/sync/sheet").status_code == 403
    item = client.get(endpoint).json()
    assert item["database"]["status"] == item["google_sheets"]["status"] == "failed"
    assert item["database"]["synced_at"] and item["google_sheets"]["synced_at"]


def test_existing_row_updates_and_formula_error_is_unverified(client, google):
    endpoint = f"{BASE}/{google.key}"
    assert client.post(f"{endpoint}/sync/db").status_code == 200
    google.api.cells[1][3]["userEnteredValue"] = {"numberValue": 45}
    google.api.formula_error = True
    assert client.post(f"{endpoint}/sync/sheet").status_code == 502
    assert len(google.api.cells) == 2
    assert google.api.cells[1][3]["userEnteredValue"]["numberValue"] == 50
    assert google.api.cells[1][6]["userEnteredValue"]["formulaValue"] == "=D2+1"
    item = client.get(endpoint).json()
    assert item["google_sheets"]["status"] == "unverified"
    assert item["database"]["status"] == "synced"


def test_demo_repeat_read_sync_and_cleanup(client, google):
    filing = ("filer_ein", "form_type", "tax_year", "filer_address_line1", "filer_city", "filer_state",
              "filer_zip", "filer_email", "filer_phone_number", "website_address", "cn_category",
              "mission_description", "total_expenses", "data_source")
    google.api.cells[0].extend({"userEnteredValue": {"stringValue": f"filing.{name}"}} for name in filing)
    endpoint = f"{BASE}/{DEMO_ID}"
    created = client.post(f"{BASE}/demo")
    assert created.status_code == 201
    assert created.json()["is_demo"]
    assert client.post(f"{BASE}/demo").json()["created_at"] == created.json()["created_at"]
    assert client.get(endpoint).status_code == 200
    assert client.post(f"{endpoint}/sync/sheet").status_code == 200
    assert client.post(f"{endpoint}/sync/db").status_code == 200
    assert client.get(endpoint).json()["data"]["historical_filings"][0]["tax_year"] == 2024
    assert client.delete(f"{endpoint}/demo").status_code == 204
    assert client.get(endpoint).status_code == 404


def test_sheet_insert_update_and_formula_verification_without_postgres(google):
    from app.services.organization_mapping import OrganizationRecord

    sheet = OrganizationSheet(GoogleSheetsService(None), Source(SourceType.GOOGLE_SHEETS, "test-org", "Org"))
    item = sheet.get(google.key)
    item.data["filing"]["total_revenue"] = 70
    sheet.sync(item)
    assert sheet.get(item.organization_id).data["filing"]["total_revenue"] == 70
    assert sheet.get(item.organization_id).data["historical_filings"][0]["total_revenue"] == 50
    assert google.api.cells[1][6]["userEnteredValue"]["formulaValue"] == "=D2+1"
    other = OrganizationRecord("ein:987654321", "987654321", "Second example",
                               {"filing": {"filer_business_name": "Second example"}})
    sheet.sync(other)
    sheet.sync(other)
    assert len(google.api.cells) == 3
    assert google.api.writes == 2
    item.data["filing"]["total_revenue"] = 80
    google.api.formula_error = True
    with pytest.raises(SpreadsheetError) as error:
        sheet.sync(item)
    assert error.value.uncertain


def test_sheet_duplicate_headers_identifies_cells_and_prevents_writes(google):
    sheet = OrganizationSheet(GoogleSheetsService(None), Source(SourceType.GOOGLE_SHEETS, "test-org", "Org"))
    record = sheet.get(google.key)
    google.api.cells[0][1] = deepcopy(google.api.cells[0][0])
    with pytest.raises(SpreadsheetError, match="organization_key.*A1, B1") as error:
        sheet.sync(record)
    assert error.value.status_code == 409
    assert google.api.writes == 0


def test_updated_at_creates_column_and_updates_only_on_accepted_write(google):
    from datetime import datetime

    sheet = OrganizationSheet(GoogleSheetsService(None), Source(SourceType.GOOGLE_SHEETS, "test-org", "Org"))
    item = sheet.get(google.key)
    stamp = sheet.sync(item)
    assert stamp is not None and stamp.tzinfo is not None
    initial = sheet.get(google.key).data["updated_at"]
    assert datetime.fromisoformat(initial) == stamp
    assert [cell.get("userEnteredValue", {}).get("stringValue") for cell in google.api.cells[0]].count("updated_at") == 1
    assert sheet.sync(item) is None
    item.data["filing"]["total_revenue"] = 8000
    google.api.deny_write = True
    with pytest.raises(SpreadsheetError, match="authorization"):
        sheet.sync(item)
    assert sheet.get(google.key).data["updated_at"] == initial
    assert google.api.cells[1][6]["userEnteredValue"]["formulaValue"] == "=D2+1"
    assert sheet.get(google.key).data["filing"]["total_revenue"] == 50


@pytest.mark.parametrize(("latest_revenue", "expected"), [(100, "Growth"), (50, "Low cash"), (20, "Deficit")])
def test_sync_writes_financial_category(google, latest_revenue, expected):
    sheet = OrganizationSheet(GoogleSheetsService(None), Source(SourceType.GOOGLE_SHEETS, "test-org", "Org"))
    item = sheet.get(google.key)
    item.data["historical_filings"] = [
        {"tax_year": 2024, "total_revenue": 50, "total_expenses": 30},
        {"tax_year": 2025, "total_revenue": latest_revenue, "total_expenses": 30},
    ]
    assert sheet.sync(item)
    assert sheet.get(google.key).data["Categories"] == expected
    assert sheet.sync(item) is None
    item.data["historical_filings"].append({"tax_year": 2026})
    assert sheet.sync(item)
    assert sheet.get(google.key).data["Categories"] == "Insufficient Data"
