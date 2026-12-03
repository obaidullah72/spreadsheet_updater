"""Map the existing dotted worksheet headers to lossless organization documents."""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from pydantic import TypeAdapter, ValidationError

from app.core.exceptions import SpreadsheetError
from app.schemas.organization import OrganizationCreate, OrganizationId, normalize_ein
from app.schemas.spreadsheet import Table

REQUIRED_HEADERS = {"organization_key", "ein", "filing.filer_business_name"}
CONTACT_FIELDS = {
    "address": "filer_address_line1",
    "city": "filer_city",
    "state": "filer_state",
    "zip_code": "filer_zip",
    "website": "website_address",
    "email": "filer_email",
    "phone": "filer_phone_number",
    "ntee_code": "ntee_code",
    "category": "cn_category",
    "mission_description": "mission_description",
}
HISTORY = "historical_filings"
CHUNKED_COLUMN = "source_records.irs_data_990"
CHUNK_SIZE = 16_000
ID_VALIDATOR = TypeAdapter(OrganizationId)


@dataclass
class OrganizationRecord:
    organization_id: str
    ein: str
    name: str
    data: dict[str, Any]


def validate_headers(table: Table) -> dict[str, int]:
    columns = table.columns()
    if not REQUIRED_HEADERS <= columns.keys():
        raise SpreadsheetError("Organization worksheet is missing required identity or name headers", 422)
    return columns


def encode(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return value


def decode(value):
    if isinstance(value, str) and value.lstrip().startswith(("[", "{")):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


SHEETS_EPOCH = datetime(1899, 12, 30)


def decode_date(value, kind: str | None):
    if kind and type(value) in (int, float):
        date = SHEETS_EPOCH + timedelta(days=value)
        return date.date().isoformat() if kind == "DATE" else date.isoformat()
    return value


def encode_date(value, kind: str | None):
    if kind and isinstance(value, str):
        try:
            date = datetime.fromisoformat(value)
            if date.tzinfo is None:
                return (date - SHEETS_EPOCH).total_seconds() / 86400
        except ValueError:
            pass
    return value


def from_request(payload: OrganizationCreate) -> OrganizationRecord:
    data = payload.model_dump(exclude_unset=True, exclude_none=True)
    ein = data.pop("ein")
    name = data.pop("name")
    filing = data.setdefault("filing", {})
    filing_names = filing.get("filer_business_name")
    if filing_names is not None and filing_names != name and (
        not isinstance(filing_names, list) or name not in filing_names
    ):
        raise SpreadsheetError("Filing business name conflicts with organization name")
    filing.setdefault("filer_business_name", name)
    filing.setdefault("filer_ein", ein)
    filing["filer_ein"] = normalize_ein(filing["filer_ein"])
    for field, header in CONTACT_FIELDS.items():
        if field in data:
            supplied = data.pop(field)
            if header in filing and filing[header] != supplied:
                raise SpreadsheetError(f"Conflicting values for {field}")
            filing[header] = supplied
    validate_filing_eins(data, ein)
    return OrganizationRecord(f"ein:{ein}", ein, name, data)


def validate_filing_eins(data: dict, ein: str) -> None:
    for filing in [data.get("filing", {}), *data.get(HISTORY, [])]:
        values = filing.get("filer_ein")
        for value in values if isinstance(values, list) else [values]:
            if value is not None and value != "" and normalize_ein(value, from_sheet=True) != ein:
                raise SpreadsheetError("Filing EIN conflicts with organization EIN", 409)


def from_row(table: Table, row: int, columns: dict[str, int]) -> OrganizationRecord:
    key = table.value(row, columns["organization_key"])
    try:
        key = ID_VALIDATOR.validate_python(key)
    except ValidationError:
        raise SpreadsheetError("Worksheet organization ID is invalid") from None
    ein = normalize_ein(table.value(row, columns["ein"]), from_sheet=True)
    data = {}
    protected = getattr(table, "protected", lambda *_: False)
    formats = getattr(table, "number_formats", {})
    raw = {
        column: decode_date(table.value(row, index), formats.get((row + 1, index)))
        for column, index in columns.items()
        if column not in {"organization_key", "ein"}
        and not protected(row + 1, index)
    }
    part = raw.pop(f"{CHUNKED_COLUMN} [part 2]", None)
    if part:
        first = raw.get(CHUNKED_COLUMN)
        if not isinstance(first, str) or not isinstance(part, str):
            raise SpreadsheetError("Worksheet source record continuation is invalid")
        raw[CHUNKED_COLUMN] = first + part
    for column, value in raw.items():
        if value is None or value == "":
            continue
        decoded = decode(value)
        section, dot, field = column.partition(".")
        if dot:
            data.setdefault(section, {})[field] = decoded
        else:
            data[column] = decoded
    history = data.get(HISTORY, [])
    if not isinstance(history, list) or any(not isinstance(item, dict) for item in history):
        raise SpreadsheetError("Worksheet historical filings must contain a JSON list of objects")
    validate_filing_eins(data, ein)
    names = data.get("filing", {}).get("filer_business_name")
    candidates = names if isinstance(names, list) else [names]
    name = next((value.strip() for value in candidates if isinstance(value, str) and value.strip()), None)
    if name is None:
        raise SpreadsheetError("Worksheet organization name is missing")
    return OrganizationRecord(key, ein, name, data)


def flatten(record: OrganizationRecord, columns: dict[str, int]) -> tuple[dict, list[str]]:
    values = {"organization_key": record.organization_id, "ein": record.ein}
    for section, value in record.data.items():
        if isinstance(value, dict) and section not in columns:
            for field, item in value.items():
                values[f"{section}.{field}"] = encode(item)
        else:
            values[section] = encode(value)
    if CHUNKED_COLUMN in values:
        continuation = f"{CHUNKED_COLUMN} [part 2]"
        value = values[CHUNKED_COLUMN]
        if isinstance(value, str) and continuation in columns:
            values[CHUNKED_COLUMN], values[continuation] = value[:CHUNK_SIZE], value[CHUNK_SIZE:] or None
    additions = [HISTORY] if values.get(HISTORY) not in (None, "[]") and HISTORY not in columns else []
    if values.get(HISTORY) == "[]" and HISTORY not in columns:
        del values[HISTORY]
    if values.keys() - columns.keys() - set(additions):
        raise SpreadsheetError("Organization contains fields with no worksheet column", 422)
    return values, additions


def merge_records(old: dict, new: dict) -> dict:
    """Retain prior source records and archive a filing before replacing its data."""
    result = dict(old)
    history = merge_list(old.get(HISTORY, []), new.get(HISTORY, []))
    for field, value in new.items():
        if field == HISTORY or value is None:
            continue
        previous = old.get(field)
        if isinstance(previous, dict) and isinstance(value, dict):
            merged = {**previous, **{key: item for key, item in value.items() if item is not None}}
            if field == "source_records":
                merged = merge_source(previous, value)
            if field == "filing" and any(previous[k] != merged[k] for k in previous):
                history = merge_list(history, [previous], archive=True)
            value = merged
        result[field] = value
    if history or HISTORY in result or HISTORY in new:
        result[HISTORY] = history
    return result


def merge_source(old: dict, new: dict) -> dict:
    result = dict(old)
    for key, value in new.items():
        if value is None:
            continue
        previous = old.get(key)
        if previous is None or previous == value:
            result[key] = value
        elif isinstance(previous, dict) and isinstance(value, dict):
            result[key] = merge_source(previous, value)
        else:
            left = previous if isinstance(previous, list) else [previous]
            right = value if isinstance(value, list) else [value]
            result[key] = merge_list(left, right)
    return result


def merge_list(old: list, new: list, *, archive: bool = False) -> list:
    result = list(old)
    for item in new:
        if item in result:
            continue
        identifier = item.get("id") if isinstance(item, dict) else None
        if isinstance(identifier, (str, int)):
            for index, existing in enumerate(result):
                if isinstance(existing, dict) and existing.get("id") == identifier:
                    result[index] = merge_source(item, existing) if archive else merge_source(existing, item)
                    break
            else:
                result.append(item)
        else:
            result.append(item)
    return result
