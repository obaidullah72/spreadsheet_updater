import httpx

from app.integrations import propublica
from app.services.financial_analysis import history


def test_company_search_treats_documented_empty_404_as_no_match(monkeypatch):
    def get(url, **kwargs):
        return httpx.Response(404, request=httpx.Request("GET", url), json={
            "total_results": 0, "num_pages": 0, "organizations": [],
        })

    monkeypatch.setattr(propublica, "sleep", lambda seconds: None)
    monkeypatch.setattr(propublica.httpx, "get", get)
    assert propublica.find_eins("Missing Company", "Albany", "NY") == set()


def test_company_search_checks_every_page_for_same_location(monkeypatch):
    def get(url, *, params, timeout):
        assert url == propublica.SEARCH_ENDPOINT
        assert params["state[id]"] == "NY"
        assert params["q"] == '"food bank"'
        candidates = [
            [{"ein": 10000003, "name": "FOOD BANK, INC.", "city": "Albany", "state": "NY"}],
            [{"ein": 10000004, "name": "Food Bank Inc", "city": "Buffalo", "state": "NY"},
             {"ein": 10000005, "name": "Food Bank Inc", "city": "Albany", "state": "NY"}],
        ]
        return httpx.Response(200, request=httpx.Request("GET", url), json={
            "num_pages": 2, "organizations": candidates[params["page"]],
        })

    monkeypatch.setattr(propublica, "sleep", lambda seconds: None)
    monkeypatch.setattr(propublica.httpx, "get", get)
    assert propublica.find_eins("Food Bank Inc", "Albany", "New York") == {"010000003", "010000005"}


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
