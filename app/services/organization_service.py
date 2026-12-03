"""PostgreSQL-backed organization lifecycle and independent sync operations."""

from datetime import datetime, timezone

from app.core.exceptions import SpreadsheetError
from app.core.logging import logger
from app.db.connection import Database
from app.db.models import Organization
from app.repositories.organization_repository import OrganizationRepository
from app.schemas.organization import OrganizationCreate, OrganizationResponse, SyncResult, SyncState
from app.services.organization_mapping import OrganizationRecord, from_request, merge_records
from app.services.organization_sheet import OrganizationSheet

DEMO_EIN = "000000001"
DEMO_ID = f"demo:{DEMO_EIN}"


def demo_record() -> OrganizationRecord:
    name = "DEMO Example Learning Foundation"
    return OrganizationRecord(DEMO_ID, DEMO_EIN, name, {
        "filing": {
            "filer_ein": DEMO_EIN, "filer_business_name": name, "form_type": "990", "tax_year": 2025,
            "filer_address_line1": "100 Example Avenue", "filer_city": "Example City", "filer_state": "NY",
            "filer_zip": "10001", "filer_email": "demo@example.org", "filer_phone_number": "+1-212-555-0100",
            "website_address": "https://example.org", "cn_category": "Education",
            "mission_description": "Fictional example of a community literacy program.",
            "total_revenue": 10000, "total_expenses": 8500, "data_source": "DEMO synthetic fixture",
        },
        "historical_filings": [{"form_type": "990", "tax_year": 2024, "total_revenue": 9000}],
        "source_records": {"irs_data_990": [{"label": "DEMO synthetic fixture", "tax_year": 2025}]},
    })


class OrganizationService:
    def __init__(self, database: Database, sheet: OrganizationSheet):
        self.database = database
        self.sheet = sheet
        self.repository = OrganizationRepository()

    def get(self, organization_id: str) -> OrganizationResponse:
        with self.database.transaction() as session:
            return self.response(self.repository.require(session, organization_id))

    def create(self, payload: OrganizationCreate) -> OrganizationResponse:
        record = from_request(payload)
        with self.database.transaction() as session:
            self.repository.lock_sheet(session)
            if self.repository.by_ein(session, record.ein):
                raise SpreadsheetError("Organization EIN already exists in PostgreSQL", 409)
            sheet_error = None
            if self.sheet.source is not None:
                try:
                    _, _, _, found = self.sheet.lookup(record.organization_id, record.ein)
                except SpreadsheetError as exc:
                    if exc.status_code in (409, 422):
                        raise
                    sheet_error = exc
                else:
                    if found is not None:
                        raise SpreadsheetError("Organization EIN or ID already exists in the worksheet", 409)
            organization = self.insert(session, record)
            if sheet_error:
                self.mark_failure(organization, "sheet", sheet_error)
        if self.sheet.source is not None and not sheet_error:
            try:
                self.sync_sheet(record.organization_id)
            except SpreadsheetError as exc:
                if exc.status_code != 503 or str(exc) != "PostgreSQL operation failed":
                    return self.get(record.organization_id)
                raise
        return self.get(record.organization_id)

    def create_demo(self) -> OrganizationResponse:
        with self.database.transaction() as session:
            self.repository.lock_sheet(session)
            existing = self.repository.get(session, DEMO_ID)
            if existing:
                if not existing.is_demo:
                    raise SpreadsheetError("Reserved demo ID conflicts with an existing organization", 409)
                return self.response(existing)
            return self.response(self.insert(session, demo_record(), is_demo=True))

    def delete_demo(self, organization_id: str) -> None:
        with self.database.transaction() as session:
            self.repository.lock_sheet(session)
            organization = self.repository.require(session, organization_id)
            if organization.organization_id != DEMO_ID or not organization.is_demo:
                raise SpreadsheetError("Only the reserved demo organization can be deleted", 409)
            if organization.sheet_status != "pending":
                self.sheet.clean_demo(demo_record())
            session.delete(organization)

    def sync_db(self, organization_id: str) -> SyncResult:
        error = None
        try:
            with self.database.transaction() as session:
                self.repository.lock_sheet(session)
                existing = self.repository.get(session, organization_id)
                try:
                    record = self.sheet.get(organization_id)
                    if (record.organization_id == DEMO_ID) != (record.ein == DEMO_EIN):
                        raise SpreadsheetError("Worksheet reserved demo identifiers do not match", 409)
                    if record.ein.startswith("00") and record.organization_id != DEMO_ID:
                        raise SpreadsheetError("Worksheet EIN uses a reserved synthetic prefix", 409)
                    other = self.repository.by_ein(session, record.ein)
                    if other is not None and other.organization_id != organization_id:
                        raise SpreadsheetError("Organization EIN belongs to a different database ID", 409)
                    if existing is not None and existing.ein != record.ein:
                        raise SpreadsheetError("Worksheet EIN conflicts with the stored organization", 409)
                except SpreadsheetError as exc:
                    error = exc
                    self.mark_failure(existing, "db", exc)
                else:
                    if existing is None:
                        self.insert(session, record, is_demo=organization_id == DEMO_ID)
                    else:
                        existing.name = record.name
                        existing.data = merge_records(existing.data, record.data)
                        existing.db_status = "synced"
                        existing.db_error = None
                        existing.db_synced_at = datetime.now(timezone.utc)
        except SpreadsheetError as exc:
            # A failed transaction cannot record its own status.
            self.record_db_failure(organization_id, exc)
            raise
        if error:
            raise error
        return SyncResult(
            message="Organization synchronized to PostgreSQL successfully", organization_id=organization_id,
            ein=record.ein, database_status="synced",
        )

    def record_db_failure(self, organization_id: str, error: SpreadsheetError) -> None:
        try:
            with self.database.transaction() as session:
                self.repository.lock_sheet(session)
                self.mark_failure(self.repository.get(session, organization_id), "db", error)
        except SpreadsheetError:
            logger.warning("organization_sync_status_unavailable target=db")

    def sync_sheet(self, organization_id: str) -> SyncResult:
        error = None
        with self.database.transaction() as session:
            self.repository.lock_sheet(session)
            organization = self.repository.require(session, organization_id)
            record = OrganizationRecord(organization_id, organization.ein, organization.name, organization.data)
            try:
                stamp = self.sheet.sync(record)
            except SpreadsheetError as exc:
                self.mark_failure(organization, "sheet", exc)
                error = exc
            else:
                organization.sheet_status = "synced"
                organization.sheet_error = None
                organization.sheet_synced_at = datetime.now(timezone.utc)
                if stamp is not None:
                    organization.data = {**organization.data, "updated_at": stamp.isoformat().replace("+00:00", "Z")}
        if error:
            raise error
        worksheet_updated_at = organization.data.get("updated_at")
        return SyncResult(
            message="Organization synchronized to Google Sheets successfully", organization_id=organization_id,
            ein=record.ein, sheet_status="synced",
            spreadsheet_id=str(self.sheet.source.reference), worksheet=self.sheet.source.sheet_name,
            worksheet_updated_at=worksheet_updated_at if isinstance(worksheet_updated_at, str) else None,
        )

    @staticmethod
    def insert(session, record: OrganizationRecord, *, is_demo: bool = False) -> Organization:
        organization = Organization(
            organization_id=record.organization_id, ein=record.ein, name=record.name, data=record.data,
            is_demo=is_demo, db_status="synced", db_synced_at=datetime.now(timezone.utc),
        )
        session.add(organization)
        session.flush()
        return organization

    @staticmethod
    def mark_failure(organization: Organization | None, target: str, error: SpreadsheetError) -> None:
        logger.warning("organization_sync_failed target=%s status_code=%d uncertain=%s",
                       target, error.status_code, error.uncertain)
        if organization is not None:
            setattr(organization, f"{target}_status", "unverified" if error.uncertain else "failed")
            setattr(organization, f"{target}_error", str(error))

    @staticmethod
    def response(organization: Organization) -> OrganizationResponse:
        return OrganizationResponse(
            organization_id=organization.organization_id, ein=organization.ein, name=organization.name,
            is_demo=organization.is_demo, created_at=organization.created_at, data=organization.data,
            database=SyncState(
                status=organization.db_status, synced_at=organization.db_synced_at, error=organization.db_error,
            ),
            google_sheets=SyncState(
                status=organization.sheet_status, synced_at=organization.sheet_synced_at, error=organization.sheet_error,
            ),
        )
