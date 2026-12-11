"""Read existing Google worksheets and issue atomic, narrowly scoped cell updates."""

import math
from dataclasses import dataclass, field
from pathlib import Path

from app.core.exceptions import SpreadsheetError
from app.integrations.google_sheets import build_client, execute, google_credentials, refresh_credentials, sheets_client
from app.schemas.spreadsheet import CellChange, CellValue, Source, Table, same_value

_FIELDS = "sheets(properties(sheetId,sheetType,gridProperties(rowCount,columnCount)),merges,data(startRow,startColumn,rowData(values(userEnteredValue,effectiveValue,effectiveFormat(numberFormat(type))))))"


@dataclass
class GoogleTable(Table):
    sheet_id: int
    merges: list[dict]
    row_capacity: int = 0
    column_capacity: int = 0
    formulas: dict[tuple[int, int], tuple[str, bool]] = field(default_factory=dict)
    derived: set[tuple[int, int]] = field(default_factory=set)
    number_formats: dict[tuple[int, int], str] = field(default_factory=dict)

    def protected(self, row: int, column: int) -> bool:
        position = (row, column)
        return position in self.formulas or position in self.derived


def _range(name: str | None) -> str:
    return "'" + (name or "").replace("'", "''") + "'"


def _value(cell: dict):
    value = cell.get("userEnteredValue") or cell.get("effectiveValue") or {}
    scalar = next(iter(value.values()), None)
    return scalar.get("message", scalar.get("type")) if isinstance(scalar, dict) else scalar


def _entered_value(value: CellValue) -> dict:
    if value is None or value == "":
        return {}
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, str):
        if len(value) > 50000 or any(0xD800 <= ord(char) <= 0xDFFF for char in value):
            raise SpreadsheetError("Value exceeds Google Sheets text limits or contains invalid characters")
        return {"stringValue": value}
    try:
        if not math.isfinite(value) or float(value) != value:
            raise ValueError
    except (ValueError, OverflowError):
        raise SpreadsheetError("Number cannot be stored exactly in Google Sheets") from None
    return {"numberValue": value}


class GoogleSheetsService:
    def __init__(self, credentials_path: Path | None, auth_mode: str = "service_account"):
        self.credentials_path = credentials_path
        self.auth_mode = auth_mode

    def client(self):
        if self.auth_mode == "adc":
            return build_client(self.credentials_path, self.auth_mode)
        return build_client(self.credentials_path)

    def grid_titles(self, reference: str) -> list[str]:
        api = self.client().spreadsheets()
        data = execute(lambda: api.get(
            spreadsheetId=reference, fields="sheets(properties(title,sheetType))",
        ))
        return [
            tab["properties"]["title"] for tab in data.get("sheets", [])
            if tab["properties"].get("sheetType", "GRID") == "GRID"
        ]

    def status(self, source: Source | None) -> dict:
        state = {
            "status": "unavailable", "authentication": "not_checked",
            "api_accessibility": "not_checked", "spreadsheet_accessible": False,
            "worksheet_available": False,
        }
        if source is None:
            return {**state, "status": "not_configured"}
        try:
            credentials = google_credentials(self.credentials_path, self.auth_mode)
            refresh_credentials(credentials)
            state["authentication"] = "authenticated"
            api = sheets_client(credentials, timeout=10).spreadsheets()
            data = execute(lambda: api.get(
                spreadsheetId=str(source.reference), fields="sheets(properties(title,sheetType))",
            ))
            state["api_accessibility"] = "available"
            state["spreadsheet_accessible"] = True
            state["worksheet_available"] = any(
                tab["properties"]["title"] == source.sheet_name
                and tab["properties"].get("sheetType", "GRID") == "GRID"
                for tab in data.get("sheets", [])
            )
            if state["worksheet_available"]:
                state["status"] = "connected"
            else:
                state["error"] = "Configured Google worksheet is missing or is not a grid"
        except SpreadsheetError as exc:
            key = "api_accessibility" if state["authentication"] == "authenticated" else "authentication"
            state[key] = "failed"
            state["error"] = str(exc)
        return state

    def read(self, source: Source) -> GoogleTable:
        api = self.client().spreadsheets()
        data = execute(lambda: api.get(
            spreadsheetId=str(source.reference), ranges=[_range(source.sheet_name)], fields=_FIELDS,
        ))
        sheets = data.get("sheets", [])
        if not sheets or sheets[0]["properties"].get("sheetType", "GRID") != "GRID":
            raise SpreadsheetError("Google worksheet is missing or is not a grid", 404)
        sheet = sheets[0]
        grid = next(iter(sheet.get("data", [])), {})
        rows = [[_value(cell) for cell in row.get("values", [])] for row in grid.get("rowData", [])]
        while len(rows) > 1 and all(value in (None, "") for value in rows[-1]):
            rows.pop()
        properties = sheet["properties"]
        dimensions = properties.get("gridProperties", {})
        formulas = {
            (row_index, column_index): (
                cell["userEnteredValue"]["formulaValue"], "errorValue" in cell.get("effectiveValue", {}),
            )
            for row_index, row in enumerate(grid.get("rowData", []))
            for column_index, cell in enumerate(row.get("values", []))
            if "formulaValue" in cell.get("userEnteredValue", {})
        }
        derived, formats = set(), {}
        for row_index, row in enumerate(grid.get("rowData", [])):
            for column_index, cell in enumerate(row.get("values", [])):
                position = (row_index, column_index)
                if cell.get("effectiveValue") and not cell.get("userEnteredValue"):
                    derived.add(position)
                kind = cell.get("effectiveFormat", {}).get("numberFormat", {}).get("type")
                if kind in {"DATE", "DATE_TIME"}:
                    formats[position] = kind
        return GoogleTable(
            rows[0] if rows else [], rows[1:], properties["sheetId"], sheet.get("merges", []),
            dimensions.get("rowCount", 0), dimensions.get("columnCount", 0), formulas, derived, formats,
        )

    def write(self, source: Source, table: GoogleTable, changes: list[CellChange], *, preserve_formulas: bool = False, headers: dict[int, str] | None = None) -> None:
        requests, expected = [], []
        sheet_range = _range(source.sheet_name)
        if preserve_formulas:
            row_count = max((change.row + 2 for change in changes), default=0)
            column_count = max([0, *(change.column + 1 for change in changes), *(col + 1 for col in (headers or {}))])
            for dimension, needed, capacity in (
                ("ROWS", row_count, table.row_capacity),
                ("COLUMNS", column_count, table.column_capacity),
            ):
                if capacity and needed > capacity:
                    requests.append({"appendDimension": {
                        "sheetId": table.sheet_id, "dimension": dimension, "length": needed - capacity,
                    }})
        for change in [*(CellChange(-1, col, name) for col, name in (headers or {}).items()), *changes]:
            row, column = change.row + 1, change.column
            for merge in table.merges:
                start = (merge.get("startRowIndex", 0), merge.get("startColumnIndex", 0))
                if (start[0] <= row < merge["endRowIndex"]
                    and start[1] <= column < merge["endColumnIndex"]
                    and (row, column) != start):
                    raise SpreadsheetError("Cannot update a non-anchor merged cell")
            if preserve_formulas and table.protected(row, column):
                raise SpreadsheetError("Organization update would overwrite a formula", 409)
            entered = _entered_value(change.value)
            requests.append({"updateCells": {
                "range": {
                    "sheetId": table.sheet_id,
                    "startRowIndex": row, "endRowIndex": row + 1,
                    "startColumnIndex": column, "endColumnIndex": column + 1,
                },
                "rows": [{"values": [{"userEnteredValue": entered} if entered else {}]}],
                "fields": "userEnteredValue",
            }})
            expected.append(entered)

        if not requests:
            return
        api = self.client().spreadsheets()
        kwargs = {"spreadsheetId": str(source.reference)}
        execute(lambda: api.batchUpdate(**kwargs, body={"requests": requests}), write=True)
        try:
            if preserve_formulas:
                verified = self.read(source)
                if verified.sheet_id != table.sheet_id or any(
                    position not in verified.formulas
                    or verified.formulas[position][0] != formula
                    or (verified.formulas[position][1] and not had_error)
                    for position, (formula, had_error) in table.formulas.items()
                ):
                    raise SpreadsheetError("Existing formulas changed or developed errors")
                expected_headers = {index: name for index, name in enumerate(table.header)}
                expected_headers.update(headers or {})
                if any(
                    not same_value(verified.header[col] if col < len(verified.header) else None, name)
                    for col, name in expected_headers.items()
                ):
                    raise SpreadsheetError("Organization header verification failed")
                if any(not same_value(
                    verified.value(change.row, change.column) if change.row < len(verified.rows) else None,
                    change.value,
                ) for change in changes):
                    raise SpreadsheetError("Organization cell verification failed")
                return
            result = execute(lambda: api.get(
                **kwargs, ranges=[sheet_range], fields="sheets(properties(sheetId),data(rowData(values(userEnteredValue))))",
            ))
            sheet = result["sheets"][0]
            if sheet["properties"]["sheetId"] != table.sheet_id:
                raise SpreadsheetError("Google worksheet changed during verification")
            grids = sheet.get("data", [])
            rows = grids[0].get("rowData", []) if grids else []
            for change, desired in zip(changes, expected, strict=True):
                row_index = change.row + 1
                values = rows[row_index].get("values", []) if row_index < len(rows) else []
                actual = values[change.column].get("userEnteredValue", {}) if change.column < len(values) else {}
                if actual.keys() != desired.keys() or any(
                    not same_value(actual[key], value) for key, value in desired.items()
                ):
                    raise SpreadsheetError("Google Sheets cell verification failed")
        except (SpreadsheetError, KeyError, IndexError, TypeError):
            raise SpreadsheetError("Google Sheets write was accepted but verification failed", 502, uncertain=True) from None
