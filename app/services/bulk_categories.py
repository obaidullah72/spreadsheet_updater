"""Background category runs for the configured organization worksheet."""

from collections import defaultdict
from threading import Lock, Thread
from time import sleep
from uuid import uuid4

from app.core.exceptions import SpreadsheetError
from app.core.logging import logger
from app.integrations.propublica import fetch_filings
from app.repositories.organization_repository import OrganizationRepository
from app.schemas.organization import normalize_ein
from app.schemas.spreadsheet import CellChange, same_value
from app.services.financial_analysis import classify, history
from app.services.organization_mapping import from_row
from app.services.organization_sheet import CATEGORY_COLUMN, CATEGORY_LABELS

BATCH_SIZE = 100


def retry(operation):
    for attempt in range(3):
        try:
            return operation()
        except SpreadsheetError as exc:
            if exc.uncertain or exc.status_code not in {502, 503} or attempt == 2:
                raise
            sleep(2 ** attempt)


class BulkCategories:
    def __init__(self, database, sheet):
        self.database = database
        self.sheet = sheet
        self.repository = OrganizationRepository()
        self.lock = Lock()
        self.current = None
        self.recent = {}

    def start(self, generate_reports=False):
        with self.lock:
            if self.current is not None and self.current["status"] == "running":
                if self.current["generate_reports"] != generate_reports:
                    raise SpreadsheetError("A different category run is already in progress", 409)
                return self.snapshot(self.current)
            if self.current is not None:
                self.recent[self.current["id"]] = self.current
                if len(self.recent) > 4:
                    del self.recent[next(iter(self.recent))]
            self.current = dict(
                id=uuid4().hex, status="running", total=None, processed=0,
                successful=0, updated=0, skipped=0, unavailable=0, failed=0,
                generate_reports=generate_reports, reports_generated=0, reports=[], issues=[], error=None,
            )
            try:
                Thread(target=self.run, args=(generate_reports,), name="bulk-categories", daemon=True).start()
            except RuntimeError:
                self.current.update(status="failed", error="The category worker could not start.")
            return self.snapshot(self.current)

    @staticmethod
    def snapshot(run):
        return {**run, "issues": [] if run["status"] == "running" else list(run["issues"]),
                "reports": [] if run["status"] == "running" else list(run["reports"])}

    def get(self, run_id):
        with self.lock:
            run = self.current if self.current and self.current["id"] == run_id else self.recent.get(run_id)
            if run is None:
                raise SpreadsheetError("Category run was not found", 404)
            return self.snapshot(run)

    def record(self, rows, outcome, reason=None):
        with self.lock:
            self.current["processed"] += len(rows)
            self.current[outcome] += len(rows)
            if outcome == "updated":
                self.current["successful"] += len(rows)
            if reason:
                self.current["issues"].extend(
                    {"row": row + 2, "outcome": outcome, "reason": reason} for row in rows
                )

    def stored_history(self, ein):
        with self.database.transaction() as session:
            organization = self.repository.by_ein(session, ein)
            return history(organization.data) if organization else []

    def generate_report(self, table, columns, rows, ein):
        source = "Google Sheets"
        for row in rows:
            try:
                financial_history = history(from_row(table, row, columns).data)
            except SpreadsheetError:
                continue
            if any(year.net_income is not None for year in financial_history):
                break
        else:
            source = "ProPublica"
            if ein.startswith("00"):
                return None
            financial_history = history(retry(lambda: fetch_filings(ein)))
            if not any(year.net_income is not None for year in financial_history):
                return None

        classification = classify(financial_history, self.sheet.growth_min, self.sheet.deficit_years)
        report = {
            "ein": ein, "rows": [row + 2 for row in rows], "source": source,
            "category": CATEGORY_LABELS[classification.classification],
            "summary": classification.summary,
            "financial_history": [year.model_dump() for year in financial_history],
        }
        with self.lock:
            self.current["reports_generated"] += 1
            self.current["reports"].append(report)
        return report["category"]

    def write(self, sheet_id, pending):
        try:
            with self.database.transaction() as session:
                self.repository.lock_sheet(session)
                unchanged, updated = self.write_current(sheet_id, pending)
        except SpreadsheetError as exc:
            if not exc.uncertain and exc.status_code in {409, 422} and len(pending) > 1:
                middle = len(pending) // 2
                self.write(sheet_id, pending[:middle])
                self.write(sheet_id, pending[middle:])
                return
            self.record([row for row, _, _ in pending], "failed", str(exc))

        else:
            self.record(unchanged, "successful")
            self.record(updated, "updated")

    def write_current(self, sheet_id, pending):
        source = self.sheet.source
        table = retry(self.sheet.read)
        if table.sheet_id != sheet_id:
            raise SpreadsheetError("The configured worksheet changed during the run", 404)
        columns = table.columns()
        category = (columns[CATEGORY_COLUMN] if CATEGORY_COLUMN in columns
                    else max(len(table.header), max(map(len, table.rows), default=0)))
        headers = {} if CATEGORY_COLUMN in columns else {category: CATEGORY_COLUMN}
        changes, unchanged = [], []
        for row, ein, label in pending:
            try:
                current_ein = normalize_ein(table.value(row, columns["ein"]), from_sheet=True)
            except (IndexError, SpreadsheetError):
                current_ein = None
            if current_ein != ein:
                raise SpreadsheetError("Worksheet row no longer matches its original EIN", 409)
            if table.protected(row + 1, category):
                raise SpreadsheetError("Worksheet Categories cell is controlled by a formula", 409)
            if same_value(table.value(row, category), label):
                unchanged.append(row)
            else:
                changes.append(CellChange(row, category, label))
        if changes:
            retry(lambda: self.sheet.google.write(source, table, changes, preserve_formulas=True, headers=headers))
        return unchanged, [change.row for change in changes]

    def run(self, generate_reports):
        try:
            table = retry(self.sheet.read)
            columns = table.columns()
            ein_column = columns["ein"]
            listed = [row for row, values in enumerate(table.rows)
                      if any(value not in (None, "") for value in values)]
            with self.lock:
                self.current["total"] = len(listed)
            groups = defaultdict(list)
            for row in listed:
                raw = table.value(row, ein_column)
                try:
                    ein = normalize_ein(raw, from_sheet=True)
                except SpreadsheetError:
                    reason = "Missing EIN" if raw is None or str(raw).strip() == "" else "Invalid EIN"
                    self.record([row], "skipped", reason)
                else:
                    groups[ein].append(row)
            pending = []
            for ein, rows in groups.items():
                try:
                    stored = retry(lambda: self.stored_history(ein))
                    label = self.sheet.category_label(stored) if stored else None
                except Exception as exc:
                    logger.warning("Bulk category analysis failed (%s)", type(exc).__name__)
                    self.record(rows, "failed", "Stored financial filings could not be analyzed")
                    continue
                if generate_reports and not any(year.net_income is not None for year in stored):
                    try:
                        label = self.generate_report(table, columns, rows, ein)
                    except Exception as exc:
                        logger.warning("Bulk report generation failed (%s)", type(exc).__name__)
                        reason = str(exc) if isinstance(exc, SpreadsheetError) else "Financial report generation failed"
                        self.record(rows, "failed", reason)
                        continue
                if label is None:
                    reason = ("No usable financial figures in stored, worksheet, or public filings"
                              if generate_reports else "No stored filings with an identifiable fiscal year")
                    self.record(rows, "unavailable", reason)
                    continue
                pending.extend((row, ein, label) for row in rows)
                while len(pending) >= BATCH_SIZE:
                    self.write(table.sheet_id, pending[:BATCH_SIZE])
                    del pending[:BATCH_SIZE]
            if pending:
                self.write(table.sheet_id, pending)
            with self.lock:
                self.current["status"] = "completed"
        except Exception as exc:
            logger.warning("Bulk category run stopped (%s)", type(exc).__name__)
            with self.lock:
                self.current.update(status="failed", error=(
                    str(exc) if isinstance(exc, SpreadsheetError) else "The category run could not be completed."
                ))
