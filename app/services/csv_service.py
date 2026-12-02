"""Update existing CSV records while retaining untouched records byte for byte."""

import codecs
import csv
import io
from os import stat_result
from dataclasses import dataclass
from pathlib import Path

from app.core.exceptions import SpreadsheetError
from app.repositories.spreadsheet_repository import atomic_replace
from app.schemas.spreadsheet import CellChange, Source, Table

_DELIMITERS = ",;\t|"


@dataclass
class CSVContents:
    encoding: str
    dialect: csv.Dialect
    rows: list[list[str]]
    records: list[str]


def read_csv(path: Path) -> CSVContents:
    try:
        data = path.read_bytes()
        encoding = "utf-8"
        if data.startswith(codecs.BOM_UTF8):
            encoding = "utf-8-sig"
        elif data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
            raise SpreadsheetError("CSV must use UTF-8 or BOM-marked UTF-16")
        elif data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            encoding = "utf-16-le" if data.startswith(codecs.BOM_UTF16_LE) else "utf-16-be"
            data = data[2:]
        text = data.decode(encoding)
        if "\x00" in text:
            raise SpreadsheetError("CSV contains invalid text")
        candidates = []
        for delimiter in _DELIMITERS:
            try:
                reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
                header = next(reader, [])
                if len(header) > 1:
                    candidates.append(reader.dialect)
            except csv.Error:
                continue
        if len(candidates) > 1:
            raise SpreadsheetError("CSV delimiter is ambiguous")
        dialect = candidates[0] if candidates else csv.excel()

        lines = list(io.StringIO(text, newline=""))
        reader = csv.reader(lines, dialect=dialect, strict=True)
        rows, records = [], []
        start = 0
        for row in reader:
            rows.append(row)
            records.append("".join(lines[start:reader.line_num]))
            start = reader.line_num
        if rows and any(len(row) > len(rows[0]) for row in rows[1:]):
            raise SpreadsheetError("CSV contains rows wider than its header")
        return CSVContents(encoding, dialect, rows, records)
    except PermissionError:
        raise SpreadsheetError("Spreadsheet file is inaccessible", 403) from None
    except FileNotFoundError:
        raise SpreadsheetError("Spreadsheet file does not exist", 404) from None
    except (OSError, UnicodeError, csv.Error):
        raise SpreadsheetError("Could not read CSV data with a supported encoding and delimiter") from None


class CSVService:
    def read(self, source: Source) -> Table:
        content = read_csv(Path(source.reference))
        return Table(content.rows[0], content.rows[1:]) if content.rows else Table([], [])

    def write(self, source: Source, changes: list[CellChange], snapshot: stat_result) -> None:
        path = Path(source.reference)
        content = read_csv(path)
        changed_rows: set[int] = set()
        for change in changes:
            index = change.row + 1
            row = content.rows[index]
            value = "" if change.value is None else str(change.value)
            if "\x00" in value or any(0xD800 <= ord(char) <= 0xDFFF for char in value):
                raise SpreadsheetError("CSV value contains invalid text")
            row.extend([""] * max(0, change.column + 1 - len(row)))
            row[change.column] = value
            changed_rows.add(index)

        for index in changed_rows:
            record = content.records[index]
            ending = next((end for end in ("\r\n", "\n", "\r") if record.endswith(end)), "")
            buffer = io.StringIO(newline="")
            # Quote both CR and LF even when this CSV uses only one as its line ending.
            csv.writer(buffer, dialect=content.dialect, lineterminator="\r\n").writerow(content.rows[index])
            content.records[index] = buffer.getvalue()[:-2] + ending

        encoded = "".join(content.records).encode(content.encoding)
        if content.encoding == "utf-16-le":
            encoded = codecs.BOM_UTF16_LE + encoded
        elif content.encoding == "utf-16-be":
            encoded = codecs.BOM_UTF16_BE + encoded

        def verify(candidate: Path) -> None:
            if read_csv(candidate).rows != content.rows:
                raise SpreadsheetError("CSV cell verification failed", 500)

        atomic_replace(path, snapshot, lambda stream: stream.write(encoded), verify)
