"""Resolve sources, plan validated updates, and coordinate persistence."""

from pathlib import Path

from app.core.config import Settings
from app.core.exceptions import SpreadsheetError
from app.integrations.google_sheets import spreadsheet_id
from app.repositories.spreadsheet_repository import SpreadsheetRepository, file_snapshot
from app.schemas.spreadsheet import (
    CellChange, RecordUpdate, Source, SourceSelection, SourceType, Table, UpdateRequest, same_value,
)
from app.services.csv_service import CSVService
from app.services.excel_service import ExcelService
from app.services.google_sheets_service import GoogleSheetsService
from app.utils.file_validator import validate_path


class SpreadsheetService:
    def __init__(self, settings: Settings, repository: SpreadsheetRepository):
        self.settings = settings
        self.configured_source = settings.configured_source()
        self.repository = repository
        self.local = {SourceType.XLSX: ExcelService(), SourceType.CSV: CSVService()}
        self.google = GoogleSheetsService(settings.google_application_credentials, settings.google_auth_mode)

    def resolve(self, selection: SourceSelection) -> Source:
        reference = selection.source
        if reference is None:
            active = self.repository.active()
            if active is not None:
                return active
            if self.configured_source is None:
                raise SpreadsheetError("No spreadsheet has been registered", 404)
            return self.resolve(self.configured_source)

        source_type = selection.source_type
        if source_type is None:
            if reference.startswith(("https://", "http://")):
                source_type = SourceType.GOOGLE_SHEETS
            else:
                suffix = Path(reference).suffix.lower()
                source_type = {".xlsx": SourceType.XLSX, ".csv": SourceType.CSV}.get(suffix)
                if source_type is None:
                    source_type = SourceType.GOOGLE_SHEETS
        if source_type == SourceType.GOOGLE_SHEETS:
            name = selection.sheet_name or self.settings.google_worksheet_name or self.settings.default_sheet_name
            return Source(source_type, spreadsheet_id(reference), name)
        if source_type == SourceType.CSV and selection.sheet_name is not None:
            raise SpreadsheetError("CSV files do not have worksheets")
        path = validate_path(reference, "." + source_type, self.settings.allowed_directories)
        name = None if source_type == SourceType.CSV else selection.sheet_name or self.settings.default_sheet_name
        return Source(source_type, path, name)

    def check_local_path(self, source: Source) -> None:
        if source.source_type in self.local:
            path = validate_path(str(source.reference), "." + source.source_type, self.settings.allowed_directories)
            if path != source.reference:
                raise SpreadsheetError("Registered spreadsheet path has changed", 409)

    def read(self, source: Source) -> Table:
        self.check_local_path(source)
        backend = self.local.get(source.source_type, self.google)
        return backend.read(source)

    def register(self, selection: SourceSelection) -> dict:
        source = self.resolve(selection)
        with self.repository.transaction(source):
            self.read(source).columns()
            self.repository.register(source)
        return {"success": True, "message": "Existing spreadsheet registered", **source.info()}

    def preview(self, selection: SourceSelection, limit: int, offset: int = 0) -> dict:
        source = self.resolve(selection)
        with self.repository.transaction(source):
            table = self.read(source)
        columns = table.columns()
        return {
            "success": True,
            "message": "Spreadsheet preview retrieved",
            **source.info(),
            "columns": list(columns),
            "rows": [
                {"row_id": row + 2, "values": {name: table.value(row, col) for name, col in columns.items()}}
                for row in range(offset, min(offset + limit, len(table.rows)))
            ],
            "total_rows": len(table.rows),
        }

    def status(self) -> dict:
        source = self.resolve(SourceSelection())
        access_error = None
        try:
            with self.repository.transaction(source):
                self.read(source).columns()
                status = self.repository.status(source)
            accessible = True
        except SpreadsheetError as error:
            accessible = False
            access_error = str(error)
            status = self.repository.status(source)
        return {
            "success": True, "message": "Spreadsheet status retrieved",
            **source.info(), "accessible": accessible, "access_error": access_error, **status,
        }

    def update(self, request: UpdateRequest) -> dict:
        source = self.resolve(request)
        with self.repository.transaction(source, write=True):
            try:
                backend = self.local.get(source.source_type)
                self.check_local_path(source)
                snapshot = file_snapshot(Path(source.reference)) if backend else None
                table = self.read(source)
                changes, details = self.plan(source.source_type, table, request.updates)
                if backend:
                    backend.write(source, changes, snapshot)
                else:
                    self.google.write(source, table, changes)
            except SpreadsheetError as error:
                self.repository.record_update(source, "unverified" if error.uncertain else "failed")
                raise
            except Exception:
                self.repository.record_update(source, "unverified")
                raise
            self.repository.record_update(source, "success")
        return {
            "success": True,
            "message": "Existing spreadsheet updated successfully",
            **source.info(),
            "updated_records": len({change.row for change in changes}),
            "updated_cells": len(changes),
            "created_files": 0,
            "details": details,
        }

    @staticmethod
    def plan(
        source_type: SourceType, table: Table, updates: list[RecordUpdate]
    ) -> tuple[list[CellChange], list[dict]]:
        columns = table.columns()
        changes: dict[tuple[int, int], CellChange] = {}
        details: dict[int, list[str]] = {}
        for update in updates:
            names = set(update.values)
            if update.id_column is not None:
                names.add(update.id_column)
            if not names <= columns.keys():
                raise SpreadsheetError("Requested column does not exist")

            if update.row_id is not None:
                row = update.row_id - 2
                if not 0 <= row < len(table.rows) or all(value in (None, "") for value in table.rows[row]):
                    raise SpreadsheetError("Row does not identify an existing record", 404)
            else:
                identifier = str(update.record_id) if source_type == SourceType.CSV else update.record_id
                id_column = columns[update.id_column]
                matches = [
                    row for row in range(len(table.rows))
                    if same_value(table.value(row, id_column), identifier)
                ]
                if len(matches) != 1:
                    if matches:
                        raise SpreadsheetError("Record identifier matches multiple rows", 409)
                    raise SpreadsheetError("Record identifier was not found", 404)
                row = matches[0]

            for name, value in update.values.items():
                col = columns[name]
                if (row, col) in changes:
                    raise SpreadsheetError("Multiple updates target the same cell", 409)
                existing = table.value(row, col)
                if source_type != SourceType.CSV and value not in (None, ""):
                    if isinstance(existing, bool) and not isinstance(value, bool):
                        raise SpreadsheetError("Expected a boolean value for the requested cell")
                    if type(existing) in (int, float) and type(value) not in (int, float):
                        raise SpreadsheetError("Expected a numeric value for the requested cell")
                    if isinstance(existing, str) and not isinstance(value, str):
                        raise SpreadsheetError("Expected a text value for the requested cell")
                changes[row, col] = CellChange(row, col, value)
                details.setdefault(row + 2, []).append(name)
        return list(changes.values()), [{"row_id": row, "columns": names} for row, names in details.items()]
