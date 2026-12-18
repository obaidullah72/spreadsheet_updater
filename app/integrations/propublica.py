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


GENERIC_EMAIL_DOMAINS = {
    "gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "aol.com",
    "icloud.com", "msn.com", "live.com", "comcast.net", "sbcglobal.net",
}
_SEARCH_CACHE: dict[tuple, list[dict]] = {}


def email_domain_name(email: str, website: str = "") -> str:
    raw = ""
    if "@" in email:
        raw = email.split("@", 1)[1].strip().lower()
    elif website:
        raw = re.sub(r"^https?://(www\.)?", "", website.strip().lower()).split("/")[0]
    if not raw or raw in GENERIC_EMAIL_DOMAINS:
        return ""
    base = raw.split(".")[0]
    return normalized_name(base)


def _query_propublica_orgs(query: str, state: str, city: str) -> list[dict]:
    cache_key = (query, state, city)
    if cache_key in _SEARCH_CACHE:
        return list(_SEARCH_CACHE[cache_key])
    params = {"q": f'"{query}"'}
    if state in STATE_CODES.values():
        params["state[id]"] = state
    exact_matches: list[dict] = []
    state_matches: list[dict] = []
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
                    _SEARCH_CACHE[cache_key] = []
                    return []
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
            ein = str(org.get("ein", ""))
            if not re.fullmatch(r"[0-9]{1,9}", ein) or int(ein) == 0:
                continue
            ein_str = ein.zfill(9)
            org_name = company_name(str(org.get("name") or ""))
            org_city = normalized_name(str(org.get("city") or ""))
            org_state = str(org.get("state", "")).upper()
            if state and org_state != state:
                continue
            entry = {
                "ein": ein_str,
                "name": org_name,
                "city": org_city,
                "state": org_state,
                "address": normalized_name(str(org.get("address") or "")),
                "zipcode": str(org.get("zipcode") or "").strip()[:5],
                "income_amount": org.get("income_amount") or org.get("revenue_amount"),
            }
            if org_name == query and (not city or org_city == city):
                exact_matches.append(entry)
            elif query in org_name or org_name in query:
                if city and org_city == city:
                    exact_matches.append(entry)
                elif not city:
                    state_matches.append(entry)
        page += 1
        if len(exact_matches) > 1 or page >= payload["num_pages"] or page >= 3:
            break
    result = exact_matches if exact_matches else state_matches
    _SEARCH_CACHE[cache_key] = list(result)
    return result


def _disambiguate(candidates: list[dict], address: str, annual_revenue: str) -> set[str]:
    unique_by_ein = {c["ein"]: c for c in candidates}
    if len(unique_by_ein) <= 1:
        return set(unique_by_ein.keys())

    # 1. Disambiguate by street number / address or 5-digit zip code
    norm_addr = normalized_name(address)
    zip_match = re.search(r"\b([0-9]{5})\b", address or "")
    street_num = norm_addr.split()[0] if norm_addr and norm_addr.split()[0].isdigit() else ""
    if norm_addr:
        addr_hits = [
            ein for ein, c in unique_by_ein.items()
            if (c["address"] and (c["address"] in norm_addr or norm_addr in c["address"]
                                  or (street_num and c["address"].startswith(street_num + " "))))
            or (zip_match and c["zipcode"] == zip_match.group(1))
        ]
        if len(addr_hits) == 1:
            return {addr_hits[0]}

    # 2. Disambiguate by Annual Revenue proximity if provided
    try:
        target_rev = float(str(annual_revenue).replace(",", "").replace("$", "").strip())
    except (ValueError, TypeError):
        target_rev = None
    if target_rev and target_rev > 0:
        scored = []
        for ein, c in unique_by_ein.items():
            try:
                rev = float(c["income_amount"])
                if rev > 0:
                    ratio = abs(rev - target_rev) / max(target_rev, rev)
                    if ratio <= 0.35:
                        scored.append((ratio, ein))
            except (ValueError, TypeError):
                continue
        if len(scored) == 1:
            return {scored[0][1]}
        if scored:
            scored.sort()
            if scored[0][0] < 0.15 and (len(scored) == 1 or scored[1][0] - scored[0][0] > 0.25):
                return {scored[0][1]}

    return set(unique_by_ein.keys())


def find_eins(
    name: str,
    city: str,
    state: str,
    *,
    email_company: str = "",
    email: str = "",
    alt_city: str = "",
    alt_state: str = "",
    address: str = "",
    country: str = "",
    website: str = "",
    annual_revenue: str = "",
) -> set[str]:
    if country and normalized_name(country) not in {"", "us", "usa", "united states", "united states of america"}:
        return set()
    states = [
        STATE_CODES.get(normalized_name(s), s.strip().upper())
        for s in (state, alt_state) if s and s.strip()
    ]
    states = list(dict.fromkeys(states)) or [""]
    cities = [normalized_name(c) for c in (city, alt_city) if c and c.strip()]
    cities = list(dict.fromkeys(cities)) or [""]
    names = [company_name(n) for n in (name, email_company) if n and n.strip()]
    domain_hint = email_domain_name(email, website)
    if domain_hint and len(domain_hint) >= 4:
        names.append(domain_hint)
    names = list(dict.fromkeys(n for n in names if n))

    for candidate_name in names:
        for st in states:
            for ct in cities:
                candidates = _query_propublica_orgs(candidate_name, st, ct)
                resolved = _disambiguate(candidates, address, annual_revenue)
                if len(resolved) == 1:
                    return resolved
            if cities != [""]:
                candidates = _query_propublica_orgs(candidate_name, st, "")
                resolved = _disambiguate(candidates, address, annual_revenue)
                if len(resolved) == 1:
                    return resolved
    return set()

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
