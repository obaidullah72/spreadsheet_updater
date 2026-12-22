from contextlib import contextmanager
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.exceptions import SpreadsheetError
from app.main import create_app
from app.services.google_sheets_service import GoogleTable
from app.services.organization_mapping import REQUIRED_HEADERS


def test_bulk_categories_by_company_updates_only_unique_matches(monkeypatch):
    app = create_app(Settings(_env_file=None, database_url="postgresql://localhost/test", api_key=None,
                              google_spreadsheet_id="test", google_worksheet_name="Org"))
    bulk = app.state.bulk_categories
    table = GoogleTable(
        ["Company", "Company City", "Company State", "Category"],
        [["Food Bank", "Albany", "NY", "Existing"], ["Food Bank", "Albany", "NY"],
         ["Ambiguous", "Albany", "NY"], ["No Match", "Albany", "NY"], ["Missing", "", "NY"]],
        1, [],
    )
    writes, lookups = [], []

    def search(name, city, state):
        lookups.append((name, city, state))
        return {"Food Bank": {"010000003"}, "Ambiguous": {"010000003", "010000004"},
                "No Match": set()}[name]

    def write(source, table, changes, *, preserve_formulas, headers):
        assert source.sheet_name == "Contacts"
        assert preserve_formulas
        assert headers == {4: "EIN"}
        writes.extend((change.row, change.column, change.value) for change in changes)

    def unavailable_database():
        raise SpreadsheetError("PostgreSQL operation failed", 503)

    monkeypatch.setattr(bulk.database, "transaction", unavailable_database)
    monkeypatch.setattr(bulk.sheet.google, "grid_titles", lambda reference: ["Contacts"])
    monkeypatch.setattr(bulk.sheet.google, "read", lambda source: table)
    monkeypatch.setattr(bulk.sheet.google, "write", write)
    monkeypatch.setattr("app.services.bulk_categories.find_eins", search)
    monkeypatch.setattr("app.services.bulk_categories.fetch_filings", lambda ein: {
        "historical_filings": [{"tax_year": 2024, "total_revenue": 100, "total_expenses": 120}],
    })
    base = "/api/v1/organizations/bulk-categories"
    with TestClient(app) as client:
        response = client.post(base + "/company")
        assert response.status_code == 202
        result = response.json()
        deadline = monotonic() + 5
        while result["status"] == "running" and monotonic() < deadline:
            result = client.get(f"{base}/{result['id']}").json()

    assert result["status"] == "completed"
    assert (result["updated"], result["unavailable"], result["skipped"]) == (2, 2, 1)
    assert {"row": 6, "outcome": "skipped", "reason": "Missing worksheet fields: Company City"} in result["issues"]
    assert len(lookups) == 3
    assert writes == [
        (0, 3, "Cash Deficit"), (0, 4, "01-0000003"),
        (1, 3, "Cash Deficit"), (1, 4, "01-0000003"),
        (2, 3, "Not Available"), (2, 4, "Not Available"),
        (3, 3, "Not Available"), (3, 4, "Not Available"),
    ]


def test_bulk_categories_by_company_assigns_low_cash_and_skips_insufficient_data(monkeypatch):
    app = create_app(Settings(_env_file=None, database_url="postgresql://localhost/test", api_key=None,
                              google_spreadsheet_id="test", google_worksheet_name="Org"))
    bulk = app.state.bulk_categories
    table = GoogleTable(
        ["Company", "Company City", "Company State"],
        [["Steady Org", "Albany", "NY"], ["Single Year Org", "Albany", "NY"]],
        1, [],
    )
    writes = []

    def search(name, city, state):
        return {"Steady Org": {"010000010"}, "Single Year Org": {"010000011"}}[name]

    def filings(ein):
        if ein == "010000010":
            return {"historical_filings": [
                {"tax_year": 2023, "total_revenue": 100, "total_expenses": 90},
                {"tax_year": 2024, "total_revenue": 100, "total_expenses": 90},
            ]}
        return {"historical_filings": [{"tax_year": 2024, "total_revenue": 100, "total_expenses": 90}]}

    def write(source, table, changes, *, preserve_formulas, headers):
        assert headers == {3: "Category", 4: "EIN"}
        writes.extend((change.row, change.column, change.value) for change in changes)

    def unavailable_database():
        raise SpreadsheetError("PostgreSQL operation failed", 500)

    monkeypatch.setattr(bulk.database, "transaction", unavailable_database)
    monkeypatch.setattr(bulk.sheet.google, "grid_titles", lambda reference: ["Org"])
    monkeypatch.setattr(bulk.sheet.google, "read", lambda source: table)
    monkeypatch.setattr(bulk.sheet.google, "write", write)
    monkeypatch.setattr("app.services.bulk_categories.find_eins", search)
    monkeypatch.setattr("app.services.bulk_categories.fetch_filings", filings)

    base = "/api/v1/organizations/bulk-categories"
    with TestClient(app) as client:
        result = client.post(base + "/company").json()
        deadline = monotonic() + 5
        while result["status"] == "running" and monotonic() < deadline:
            result = client.get(f"{base}/{result['id']}").json()

    assert result["status"] == "completed"
    assert (result["updated"], result["unavailable"]) == (1, 1)
    assert writes == [
        (0, 3, "Low"),
        (0, 4, "01-0000010"),
        (1, 3, "Not Available"),
        (1, 4, "01-0000011"),
    ]


def test_bulk_categories_across_batches(monkeypatch):
    app = create_app(Settings(_env_file=None, api_key=None))
    bulk = app.state.bulk_categories
    bulk.sheet.source = object()
    headers = [*sorted(REQUIRED_HEADERS), "Categories", "Notes"]
    ein_column = headers.index("ein")
    category_column = headers.index("Categories")

    def row(ein, category="Old"):
        values = ["Listed"] * len(headers)
        values[ein_column] = ein
        values[category_column] = category
        values[-1] = "Keep"
        return values

    inputs = [row(f"120000{i:03d}") for i in range(205)]
    inputs.extend([row(None), row("bad"), row("130000001"), row("130000002"),
                   row("12-0000000"), row("120000001", "Growth"), row("130000003")])
    table = GoogleTable(headers, inputs, 1, [], formulas={(2, category_column): ("=A1", False)})
    originals = [values.copy() for values in inputs]
    entered, release = Event(), Event()
    lookups, batches = [], []

    def read(source):
        entered.set()
        assert release.wait(5)
        return table

    def write(source, snapshot, changes, *, preserve_formulas, headers):
        assert preserve_formulas and headers == {}
        assert snapshot is table
        batches.append(len(changes))
        for change in changes:
            assert change.column == category_column
            table.rows[change.row][change.column] = change.value

    @contextmanager
    def transaction():
        yield object()

    def by_ein(session, ein):
        lookups.append(ein)
        if ein == "130000001":
            return None
        if ein == "130000002":
            return SimpleNamespace(data={})
        if ein == "130000003":
            raise SpreadsheetError("Stored record failed")
        return SimpleNamespace(data={"historical_filings": [
            {"tax_year": 2022, "total_revenue": 100, "total_expenses": 100},
            {"tax_year": 2023, "total_revenue": 130, "total_expenses": 100},
        ]})

    monkeypatch.setattr(bulk.sheet.google, "read", read)
    monkeypatch.setattr(bulk.sheet.google, "write", write)
    monkeypatch.setattr(bulk.database, "transaction", transaction)
    monkeypatch.setattr(bulk.repository, "lock_sheet", lambda session: None)
    monkeypatch.setattr(bulk.repository, "by_ein", by_ein)

    with TestClient(app) as client:
        url = "/api/v1/organizations/bulk-categories"
        try:
            response = client.post(url)
            assert response.status_code == 202
            run_id = response.json()["id"]
            assert entered.wait(3)
            assert client.post(url).json()["id"] == run_id
            assert client.get(f"{url}/{run_id}").json()["status"] == "running"
        finally:
            release.set()
        deadline = monotonic() + 5
        while True:
            result = client.get(f"{url}/{run_id}").json()
            if result["status"] != "running":
                break
            assert monotonic() < deadline
            sleep(0.01)

    assert result["status"] == "completed"
    assert result["total"] == result["processed"] == 212
    assert result["successful"] == 206
    assert result["updated"] == 205
    assert result["skipped"] == 2
    assert result["unavailable"] == 2
    assert result["failed"] == 2
    assert {issue["reason"] for issue in result["issues"]} >= {"Missing EIN", "Invalid EIN"}
    assert lookups.count("120000000") == lookups.count("120000001") == 1
    assert max(batches) == 100
    for index, (before, after) in enumerate(zip(originals, table.rows, strict=True)):
        expected = before.copy()
        if index != 1 and (index < 205 or index == 209):
            expected[category_column] = "Growth"
        elif index in (207, 208):
            expected[category_column] = "Not Available"
        assert after == expected


def test_bulk_categories_reports_setup_failure():
    app = create_app(Settings(_env_file=None, api_key=None, google_spreadsheet_id=None))
    with TestClient(app) as client:
        url = "/api/v1/organizations/bulk-categories"
        run_id = client.post(url).json()["id"]
        deadline = monotonic() + 5
        while True:
            result = client.get(f"{url}/{run_id}").json()
            if result["status"] != "running":
                break
            assert monotonic() < deadline
            sleep(0.01)
        assert result["status"] == "failed"
        assert "worksheet is not configured" in result["error"]


def test_report_run_uses_worksheet_then_public_filings(monkeypatch):
    app = create_app(Settings(_env_file=None, api_key=None))
    bulk = app.state.bulk_categories
    bulk.sheet.source = object()
    table = GoogleTable(
        ["organization_key", "ein", "filing.filer_business_name", "Categories",
         "historical_filings", "Notes"],
        [
            ["stored", "120000001", "Stored", "", "", "Keep"],
            ["sheet", "120000002", "From worksheet", "", '[{"tax_year":2024,"revenue":100,"expenses":120}]', "Keep"],
            ["public", "010000003", "Public", "", "", "Keep"],
            ["duplicate", "01-0000003", "Duplicate", "", "", "Keep"],
            ["missing", "120000004", "Missing", "Prior", "", "Keep"],
            ["error", "120000005", "Lookup error", "Prior", "", "Keep"],
        ],
        1, [],
    )
    entered, release = Event(), Event()
    public_eins = []

    @contextmanager
    def transaction():
        yield object()

    def by_ein(session, ein):
        if ein == "120000001":
            return SimpleNamespace(data={"filing": {"tax_year": 2024, "revenue": 100, "expenses": 120}})
        return None

    def public_filings(ein):
        public_eins.append(ein)
        if ein == "010000003":
            entered.set()
            assert release.wait(5)
            return {"historical_filings": [
                {"tax_year": 2023, "revenue": 100, "expenses": 95},
                {"tax_year": 2024, "revenue": 100, "expenses": 80},
            ]}
        if ein == "120000005":
            raise SpreadsheetError("Public filing lookup failed", 422)
        return {}

    def write(source, snapshot, changes, *, preserve_formulas, headers):
        assert preserve_formulas and not headers
        for change in changes:
            assert change.column == 3
            table.rows[change.row][change.column] = change.value

    monkeypatch.setattr(bulk.sheet.google, "read", lambda source: table)
    monkeypatch.setattr(bulk.sheet.google, "write", write)
    monkeypatch.setattr(bulk.database, "transaction", transaction)
    monkeypatch.setattr(bulk.repository, "lock_sheet", lambda session: None)
    monkeypatch.setattr(bulk.repository, "by_ein", by_ein)
    monkeypatch.setattr("app.services.bulk_categories.fetch_filings", public_filings)

    with TestClient(app) as client:
        url = "/api/v1/organizations/bulk-categories"
        try:
            result = client.post(f"{url}?generate_reports=true")
            assert result.status_code == 202
            run_id = result.json()["id"]
            assert entered.wait(3)
            assert client.post(url).status_code == 409
        finally:
            release.set()
        deadline = monotonic() + 5
        while True:
            run = client.get(f"{url}/{run_id}").json()
            if run["status"] != "running":
                break
            assert monotonic() < deadline
            sleep(0.01)

    assert run["status"] == "completed"
    assert run["processed"] == 6
    assert run["reports_generated"] == 2
    assert run["unavailable"] == run["failed"] == 1
    assert public_eins == ["010000003", "120000004", "120000005"]
    assert [row[3] for row in table.rows] == ["Cash Deficit", "Cash Deficit", "Growth", "Growth", "Not Available", "Prior"]
    assert [row[-1] for row in table.rows] == ["Keep"] * 6
    assert [report["source"] for report in run["reports"]] == ["Google Sheets", "ProPublica"]
    assert run["reports"][1]["rows"] == [4, 5]
    assert run["reports"][1]["financial_history"][-1]["net_income"] == 20