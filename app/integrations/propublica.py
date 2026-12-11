"""Retrieve structured public IRS filing figures from Nonprofit Explorer."""

import re
import unicodedata
from time import sleep

import httpx

from app.core.exceptions import SpreadsheetError

ENDPOINT = "https://projects.propublica.org/nonprofits/api/v2/organizations"
SEARCH_ENDPOINT = "https://projects.propublica.org/nonprofits/api/v2/search.json"
STATE_CODES = dict(zip(
    ("alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|georgia|"
    "hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|maryland|massachusetts|"
    "michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|new hampshire|new jersey|"
    "new mexico|new york|north carolina|north dakota|ohio|oklahoma|oregon|pennsylvania|rhode island|"
    "south carolina|south dakota|tennessee|texas|utah|vermont|virginia|washington|west virginia|"
    "wisconsin|wyoming|district of columbia|puerto rico").split("|"),
    ("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ "
     "NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC PR").split(),
    strict=True,
))
METRICS = {
    "totrevenue": "total_revenue",
    "totfuncexpns": "total_expenses",
    "totassetsend": "total_assets",
    "totliabend": "total_liabilities",
}


def normalized_name(value: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", value).casefold()))


def company_name(value: str) -> str:
    tokens = normalized_name(value).split()
    if len(tokens) > 1 and tokens[-1] in {"inc", "incorporated", "corp", "corporation", "llc", "ltd"}:
        tokens.pop()
    return " ".join(tokens)


def find_eins(name: str, city: str, state: str) -> set[str]:
    name, city = company_name(name), normalized_name(city)
    if not name or not city:
        return set()
    state = STATE_CODES.get(normalized_name(state), state.upper())
    params = {"q": f'"{name}"'}
    if state in STATE_CODES.values():
        params["state[id]"] = state
    matches = set()
    page = 0
    while True:
        sleep(1)
        try:
            response = httpx.get(SEARCH_ENDPOINT, params={**params, "page": page}, timeout=10)
            if response.status_code == 429:
                raise SpreadsheetError("Public organization search is rate limited", 503)
            if response.status_code == 404 and page == 0:
                payload = response.json()
                if (isinstance(payload, dict) and payload.get("total_results") == 0
                        and payload.get("organizations") == []):
                    return set()
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            raise SpreadsheetError("Public organization search could not be completed", 502) from None
        if (not isinstance(payload, dict) or not isinstance(payload.get("organizations"), list)
                or type(payload.get("num_pages")) is not int or payload["num_pages"] < 0):
            raise SpreadsheetError("Public organization search returned an unreadable response", 502)
        for org in payload["organizations"]:
            if not isinstance(org, dict):
                continue
            if (company_name(str(org.get("name") or "")) == name
                    and normalized_name(str(org.get("city") or "")) == city
                    and str(org.get("state", "")).upper() == state):
                ein = str(org.get("ein", ""))
                if not re.fullmatch(r"[0-9]{1,9}", ein) or int(ein) == 0:
                    raise SpreadsheetError("Public organization search returned an invalid EIN", 502)
                matches.add(ein.zfill(9))
        page += 1
        if len(matches) > 1 or page >= payload["num_pages"]:
            return matches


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
