"""Request models and shared spreadsheet update types."""

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, StringConstraints, model_validator

from app.core.exceptions import SpreadsheetError

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4096)]
Number = Annotated[float, Field(allow_inf_nan=False)]
CellValue = str | bool | int | Number | None


class SourceType(StrEnum):
    XLSX = "xlsx"
    CSV = "csv"
    GOOGLE_SHEETS = "google_sheets"


class SourceSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_type: SourceType | None = None
    source: Text | None = None
    sheet_name: Text | None = None

    @model_validator(mode="after")
    def require_source_for_overrides(self) -> Self:
        if self.source is None and (self.source_type is not None or self.sheet_name is not None):
            raise ValueError("Source is required when specifying source_type or sheet_name")
        return self


class PreviewQuery(SourceSelection):
    limit: int = Field(default=20, ge=0, le=1000)
    offset: int = Field(default=0, ge=0)


class RegisterRequest(SourceSelection):
    source: Text


class RecordUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    row_id: PositiveInt | None = None
    id_column: Text | None = None
    record_id: CellValue = None
    values: dict[Text, CellValue] = Field(min_length=1, max_length=256)

    @model_validator(mode="after")
    def require_one_selector(self) -> Self:
        if self.row_id is not None:
            if self.id_column is None and self.record_id is None:
                return self
        elif self.id_column is not None and self.record_id is not None and self.record_id != "":
            return self
        raise ValueError("Supply row_id or both id_column and record_id")


class UpdateRequest(SourceSelection):
    updates: list[RecordUpdate] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def limit_cells(self) -> Self:
        if sum(len(update.values) for update in self.updates) > 5000:
            raise ValueError("A batch may update up to 5000 cells")
        return self


@dataclass(frozen=True)
class Source:
    source_type: SourceType
    reference: Path | str
    sheet_name: str | None

    def info(self) -> dict:
        return {
            "source_type": self.source_type,
            "source": str(self.reference),
            "sheet_name": self.sheet_name,
        }


@dataclass(frozen=True)
class CellChange:
    row: int
    column: int
    value: CellValue


@dataclass
class Table:
    """Header and data rows in physical worksheet order."""

    header: list
    rows: list[list]

    def columns(self) -> dict[str, int]:
        columns: dict[str, int] = {}
        duplicates: dict[str, list[int]] = {}
        for index, raw in enumerate(self.header):
            name = str(raw).strip() if raw is not None else ""
            if not name:
                continue
            if name in columns:
                duplicates.setdefault(name, [columns[name]]).append(index)
            else:
                columns[name] = index
        if duplicates:
            name, positions = next(iter(duplicates.items()))
            cells = ", ".join(header_cell(column) for column in positions[:4])
            extra = f" and {len(positions) - 4} more" if len(positions) > 4 else ""
            remainder = f"; {len(duplicates) - 1} other duplicate header names" if len(duplicates) > 1 else ""
            raise SpreadsheetError(
                f"Spreadsheet has duplicate column headers: {name[:120]!r} in {cells}{extra}{remainder}", 409,
            )
        if not columns:
            raise SpreadsheetError("Spreadsheet must have a header row")
        return columns

    def value(self, row: int, column: int):
        values = self.rows[row]
        return values[column] if column < len(values) else None


def header_cell(column_index: int) -> str:
    name = ""
    column = column_index + 1
    while column:
        column, remainder = divmod(column - 1, 26)
        name = chr(65 + remainder) + name
    return f"{name}1"


def same_value(left: object, right: object) -> bool:
    """Keep booleans distinct from numbers when comparing spreadsheet values."""
    return left == right and isinstance(left, bool) == isinstance(right, bool)
