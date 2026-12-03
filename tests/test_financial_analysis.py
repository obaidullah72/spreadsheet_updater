from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.config import Settings
from app.integrations.gemini import Gemini
from app.main import create_app
from app.schemas.financial_analysis import FinancialInsights
from app.services.financial_analysis import classify, history


def filings(*rows):
    return {"source_records": {"irs_data_990": [
        {"tax_year": year, "cy_total_revenue": revenue, "cy_total_expenses": expenses}
        for year, revenue, expenses in rows
    ]}}


def test_financial_metrics_and_amended_filing():
    data = filings((2021, 100, 90), (2023, 110, 95))
    data["source_records"]["irs_data_990"].append({
        "tax_year": 2023, "amended": True, "id": 12, "total_revenue": 150, "total_expenses": 105,
        "total_assets_end_of_year": 300, "total_liabilities_end_of_year": 80,
        "tax_period_end_date": "2024-06-30",
    })
    earlier, later = history(data)
    assert earlier.net_income == 10
    assert later.net_income == 45
    assert later.net_margin == 30
    assert later.compared_to_year == 2021
    assert later.revenue_growth_pct == 50
    assert later.expense_growth_pct == 16.67
    assert later.assets == 300 and later.liabilities == 80
    assert later.assets_change is None
    assert later.filing_id == "12" and later.filings_considered == 2
    assert later.fiscal_period_end == "2024-06-30"
    assert classify([earlier, later], 2, 2).classification == "growth"


@pytest.mark.parametrize(("rows", "expected"), [
    ([(2022, 100, 80)], "insufficient_data"),
    ([(2022, 100, None)], "insufficient_data"),
    ([(2022, 120, 140)], "deficit"),
    ([(2022, 100, 120), (2023, 110, 130)], "deficit"),
    ([(2022, 100, 80), (2023, 140, 130)], "low"),
    ([(2022, 100, 100), (2023, 100, 100)], "low"),
    ([(2022, 100, 120), (2023, 150, 110)], "growth"),
])
def test_classification(rows, expected):
    assert classify(history(filings(*rows)), 2, 2).classification == expected


def test_unknown_and_zero_are_distinct():
    first, second = history(filings((2022, 0, 50), (2023, 100, None)))
    assert first.net_income == -50 and first.net_deficit == 50 and first.net_margin is None
    assert second.revenue_growth_pct is None and second.net_income is None
    assert "expenses" in second.missing_fields
    sustained = classify(history(filings((2022, 0, 1), (2024, 10, 11))), 2, 2)
    assert "latest 2 reported fiscal years" in sustained.summary


def test_flattened_columns_are_not_matched_to_years_by_index():
    result = history({"filing": {"tax_year": ["2021", "2022"], "total_revenue": [75, 20]}})
    assert [year.financial_year for year in result] == [2021, 2022]
    assert all(year.revenue is None for year in result)


def test_financial_api_and_dashboard(monkeypatch):
    app = create_app(Settings(_env_file=None, gemini_api_key=SecretStr("test-secret"), gemini_model="gemini-test"))
    service = app.state.financial_analysis

    @contextmanager
    def transaction():
        yield None

    def lookup(_, ein):
        if ein == "010015091":
            return SimpleNamespace(
                organization_id=f"ein:{ein}", ein=ein, name="Fixture",
                data=filings((2022, 70, 50), (2023, 100, 70)),
                db_synced_at=datetime(2025, 1, 1, tzinfo=timezone.utc), created_at=None,
            )
        return None

    monkeypatch.setattr(service.database, "transaction", transaction)
    monkeypatch.setattr(service.repository, "by_ein", lookup)
    monkeypatch.setattr(service.gemini, "analyze", lambda _: (None, "quota_exceeded"))
    endpoint = "/api/v1/organizations/financial-analysis"
    with TestClient(app) as client:
        page = client.get("/")
        assert page.status_code == 200 and 'id="lookup"' in page.text
        assert client.get("/dashboard-config").json()["analysis_url"] == endpoint
        assert page.headers["cache-control"] == "no-cache"
        script_url = page.text.split('src="', 1)[1].split('"', 1)[0]
        assert script_url.startswith("/dashboard-assets/dashboard.js?v=")
        script = client.get(script_url).text
        assert 'addEventListener("submit"' in script and ".padStart(9" in script
        assert client.post(endpoint, json={"ein": "bad"}).status_code == 422
        assert client.post(endpoint, json={"ein": "010000000"}).status_code == 404
        legacy = client.post(endpoint, json={"ein": "10015091"})
        assert legacy.status_code == 200 and legacy.json()["organization"]["ein"] == "010015091"
        assert client.post(endpoint, json={"ein": "1001509"}).status_code == 422
        response = client.post(endpoint, json={"ein": "01-0015091"})
        assert response.status_code == 200
        payload = response.json()
        assert payload["analysis"]["classification"] == "growth"
        assert payload["financial_history"][-1]["net_income"] == 30
        assert payload["metadata"]["gemini_status"] == "quota_exceeded"
        assert payload["insights"] is None and "test-secret" not in response.text + page.text


@pytest.mark.parametrize(("status_code", "response_content", "expected"), [
    (403, {}, "invalid_credentials"),
    (400, {"error": {"details": [{"reason": "API_KEY_INVALID"}]}}, "invalid_credentials"),
    (429, {}, "quota_exceeded"),
    (503, {}, "unavailable"),
    (200, {"candidates": []}, "invalid_response"),
])
def test_gemini_provider_errors(monkeypatch, status_code, response_content, expected):
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: httpx.Response(status_code, json=response_content))
    assert Gemini(SecretStr("test-secret"), "gemini-test").analyze({}) == (None, expected)


def test_gemini_valid_output_and_timeout(monkeypatch):
    insight = FinancialInsights(
        executive_summary="No figures are present.", revenue_trend="Unknown", expense_trend="Unknown",
        surplus_or_deficit="Unknown", strengths=[], concerns=[], significant_changes=[],
        financial_outlook="Unknown", classification_explanation="Insufficient data", missing_information=["Revenue"],
    )

    def post(url, **kwargs):
        assert "test-secret" not in url
        assert kwargs["headers"]["x-goog-api-key"] == "test-secret"
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": insight.model_dump_json()}]}}]})

    monkeypatch.setattr(httpx, "post", post)
    gemini = Gemini(SecretStr("test-secret"), "gemini-test")
    assert gemini.analyze({}) == (insight, "success")

    def timeout(*args, **kwargs):
        raise httpx.ReadTimeout("provider timeout")

    monkeypatch.setattr(httpx, "post", timeout)
    assert gemini.analyze({}) == (None, "timeout")
