import httpx

from app.integrations import propublica
from app.services.financial_analysis import history


def test_public_filing_lookup_normalizes_ein_and_preserves_zero(monkeypatch):
    def get(url, *, timeout):
        assert url.endswith("/10000003.json")
        return httpx.Response(200, request=httpx.Request("GET", url), json={
            "organization": {"ein": 10000003},
            "filings_with_data": [
                {"ein": 10000003, "tax_prd_yr": 2024, "totrevenue": 0, "totfuncexpns": 25},
                {"ein": 10000004, "tax_prd_yr": 2025, "totrevenue": 100, "totfuncexpns": 25},
            ],
            "filings_without_data": [{"tax_prd_yr": 2026}],
        })

    monkeypatch.setattr(propublica, "sleep", lambda seconds: None)
    monkeypatch.setattr(propublica.httpx, "get", get)
    [filing] = history(propublica.fetch_filings("010000003"))
    assert filing.financial_year == 2024
    assert filing.net_income == -25
