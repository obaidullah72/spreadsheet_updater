import asyncio
import codecs
import csv
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import ValidationError
from googleapiclient.errors import HttpError
from httpx import ASGITransport, AsyncClient
from httplib2 import Response
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

from app.core.config import Settings
from app.main import create_app

BASE = "/api/v1/spreadsheet"


def request(app, method, endpoint, **kwargs):
    async def send():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.request(method, BASE + endpoint, **kwargs)

    return asyncio.run(send())


@pytest.fixture
def app(tmp_path):
    return create_app(Settings(_env_file=None, allowed_directories=[tmp_path], app_env="test"))


@pytest.fixture
def csv_path(tmp_path):
    path = tmp_path / "records.csv"
    path.write_bytes(b'id;name;status\r\n1;"Alice";Pending\r\n2;"Bob";Pending\r\n')
    return path


@pytest.fixture
def excel_path(tmp_path):
    path = tmp_path / "records.xlsx"
    workbook = Workbook()
    workbook.active.title = "Sheet1"
    sheet = workbook.active
    sheet.append(["id", "name", "status", "formula", "notes"])
    sheet.append([1, "Alice", "Pending", "=A2+1", "Merged"])
    sheet.append([2, "Bob", "Pending", "=A3+1"])
    sheet.merge_cells("E2:E3")
    sheet["B2"].font = Font(bold=True)
    other = workbook.create_sheet("Other")
    other["A1"] = "=Sheet1!A2"
    workbook.save(path)
    workbook.close()
    return path


def register(app, path, **kwargs):
    return request(app, "POST", "/register", json={"source": str(path), **kwargs})


def patch(app, *updates, **kwargs):
    return request(app, "PATCH", "/update", json={"updates": updates, **kwargs})


def test_csv_registration_and_preview(app, csv_path):
    original = csv_path.read_bytes()
    assert register(app, csv_path, source_type="csv").json()["source_type"] == "csv"
    body = request(app, "GET", "/preview", params={"limit": 1}).json()
    assert body["columns"] == ["id", "name", "status"]
    assert body["total_rows"] == 2
    assert body["rows"] == [{"row_id": 2, "values": {"id": "1", "name": "Alice", "status": "Pending"}}]
    assert request(app, "GET", "/preview", params={"limit": 0}).json()["rows"] == []
    assert csv_path.read_bytes() == original
    assert list(csv_path.parent.iterdir()) == [csv_path]


def test_preview_pages_beyond_first_thousand_records(app, tmp_path):
    path = tmp_path / "large.csv"
    path.write_text("id,name\n" + "".join(f"{i},Name\n" for i in range(1200)), encoding="utf-8")
    response = request(app, "GET", "/preview", params={"source": str(path), "offset": 1000, "limit": 2})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total_rows"] == 1200
    assert body["rows"] == [
        {"row_id": 1002, "values": {"id": "1000", "name": "Name"}},
        {"row_id": 1003, "values": {"id": "1001", "name": "Name"}},
    ]


def test_excel_update_preserves_styles_formulas_and_other_sheets(app, excel_path):
    assert register(app, excel_path, sheet_name="Sheet1").status_code == 200
    response = patch(app, {"row_id": 2, "values": {"name": "=literal", "status": "Complete"}})
    assert response.status_code == 200, response.text
    assert response.json()["details"] == [{"row_id": 2, "columns": ["name", "status"]}]
    assert response.json()["created_files"] == 0
    workbook = load_workbook(excel_path)
    try:
        sheet = workbook["Sheet1"]
        assert sheet["B2"].value == "=literal"
        assert sheet["B2"].data_type == "s"
        assert sheet["B2"].font.bold
        assert sheet["D2"].value == "=A2+1"
        assert sheet["B3"].value == "Bob"
        assert "E2:E3" in sheet.merged_cells
        assert workbook["Other"]["A1"].value == "=Sheet1!A2"
    finally:
        workbook.close()
    assert list(excel_path.parent.iterdir()) == [excel_path]
    status = request(app, "GET", "/status").json()
    assert status["accessible"] and status["last_update_status"] == "success"
    assert status["last_successful_update"]


def test_multiple_csv_updates_by_id_and_row(app, csv_path):
    response = patch(
        app,
        {"id_column": "id", "record_id": "1", "values": {"name": "Comma, semicolon;\nnext line"}},
        {"row_id": 3, "values": {"status": "Complete"}},
        source=str(csv_path),
    )
    assert response.status_code == 200, response.text
    assert response.json()["updated_records"] == 2
    assert response.json()["updated_cells"] == 2
    with csv_path.open(newline="") as stream:
        assert list(csv.reader(stream, delimiter=";")) == [
            ["id", "name", "status"], ["1", "Comma, semicolon;\nnext line", "Pending"], ["2", "Bob", "Complete"],
        ]
    assert list(csv_path.parent.iterdir()) == [csv_path]


@pytest.mark.parametrize("second,code", [
    ({"row_id": 3, "values": {"unknown": "x"}}, 422),
    ({"row_id": 10, "values": {"status": "x"}}, 404),
    ({"row_id": 2, "values": {"status": "x"}}, 409),
    ({"id_column": "status", "record_id": "Pending", "values": {"name": "x"}}, 409),
])
def test_invalid_batch_leaves_original_intact(app, csv_path, second, code):
    original = csv_path.read_bytes()
    assert register(app, csv_path).status_code == 200
    response = patch(app, {"row_id": 2, "values": {"status": "Complete"}}, second)
    assert response.status_code == code, response.text
    assert response.json()["updated_records"] == 0
    assert csv_path.read_bytes() == original
    assert list(csv_path.parent.iterdir()) == [csv_path]
    assert request(app, "GET", "/status").json()["last_update_status"] == "failed"


@pytest.mark.parametrize("values", [{"id": "bad"}, {"notes": "bad"}])
def test_excel_type_and_merged_cell_validation(app, excel_path, values):
    assert register(app, excel_path).status_code == 200
    original = excel_path.read_bytes()
    assert patch(app, {"row_id": 3, "values": values}).status_code == 422
    assert excel_path.read_bytes() == original


def test_csv_encoding_and_untouched_bytes(app, tmp_path):
    path = tmp_path / "unicode.csv"
    header = 'id|name\r\n1|"Universität"\r\n'
    path.write_bytes(codecs.BOM_UTF16_BE + (header + "2|旧").encode("utf-16-be"))
    response = patch(app, {"row_id": 3, "values": {"name": "新"}}, source=str(path))
    assert response.status_code == 200, response.text
    assert path.read_bytes() == codecs.BOM_UTF16_BE + (header + "2|新").encode("utf-16-be")


def test_paths_are_restricted_and_registered_paths_cannot_be_redirected(app, tmp_path, csv_path):
    outside = tmp_path.parent / (tmp_path.name + ".csv")
    outside.write_text("id,name\n1,Outside\n")
    assert register(app, outside).status_code == 403
    assert register(app, csv_path).status_code == 200
    csv_path.unlink()
    csv_path.symlink_to(outside)
    assert patch(app, {"row_id": 2, "values": {"name": "Changed"}}).status_code == 403
    assert request(app, "GET", "/status").json()["accessible"] is False
    assert outside.read_text() == "id,name\n1,Outside\n"


def test_concurrent_writes_are_serialized(app, csv_path):
    other_app = create_app(Settings(allowed_directories=[csv_path.parent], app_env="test"))

    async def parallel_updates():
        async def update(application, row):
            async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
                return await client.patch(BASE + "/update", json={
                    "source": str(csv_path),
                    "updates": [{"row_id": row, "values": {"status": f"Updated {row}"}}],
                })

        return await asyncio.wait_for(asyncio.gather(update(app, 2), update(other_app, 3)), 5)

    responses = asyncio.run(parallel_updates())
    assert [response.status_code for response in responses] == [200, 200]
    assert csv_path.read_bytes() == b'id;name;status\r\n1;Alice;Updated 2\r\n2;Bob;Updated 3\r\n'
    assert list(csv_path.parent.iterdir()) == [csv_path]


@pytest.fixture
def google_api(monkeypatch):
    data = [
        [{"stringValue": "id"}, {"stringValue": "name"}, {"stringValue": "status"}],
        [{"numberValue": 7}, {"stringValue": "Before"}, {"boolValue": True}],
    ]
    api = Mock()

    def get(**kwargs):
        assert kwargs["spreadsheetId"] == "existing-id"
        assert kwargs["ranges"] == ["'Team''s Sheet'"]
        assert kwargs["fields"].count("(") == kwargs["fields"].count(")")
        rows = [{"values": [{"userEnteredValue": deepcopy(value)} for value in row]} for row in data]
        return Mock(execute=Mock(return_value={
            "sheets": [{"properties": {"sheetId": 12}, "data": [{"rowData": rows}]}],
        }))

    def update(**kwargs):
        assert kwargs["spreadsheetId"] == "existing-id"
        for entry in kwargs["body"]["requests"]:
            change = entry["updateCells"]
            assert change["fields"] == "userEnteredValue"
            assert change["range"]["sheetId"] == 12
            row, column = change["range"]["startRowIndex"], change["range"]["startColumnIndex"]
            data[row][column] = deepcopy(change["rows"][0]["values"][0].get("userEnteredValue", {}))
        return Mock(execute=Mock(return_value={}))

    api.get.side_effect = get
    api.batchUpdate.side_effect = update
    client = Mock()
    client.spreadsheets.return_value = api
    monkeypatch.setattr("app.services.google_sheets_service.build_client", lambda *_: client)
    return api, data


@pytest.mark.parametrize("source", ["https://docs.google.com/spreadsheets/d/existing-id/edit#gid=12", "existing-id"])
def test_google_registration_preview_and_batch(app, google_api, source):
    api, data = google_api
    assert register(app, source, sheet_name="Team's Sheet").json()["source"] == "existing-id"
    assert request(app, "GET", "/preview").json()["rows"][0]["values"]["name"] == "Before"
    response = patch(app, {"id_column": "id", "record_id": 7, "values": {"name": "=text", "status": None}})
    assert response.status_code == 200, response.text
    assert response.json()["created_files"] == 0
    assert data[1] == [{"numberValue": 7}, {"stringValue": "=text"}, {}]
    api.batchUpdate.assert_called_once()
    assert request(app, "GET", "/status").json()["last_update_status"] == "success"


def test_google_authorization_failure_is_sanitized(app, google_api):
    api, _ = google_api
    assert register(app, "existing-id", sheet_name="Team's Sheet").status_code == 200
    api.batchUpdate.side_effect = HttpError(Response({"status": "403"}), b"credential detail")
    response = patch(app, {"row_id": 2, "values": {"name": "Changed"}})
    assert response.status_code == 403
    assert "credential detail" not in response.text
    assert request(app, "GET", "/status").json()["last_update_status"] == "failed"


def test_google_unverified_batch_reports_unknown_count(app, google_api):
    api, _ = google_api
    assert register(app, "existing-id", sheet_name="Team's Sheet").status_code == 200
    api.batchUpdate.side_effect = TimeoutError
    response = patch(app, {"row_id": 2, "values": {"name": "Changed"}})
    assert response.status_code == 502
    assert response.json()["updated_records"] is None
    assert request(app, "GET", "/status").json()["last_update_status"] == "unverified"


def test_production_requires_api_key(tmp_path):
    with pytest.raises(ValueError, match="API_KEY"):
        Settings(app_env="production", api_key=None)
    app = create_app(Settings(_env_file=None, app_env="production", api_key="secret", allowed_directories=[tmp_path]))
    assert request(app, "GET", "/status").status_code == 401
    assert request(app, "GET", "/status", headers={"X-API-Key": "secret"}).status_code == 404


def test_google_readback_mismatch_is_unverified(app, google_api):
    api, data = google_api
    assert register(app, "existing-id", sheet_name="Team's Sheet").status_code == 200
    api.batchUpdate.side_effect = None
    api.batchUpdate.return_value.execute.return_value = {}
    response = patch(app, {"row_id": 2, "values": {"name": "Changed"}})
    assert response.status_code == 502
    assert response.json()["update_status"] == "unverified"
    assert data[1][1] == {"stringValue": "Before"}
    assert request(app, "GET", "/status").json()["last_successful_update"] is None


@pytest.mark.parametrize("source_type, sheet_name", [
    ("xlsx", "Sheet1"),
    ("csv", None),
])
def test_configured_local_source(tmp_path, excel_path, csv_path, source_type, sheet_name):
    path = excel_path if source_type == "xlsx" else csv_path
    env = tmp_path / ".env"
    env.write_text(
        f"SPREADSHEET_TYPE={source_type}\nSPREADSHEET_PATH={path}\n"
        f"SPREADSHEET_NAME={sheet_name or ''}\n",
        encoding="utf-8",
    )
    app = create_app(Settings(_env_file=env, allowed_directories=[tmp_path], app_env="test"))
    preview = request(app, "GET", "/preview")
    assert preview.status_code == 200, preview.text
    assert preview.json()["source"] == str(path.resolve())
    assert preview.json()["sheet_name"] == sheet_name
    assert patch(app, {"row_id": 2, "values": {"name": "Changed"}}).status_code == 200
    assert request(app, "GET", "/preview").json()["rows"][0]["values"]["name"] == "Changed"
    assert request(app, "GET", "/status").json()["last_update_status"] == "success"
    assert set(tmp_path.iterdir()) == {excel_path, csv_path, env}


def test_registration_overrides_configured_source(tmp_path, csv_path, excel_path):
    app = create_app(Settings(
        spreadsheet_type="csv", spreadsheet_path=str(csv_path), allowed_directories=[tmp_path],
    ))
    assert register(app, excel_path, sheet_name="Missing").status_code == 404
    assert request(app, "GET", "/status").json()["source_type"] == "csv"
    assert register(app, excel_path, sheet_name="Sheet1").status_code == 200
    assert request(app, "GET", "/status").json()["source_type"] == "xlsx"
    preview = request(app, "GET", "/preview", params={"source": str(csv_path)})
    assert preview.json()["source_type"] == "csv"
    assert request(app, "GET", "/status").json()["source_type"] == "xlsx"


def test_missing_configured_local_source_is_not_created(tmp_path):
    path = tmp_path / "missing.csv"
    app = create_app(Settings(
        spreadsheet_type="csv", spreadsheet_path=str(path), allowed_directories=[tmp_path],
    ))
    assert request(app, "GET", "/preview").status_code == 404
    assert patch(app, {"row_id": 2, "values": {"name": "Changed"}}).status_code == 404
    assert list(tmp_path.iterdir()) == []


def test_configured_google_url(google_api):
    app = create_app(Settings(
        spreadsheet_type="google_sheets",
        google_spreadsheet_id="https://docs.google.com/spreadsheets/d/existing-id/edit",
        google_worksheet_name="Team's Sheet",
    ))
    assert request(app, "GET", "/status").json()["accessible"] is True
    assert request(app, "GET", "/preview").json()["source"] == "existing-id"
    response = patch(app, {"row_id": 2, "values": {"name": "Changed"}})
    assert response.status_code == 200, response.text
    google_api[0].batchUpdate.assert_called_once()


@pytest.mark.parametrize("settings, field", [
    ({"spreadsheet_type": "xlsx"}, "SPREADSHEET_PATH"),
    ({"spreadsheet_type": "csv", "spreadsheet_path": "data.xlsx"}, "SPREADSHEET_PATH"),
    ({"spreadsheet_type": "google_sheets"}, "GOOGLE_SPREADSHEET_ID"),
    ({"spreadsheet_type": "google_sheets", "google_spreadsheet_id": "https://example.com/id"},
     "GOOGLE_SPREADSHEET_ID"),
])
def test_invalid_source_configuration(settings, field):
    with pytest.raises(ValidationError, match=field):
        Settings(_env_file=None, **settings)
