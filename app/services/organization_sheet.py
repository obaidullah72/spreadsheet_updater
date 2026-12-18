"""Organization lookup and formula-preserving writes on the configured worksheet."""

from datetime import datetime, timezone

from app.core.exceptions import SpreadsheetError
from app.schemas.organization import normalize_ein
from app.schemas.spreadsheet import CellChange, Source, same_value
from app.services.financial_analysis import classify, history
from app.services.google_sheets_service import GoogleSheetsService
from app.services.organization_mapping import OrganizationRecord, encode_date, flatten, from_row, merge_records, validate_headers


CATEGORY_COLUMN = "Categories"
SUMMARY_COLUMN = "Financial Summary"
CATEGORY_LABELS = {
    "growth": "Growth",
    "low": "Low",
    "deficit": "Cash Deficit",
    "insufficient_data": "Insufficient Data",
}


class OrganizationSheet:
    def __init__(
        self, google: GoogleSheetsService, source: Source | None, *,
        growth_min: float = 2, deficit_years: int = 2,
    ):
        self.google = google
        self.source = source
        self.growth_min = growth_min
        self.deficit_years = deficit_years

    def read(self):
        if self.source is None:
            raise SpreadsheetError("Google organization worksheet is not configured", 503)
        table = self.google.read(self.source)
        validate_headers(table)
        return table

    def category_label(self, rows):
        return CATEGORY_LABELS[classify(rows, self.growth_min, self.deficit_years).classification]

    def lookup(self, organization_id: str | None, ein: str | None = None):
        table = self.read()
        columns = table.columns()
        matches = []
        for row in range(len(table.rows)):
            key = table.value(row, columns["organization_key"])
            raw_ein = table.value(row, columns["ein"])
            try:
                normalized = normalize_ein(raw_ein, from_sheet=True)
            except SpreadsheetError:
                normalized = None
            if (organization_id is not None and key == organization_id) or (ein is not None and normalized == ein):
                matches.append(row)
        if not matches:
            return table, columns, None, None
        if len(matches) != 1:
            raise SpreadsheetError("Multiple worksheet rows match the organization ID or EIN", 409)
        row = matches[0]
        record = from_row(table, row, columns)
        if ein is None:
            for other in range(len(table.rows)):
                if other == row:
                    continue
                try:
                    other_ein = normalize_ein(table.value(other, columns["ein"]), from_sheet=True)
                except SpreadsheetError:
                    continue
                if other_ein == record.ein:
                    raise SpreadsheetError("Worksheet contains duplicate EINs for this organization", 409)
        return table, columns, row, record

    def get(self, organization_id: str) -> OrganizationRecord:
        _, _, _, record = self.lookup(organization_id)
        if record is None:
            raise SpreadsheetError("Organization was not found in the configured worksheet", 404)
        return record

    def sync(self, record: OrganizationRecord) -> datetime | None:
        table, columns, row, current = self.lookup(record.organization_id, record.ein)
        if current is not None:
            if (current.organization_id, current.ein) != (record.organization_id, record.ein):
                raise SpreadsheetError("Worksheet organization ID and EIN refer to different records", 409)
            data = merge_records(current.data, record.data)
            original, _ = flatten(current, columns)
        else:
            row = len(table.rows)
            data = record.data
            original = {}
        data = {key: value for key, value in data.items() if key not in {"updated_at", CATEGORY_COLUMN}}
        outgoing = OrganizationRecord(record.organization_id, record.ein, record.name, data)
        values, additions = flatten(outgoing, columns)
        if "updated_at" not in columns:
            additions.append("updated_at")
        if CATEGORY_COLUMN not in columns:
            additions.append(CATEGORY_COLUMN)
        values[CATEGORY_COLUMN] = self.category_label(history(record.data))
        headers = {len(table.header) + index: name for index, name in enumerate(additions)}
        columns.update({name: index for index, name in headers.items()})
        changes = []
        for name, value in values.items():
            column = columns[name]
            if table.protected(row + 1, column):
                if name == CATEGORY_COLUMN:
                    raise SpreadsheetError("Worksheet Categories cell is controlled by a formula", 409)
                continue
            previous = table.value(row, column) if current is not None else None
            if current is not None and (name == "ein" or (name in original and same_value(original[name], value))):
                continue
            value = encode_date(value, table.number_formats.get((row + 1, column)))
            if not same_value(value, previous):
                changes.append(CellChange(row, column, value))
        if not changes and not additions and current and current.data.get("updated_at"):
            return None
        stamp = datetime.now(timezone.utc).replace(microsecond=0)
        column = columns["updated_at"]
        if table.protected(row + 1, column):
            raise SpreadsheetError("Worksheet updated_at cell is controlled by a formula", 409)
        changes.append(CellChange(row, column, stamp.isoformat().replace("+00:00", "Z")))
        self.google.write(self.source, table, changes, preserve_formulas=True, headers=headers)
        return stamp

    def clean_demo(self, record: OrganizationRecord) -> None:
        table, columns, row, current = self.lookup(record.organization_id, record.ein)
        if current is None:
            return
        if (current.organization_id, current.ein) != (record.organization_id, record.ein):
            raise SpreadsheetError("Demo identifiers conflict with an existing worksheet record", 409)
        values, _ = flatten(record, columns)
        expected = from_row(table, row, columns).data
        if any(value != record.data.get(key) for key, value in expected.items() if key not in {"updated_at", CATEGORY_COLUMN}):
            raise SpreadsheetError("Demo worksheet data changed and requires manual review before cleanup", 409)
        changes = [
            CellChange(row, col, None)
            for name, col in columns.items()
            if (name in values or name in {"updated_at", CATEGORY_COLUMN}) and not table.protected(row + 1, col)
            and table.value(row, col) not in (None, "")
        ]
        self.google.write(self.source, table, changes, preserve_formulas=True)
