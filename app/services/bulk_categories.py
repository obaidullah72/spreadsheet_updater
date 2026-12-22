"""Background category runs for the configured organization worksheet."""

from collections import defaultdict
from datetime import datetime, timezone
from threading import Lock, Thread
from time import sleep
from uuid import uuid4

from app.core.exceptions import SpreadsheetError
from app.core.logging import logger
from app.db.models import Organization
from app.integrations.propublica import fetch_filings, find_eins
from app.repositories.organization_repository import OrganizationRepository
from app.schemas.organization import normalize_ein
from app.schemas.spreadsheet import CellChange, Source, same_value
from app.services.organization_sheet import CATEGORY_LABELS, classify, history
from app.services.organization_mapping import from_row, merge_records
from app.services.organization_sheet import CATEGORY_COLUMN

BATCH_SIZE = 100
COMPANY_BATCH_SIZE = 10
ALL_COMPANY_COLUMNS = (
    "Company", "Company Name for Emails", "Email",
    "City", "Company City", "State", "Company State",
    "Company Address", "Country", "Website", "Annual Revenue",
)
EIN_COLUMN = "EIN"
NOT_AVAILABLE = "Not Available"


def format_ein(ein: str) -> str:
    digits = "".join(ch for ch in str(ein) if ch.isdigit()).zfill(9)
    return f"{digits[:2]}-{digits[2:]}"


def _cell(table, row, columns, name) -> str:
    idx = columns.get(name)
    if idx is None:
        return ""
    return str(table.value(row, idx) or "").strip()


def company_identity(table, row, columns):
    return tuple(_cell(table, row, columns, name) for name in ALL_COMPANY_COLUMNS)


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

    def start(self, generate_reports=False, match_by_company=False):
        if generate_reports and match_by_company:
            raise SpreadsheetError("Choose one category run mode")
        with self.lock:
            if self.current is not None and self.current["status"] == "running":
                if (self.current["generate_reports"], self.current["match_by_company"]) != (
                    generate_reports, match_by_company,
                ):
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
                match_by_company=match_by_company,
            )
            try:
                Thread(target=self.run, args=(generate_reports, match_by_company),
                       name="bulk-categories", daemon=True).start()
            except RuntimeError:
                self.current.update(status="failed", error="The category worker could not start.")
            return self.snapshot(self.current)

    @staticmethod
    def snapshot(run):
        show_issues = run["match_by_company"] or run["status"] != "running"
        return {**run, "issues": list(run["issues"]) if show_issues else [],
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

    def get_or_fetch_history(self, ein: str, identity: tuple):
        try:
            stored = retry(lambda: self.stored_history(ein))
            if any(year.net_income is not None for year in stored):
                return stored
        except Exception:
            pass
        fetched = retry(lambda: fetch_filings(ein))
        years = history(fetched)
        if fetched:
            name = identity[0] or identity[1] or f"EIN {ein}"
            payload = {
                "filing": {
                    "filer_business_name": name,
                    "filer_ein": ein,
                    "filer_city": identity[4] or identity[3] or None,
                    "filer_state": identity[6] or identity[5] or None,
                    "filer_address_line1": identity[7] or None,
                    "filer_email": identity[2] or None,
                },
                **fetched,
            }
            try:
                with self.database.transaction() as session:
                    existing = self.repository.by_ein(session, ein)
                    now = datetime.now(timezone.utc)
                    if existing:
                        existing.data = merge_records(existing.data, payload)
                        existing.db_status = "synced"
                        existing.db_synced_at = now
                        existing.db_error = None
                    else:
                        session.add(Organization(
                            organization_id=f"ein:{ein}",
                            ein=ein,
                            name=name,
                            data=payload,
                            db_status="synced",
                            db_synced_at=now,
                        ))
            except Exception as exc:
                logger.warning("Failed caching organization %s (%s)", ein, type(exc).__name__)
        return years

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

    def write(self, sheet_id, pending, source=None):
        try:
            if source:
                unchanged, updated = self.write_current(sheet_id, pending, source)
            else:
                with self.database.transaction() as session:
                    self.repository.lock_sheet(session)
                    unchanged, updated = self.write_current(sheet_id, pending, source)
        except SpreadsheetError as exc:
            if not exc.uncertain and exc.status_code in {409, 422} and len(pending) > 1:
                middle = len(pending) // 2
                self.write(sheet_id, pending[:middle], source)
                self.write(sheet_id, pending[middle:], source)
                return
            self.record([item[0] for item in pending], "failed", str(exc))
        else:
            available_unchanged = [item[0] for item in pending if item[0] in unchanged and item[2] != NOT_AVAILABLE]
            available_updated = [item[0] for item in pending if item[0] in updated and item[2] != NOT_AVAILABLE]
            self.record(available_unchanged, "successful")
            self.record(available_updated, "updated")

    def write_current(self, sheet_id, pending, company_source=None):
        source = company_source or self.sheet.source
        table = retry(lambda: self.sheet.google.read(source)) if company_source else retry(self.sheet.read)
        if table.sheet_id != sheet_id:
            raise SpreadsheetError("The configured worksheet changed during the run", 404)
        columns = table.columns()
        next_column = max(len(table.header), max(map(len, table.rows), default=0))
        headers = {}
        if "Category" in columns:
            category = columns["Category"]
        elif CATEGORY_COLUMN in columns:
            category = columns[CATEGORY_COLUMN]
        else:
            category = next_column
            headers[category] = "Category"
            next_column += 1
        ein_column = None
        if company_source:
            if EIN_COLUMN in columns:
                ein_column = columns[EIN_COLUMN]
            else:
                ein_column = next_column
                headers[ein_column] = EIN_COLUMN
                next_column += 1
        changes, unchanged = [], []
        for item in pending:
            row, identity, label = item[:3]
            ein_value = item[3] if company_source and len(item) > 3 else None
            try:
                current = (company_identity(table, row, columns) if company_source
                           else normalize_ein(table.value(row, columns["ein"]), from_sheet=True))
            except (IndexError, KeyError, SpreadsheetError):
                current = None
            if current != identity:
                field = "company details" if company_source else "EIN"
                raise SpreadsheetError(f"Worksheet row no longer matches its original {field}", 409)
            if table.protected(row + 1, category):
                raise SpreadsheetError("Worksheet Category cell is controlled by a formula", 409)
            row_changed = False
            if not same_value(table.value(row, category), label):
                changes.append(CellChange(row, category, label))
                row_changed = True
            if ein_column is not None:
                if table.protected(row + 1, ein_column):
                    raise SpreadsheetError("Worksheet EIN cell is controlled by a formula", 409)
                if not same_value(table.value(row, ein_column), ein_value):
                    changes.append(CellChange(row, ein_column, ein_value))
                    row_changed = True
            if not row_changed:
                unchanged.append(row)
        if changes:
            retry(lambda: self.sheet.google.write(source, table, changes, preserve_formulas=True, headers=headers))
        return unchanged, list(dict.fromkeys(change.row for change in changes))

    def categorize_companies(self):
        source = self.sheet.source
        if source is None:
            raise SpreadsheetError("Google organization worksheet is not configured", 503)
        titles = retry(lambda: self.sheet.google.grid_titles(str(source.reference)))
        if source.sheet_name not in titles:
            if len(titles) != 1:
                raise SpreadsheetError("Set GOOGLE_WORKSHEET_NAME to the company worksheet title")
            source = Source(source.source_type, source.reference, titles[0])
        table = retry(lambda: self.sheet.google.read(source))
        columns = table.columns()
        if not ({"Company", "Company Name for Emails", "Email"} & columns.keys()):
            raise SpreadsheetError("The company worksheet requires Company, Company Name for Emails, or Email columns")
        listed = [row for row, values in enumerate(table.rows)
                  if any(value not in (None, "") for value in values)]
        with self.lock:
            self.current["total"] = len(listed)
        groups = defaultdict(list)
        has_extra_cols = bool({"Company Name for Emails", "Email", "City", "State", "Company Address", "Website"} & columns.keys())
        for row in listed:
            identity = company_identity(table, row, columns)
            has_org_hint = any(identity[:3])
            has_city = bool(identity[3] or identity[4])
            has_state = bool(identity[5] or identity[6])
            valid_row = has_org_hint if has_extra_cols else (bool(identity[0]) and has_city and has_state)
            if valid_row:
                groups[identity].append(row)
            else:
                missing = [
                    name for name, val in zip(
                        ("Company", "Company City", "Company State"),
                        (identity[0] or identity[1] or identity[2], identity[4] or identity[3], identity[6] or identity[5]),
                    )
                    if not val
                ]
                self.record([row], "skipped", f"Missing worksheet fields: {', '.join(missing)}")

        histories = {}
        pending = []
        for index, (identity, rows) in enumerate(groups.items()):
            if index % COMPANY_BATCH_SIZE == 0 and pending:
                self.write(table.sheet_id, pending, source)
                pending.clear()
            (company, email_company, email, city, comp_city,
             state, comp_state, address, country, website, annual_revenue) = identity
            try:
                if any((email_company, email, city, state, address, country, website, annual_revenue)):
                    matches = retry(lambda: find_eins(
                        company, comp_city, comp_state,
                        email_company=email_company,
                        email=email,
                        alt_city=city,
                        alt_state=state,
                        address=address,
                        country=country,
                        website=website,
                        annual_revenue=annual_revenue,
                    ))
                else:
                    matches = retry(lambda: find_eins(company, comp_city, comp_state))
                if len(matches) != 1:
                    reason = "Multiple public organizations match" if matches else "No matching public organization"
                    self.record(rows, "unavailable", reason)
                    pending.extend((row, identity, NOT_AVAILABLE, NOT_AVAILABLE) for row in rows)
                    while len(pending) >= COMPANY_BATCH_SIZE:
                        self.write(table.sheet_id, pending[:COMPANY_BATCH_SIZE], source)
                        del pending[:COMPANY_BATCH_SIZE]
                    continue
                ein = next(iter(matches))
                formatted_ein = format_ein(ein)
                if ein not in histories:
                    histories[ein] = self.get_or_fetch_history(ein, identity)
                years = histories[ein]
                classification = classify(years, self.sheet.growth_min, self.sheet.deficit_years)
                if classification.classification not in {"growth", "low", "deficit"}:
                    reason = (classification.summary if any(year.net_income is not None for year in years)
                              else "Matched organization has no usable public financial figures")
                    self.record(rows, "unavailable", reason)
                    pending.extend((row, identity, NOT_AVAILABLE, formatted_ein) for row in rows)
                    while len(pending) >= COMPANY_BATCH_SIZE:
                        self.write(table.sheet_id, pending[:COMPANY_BATCH_SIZE], source)
                        del pending[:COMPANY_BATCH_SIZE]
                    continue
                label = CATEGORY_LABELS[classification.classification]
            except SpreadsheetError as exc:
                self.record(rows, "failed", str(exc))
                continue
            pending.extend((row, identity, label, formatted_ein) for row in rows)
            while len(pending) >= COMPANY_BATCH_SIZE:
                self.write(table.sheet_id, pending[:COMPANY_BATCH_SIZE], source)
                del pending[:COMPANY_BATCH_SIZE]
        if pending:
            self.write(table.sheet_id, pending, source)

    def run(self, generate_reports, match_by_company=False):
        try:
            if match_by_company:
                self.categorize_companies()
                with self.lock:
                    self.current["status"] = "completed"
                return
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
                    pending.extend((row, ein, NOT_AVAILABLE) for row in rows)
                    while len(pending) >= BATCH_SIZE:
                        self.write(table.sheet_id, pending[:BATCH_SIZE])
                        del pending[:BATCH_SIZE]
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