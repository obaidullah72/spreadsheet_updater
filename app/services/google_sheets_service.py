"""Read existing Google worksheets and issue atomic, narrowly scoped cell updates."""

import math
from dataclasses import dataclass
from pathlib import Path

from app.core.exceptions import SpreadsheetError
from app.integrations.google_sheets import build_client, execute
from app.schemas.spreadsheet import CellChange, CellValue, Source, Table, same_value

_FIELDS = "sheets(properties(sheetId,sheetType),merges,data(startRow,startColumn,rowData(values(userEnteredValue,effectiveValue))))"


@dataclass
class GoogleTable(Table):
    sheet_id: int
    merges: list[dict]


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
    def __init__(self, credentials_path: Path | None):
        self.credentials_path = credentials_path

    def read(self, source: Source) -> GoogleTable:
        api = build_client(self.credentials_path).spreadsheets()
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
        return GoogleTable(
            rows[0] if rows else [], rows[1:], sheet["properties"]["sheetId"], sheet.get("merges", []),
        )

    def write(self, source: Source, table: GoogleTable, changes: list[CellChange]) -> None:
        requests, expected = [], []
        sheet_range = _range(source.sheet_name)
        for change in changes:
            row, column = change.row + 1, change.column
            for merge in table.merges:
                start = (merge.get("startRowIndex", 0), merge.get("startColumnIndex", 0))
                if (start[0] <= row < merge["endRowIndex"]
                    and start[1] <= column < merge["endColumnIndex"]
                    and (row, column) != start):
                    raise SpreadsheetError("Cannot update a non-anchor merged cell")
            entered = _entered_value(change.value)
            requests.append({"updateCells": {
                "start": {"sheetId": table.sheet_id, "rowIndex": row, "columnIndex": column},
                "rows": [{"values": [{"userEnteredValue": entered} if entered else {}]}],
                "fields": "userEnteredValue",
            }})
            expected.append(entered)

        api = build_client(self.credentials_path).spreadsheets()
        kwargs = {"spreadsheetId": str(source.reference)}
        execute(lambda: api.batchUpdate(**kwargs, body={"requests": requests}), write=True)
        try:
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
