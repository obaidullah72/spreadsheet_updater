"""Application liveness and integration status."""

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from app.core.security import require_api_key

router = APIRouter(tags=["health"])


class Health(BaseModel):
    status: str = "healthy"
    application: str = "spreadsheet-updater"
    version: str = "1.0.0"


class DatabaseStatus(BaseModel):
    status: str
    type: str
    error: str | None = None


class SheetsStatus(BaseModel):
    status: str
    authentication: str
    api_accessibility: str
    spreadsheet_accessible: bool
    worksheet_available: bool
    error: str | None = None


class IntegrationStatus(BaseModel):
    status: str
    application: str
    database: DatabaseStatus
    google_sheets: SheetsStatus


@router.get("/health")
def health() -> Health:
    return Health()


@router.get("/status", dependencies=[Depends(require_api_key)], response_model_exclude_none=True)
def status(request: Request) -> IntegrationStatus:
    services = request.app.state.organizations
    database = services.database.status()
    sheets = services.sheet.google.status(services.sheet.source)
    connected = database["status"] == sheets["status"] == "connected"
    return IntegrationStatus(
        status="healthy" if connected else "degraded", application="healthy",
        database=DatabaseStatus(**database), google_sheets=SheetsStatus(**sheets),
    )
