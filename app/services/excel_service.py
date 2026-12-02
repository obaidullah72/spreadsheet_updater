"""Read and safely update existing OpenPyXL workbooks."""

import re
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, time
from os import stat_result
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.cell.rich_text import CellRichText
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet.formula import ArrayFormula, DataTableFormula

from app.core.exceptions import SpreadsheetError
from app.repositories.spreadsheet_repository import atomic_replace
from app.schemas.spreadsheet import CellChange, CellValue, Source, Table, same_value

_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


@contextmanager
def open_sheet(path: Path, name: str | None, *, updating: bool = False) -> Iterator:
    try:
        with path.open("rb") as stream, warnings.catch_warnings(record=True) as notices:
            workbook = load_workbook(stream, rich_text=True)
        if updating and any("will be removed" in str(notice.message) for notice in notices):
            workbook.close()
            raise SpreadsheetError("Workbook contains Excel features that cannot be preserved", 409)
    except PermissionError:
        raise SpreadsheetError("Spreadsheet file is inaccessible", 403) from None
    except FileNotFoundError:
        raise SpreadsheetError("Spreadsheet file does not exist", 404) from None
    except (OSError, ValueError, KeyError, IndexError, TypeError, BadZipFile, ParseError, InvalidFileException):
        raise SpreadsheetError("Could not read the Excel workbook", 422) from None
    try:
        if name not in workbook.sheetnames or not hasattr(workbook[name], "iter_rows"):
            raise SpreadsheetError("Worksheet does not exist", 404)
        yield workbook, workbook[name]
    finally:
        workbook.close()


def _display(value: object):
    if isinstance(value, CellRichText):
        return str(value)
    if isinstance(value, ArrayFormula):
        return value.text
    if isinstance(value, DataTableFormula):
        return value.ref
    if isinstance(value, float) and not float("-inf") < value < float("inf"):
        return str(value)
    return value


class ExcelService:
    def read(self, source: Source) -> Table:
        with open_sheet(Path(source.reference), source.sheet_name) as (_, sheet):
            rows = [[_display(value) for value in row] for row in sheet.values]
        while len(rows) > 1 and all(value in (None, "") for value in rows[-1]):
            rows.pop()
        return Table(rows[0], rows[1:]) if rows else Table([], [])

    def write(self, source: Source, changes: list[CellChange], snapshot: stat_result) -> None:
        path = Path(source.reference)
        with ZipFile(path) as archive:
            original_parts = set(archive.namelist())
        with open_sheet(path, source.sheet_name, updating=True) as (workbook, sheet):
            if sheet.protection.sheet:
                raise SpreadsheetError("Worksheet is protected", 403)
            prepared = []
            for change in changes:
                cell = sheet.cell(change.row + 2, change.column + 1)
                if isinstance(cell, MergedCell):
                    raise SpreadsheetError("Cannot update a non-anchor merged cell")
                if isinstance(cell.value, (ArrayFormula, DataTableFormula)):
                    raise SpreadsheetError("Cannot replace an array or data-table formula")
                prepared.append((cell, self.prepare(cell.value, change.value)))

            for cell, value in prepared:
                cell.value = value
                if isinstance(value, str):
                    cell.data_type = "s"

            def verify(candidate: Path) -> None:
                with ZipFile(candidate) as saved_archive:
                    removed = original_parts.difference(saved_archive.namelist())
                if removed - {"xl/sharedStrings.xml", "xl/calcChain.xml"}:
                    raise SpreadsheetError("Workbook contains Excel parts that cannot be preserved", 409)
                with open_sheet(candidate, source.sheet_name) as (_, saved):
                    for cell, expected in prepared:
                        actual = saved[cell.coordinate].value
                        if isinstance(actual, datetime) and type(expected) is date:
                            actual = actual.date()
                        if not same_value(actual, expected):
                            raise SpreadsheetError("Excel cell verification failed", 500)

            atomic_replace(path, snapshot, workbook.save, verify)

    @staticmethod
    def prepare(existing: object, value: CellValue):
        if value is None or value == "":
            return None
        if isinstance(value, str) and (len(value) > 32767 or _INVALID_XML.search(value)):
            raise SpreadsheetError("Value exceeds Excel text limits or contains invalid characters")
        if type(existing) in (datetime, date, time):
            if isinstance(value, str):
                try:
                    parsed = type(existing).fromisoformat(value)
                    if getattr(parsed, "tzinfo", None) is None and getattr(parsed, "microsecond", 0) % 1000 == 0:
                        return parsed
                except ValueError:
                    pass
            raise SpreadsheetError("Expected a compatible ISO date or time")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            try:
                if abs(value) > 9.99999999999999e307 or float(format(value, ".16g")) != value:
                    raise ValueError
            except (ValueError, OverflowError):
                raise SpreadsheetError("Number cannot be stored exactly in Excel") from None
        return value
