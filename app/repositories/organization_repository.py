"""Transactional lookups and PostgreSQL locks for organization writes."""

from sqlalchemy import select, text

from app.core.exceptions import SpreadsheetError
from app.db.models import Organization


class OrganizationRepository:
    def lock_sheet(self, session) -> None:
        session.execute(text("SELECT pg_advisory_xact_lock(749205146731)"))

    def get(self, session, organization_id: str) -> Organization | None:
        return session.get(Organization, organization_id)

    def require(self, session, organization_id: str) -> Organization:
        organization = self.get(session, organization_id)
        if organization is None:
            raise SpreadsheetError("Organization was not found in PostgreSQL", 404)
        return organization

    def by_ein(self, session, ein: str) -> Organization | None:
        return session.scalar(select(Organization).where(Organization.ein == ein))
