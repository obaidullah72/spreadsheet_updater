"""Retrieve structured public IRS filing figures from Nonprofit Explorer."""

from time import sleep

import httpx

from app.core.exceptions import SpreadsheetError

ENDPOINT = "https://projects.propublica.org/nonprofits/api/v2/organizations"
METRICS = {
    "totrevenue": "total_revenue",
    "totfuncexpns": "total_expenses",
    "totassetsend": "total_assets",
    "totliabend": "total_liabilities",
}


def fetch_filings(ein: str) -> dict:
    # Public lookups run serially, including retries.
    sleep(1)
    try:
        response = httpx.get(f"{ENDPOINT}/{int(ein)}.json", timeout=10)
        if response.status_code == 404:
            return {}
        if response.status_code == 429:
            raise SpreadsheetError("Public filing lookup is rate limited", 503)
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        raise SpreadsheetError("Public filing lookup could not be completed", 502) from None

    if not isinstance(payload, dict) or not isinstance(payload.get("filings_with_data"), list):
        raise SpreadsheetError("Public filing lookup returned an unreadable response", 502)
    organization = payload.get("organization")
    if not isinstance(organization, dict) or str(organization.get("ein")) != str(int(ein)):
        raise SpreadsheetError("Public filing lookup returned a different EIN", 422)
    return {"historical_filings": [
        {"tax_year": filing.get("tax_prd_yr"), "updated_at": filing.get("updated"),
         **{target: filing.get(source) for source, target in METRICS.items()}}
        for filing in payload["filings_with_data"]
        if isinstance(filing, dict) and str(filing.get("ein")) == str(int(ein))
    ]}
