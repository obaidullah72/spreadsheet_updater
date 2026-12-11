"""Organization lifecycle and independent synchronization endpoints."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response

from app.core.security import require_api_key
from app.schemas.financial_analysis import FinancialAnalysisResponse, FinancialRequest
from app.schemas.organization import OrganizationCreate, OrganizationId, OrganizationResponse, SyncResult
from app.services.organization_service import OrganizationService

router = APIRouter(prefix="/organizations", tags=["organizations"], dependencies=[Depends(require_api_key)])


def service(request: Request) -> OrganizationService:
    return request.app.state.organizations


Service = Annotated[OrganizationService, Depends(service)]


@router.post("", status_code=201)
def create(payload: OrganizationCreate, organizations: Service) -> OrganizationResponse:
    return organizations.create(payload)


@router.post("/demo", status_code=201)
def demo(organizations: Service) -> OrganizationResponse:
    """Create or retrieve the single synthetic demo organization."""
    return organizations.create_demo()


@router.post("/financial-analysis", responses={404: {"description": "EIN not found in PostgreSQL"}})
def financial_analysis(payload: FinancialRequest, request: Request) -> FinancialAnalysisResponse:
    """Analyze the stored fiscal-year filings for an EIN and optionally generate Gemini insights."""
    return request.app.state.financial_analysis.analyze(payload.ein)


@router.post("/bulk-categories", status_code=202)
def start_bulk_categories(
    request: Request, generate_reports: bool = False, match_by_company: bool = False,
) -> dict:
    """Start a category run or return the run already in progress."""
    return request.app.state.bulk_categories.start(generate_reports, match_by_company)


@router.post("/bulk-categories/company", status_code=202)
def start_company_categories(request: Request) -> dict:
    """Start a category run using company names and locations."""
    return request.app.state.bulk_categories.start(match_by_company=True)


@router.get("/bulk-categories/{run_id}")
def bulk_category_progress(run_id: str, request: Request, response: Response) -> dict:
    """Return progress and worksheet row outcomes for a category run."""
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.bulk_categories.get(run_id)


@router.get("/{organization_id}")
def get(organization_id: OrganizationId, organizations: Service) -> OrganizationResponse:
    return organizations.get(organization_id)


@router.delete("/{organization_id}/demo", status_code=204)
def delete_demo(organization_id: OrganizationId, organizations: Service) -> Response:
    """Remove the reserved demo organization and clear its verified worksheet cells."""
    organizations.delete_demo(organization_id)
    return Response(status_code=204)


@router.post("/{organization_id}/sync/db", response_model_exclude_none=True)
def sync_db(organization_id: OrganizationId, organizations: Service) -> SyncResult:
    """Import the specified worksheet organization into PostgreSQL."""
    return organizations.sync_db(organization_id)


@router.post("/{organization_id}/sync/sheet", response_model_exclude_none=True)
def sync_sheet(organization_id: OrganizationId, organizations: Service) -> SyncResult:
    """Write the PostgreSQL organization to the configured worksheet."""
    return organizations.sync_sheet(organization_id)
