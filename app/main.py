"""FastAPI application factory and safe error responses."""

from hashlib import sha256
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException

from app.api.v1.router import router
from app.core.config import Settings
from app.core.exceptions import SpreadsheetError
from app.core.logging import logger
from app.db.connection import Database
from app.integrations.google_sheets import spreadsheet_id
from app.schemas.spreadsheet import Source, SourceType
from app.services.bulk_categories import BulkCategories
from app.services.financial_analysis import FinancialAnalysis
from app.services.organization_service import OrganizationService
from app.services.organization_sheet import OrganizationSheet
from app.repositories.spreadsheet_repository import SpreadsheetRepository
from app.services.spreadsheet_service import SpreadsheetService


def failure(request: Request, error: str, status_code: int, *, uncertain: bool = False) -> JSONResponse:
    updating = request.method == "PATCH"
    payload = {
        "success": False,
        "message": "Spreadsheet update failed" if updating else "Request failed",
        "error": error,
    }
    if updating:
        payload["updated_records"] = None if uncertain else 0
        if uncertain:
            payload["update_status"] = "unverified"
    return JSONResponse(payload, status_code=status_code)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings if settings is not None else Settings()
    app = FastAPI(title=settings.app_name, version="1.0.0")
    app.state.settings = settings
    app.state.spreadsheets = SpreadsheetService(settings, SpreadsheetRepository())
    database = Database(settings.database_url.get_secret_value() if settings.database_url else None)
    source = None
    if settings.google_spreadsheet_id and settings.google_worksheet_name:
        try:
            source = Source(
                SourceType.GOOGLE_SHEETS, spreadsheet_id(settings.google_spreadsheet_id),
                settings.google_worksheet_name,
            )
        except SpreadsheetError:
            pass
    organization_sheet = OrganizationSheet(
        app.state.spreadsheets.google, source,
        growth_min=settings.financial_growth_min_pct, deficit_years=settings.financial_deficit_years,
    )
    app.state.organizations = OrganizationService(database, organization_sheet)
    app.state.bulk_categories = BulkCategories(database, organization_sheet)
    app.state.financial_analysis = FinancialAnalysis(database, settings)
    app.include_router(router, prefix=settings.api_v1_prefix)
    dashboard = Path(__file__).with_name("dashboard")
    app.mount("/dashboard-assets", StaticFiles(directory=dashboard), name="dashboard-assets")

    @app.get("/", include_in_schema=False)
    def financial_dashboard():
        page = (dashboard / "index.html").read_text(encoding="utf-8")
        for asset in ("dashboard.css", "dashboard.js"):
            version = sha256((dashboard / asset).read_bytes()).hexdigest()[:16]
            url = f"/dashboard-assets/{asset}"
            page = page.replace(f'"{url}"', f'"{url}?v={version}"')
        return HTMLResponse(page, headers={
            "Cache-Control": "no-cache",
            "Content-Security-Policy": "default-src 'self'; object-src 'none'; frame-ancestors 'none'",
        })

    @app.get("/dashboard-config", include_in_schema=False)
    def dashboard_config():
        return {"analysis_url": f"{settings.api_v1_prefix}/organizations/financial-analysis",
                "organization_url": f"{settings.api_v1_prefix}/organizations",
                "api_key_required": bool(settings.api_key)}

    @app.exception_handler(SpreadsheetError)
    async def spreadsheet_error(request: Request, exc: SpreadsheetError) -> JSONResponse:
        if exc.status_code >= 500:
            logger.warning("Spreadsheet request returned %d", exc.status_code)
        elif settings.debug:
            logger.info("Spreadsheet request returned %d", exc.status_code)
        return failure(request, str(exc), exc.status_code, uncertain=exc.uncertain)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        response = failure(request, str(exc.detail), exc.status_code)
        if exc.headers:
            response.headers.update(exc.headers)
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        response = failure(request, "Request validation failed. Check required fields and field formats.", 422)
        if "/organizations" in request.url.path:
            return JSONResponse({
                "success": False, "message": "Request validation failed",
                "error": "Check required fields and field formats.",
                "details": [
                    {"location": error["loc"], "message": error["msg"], "type": error["type"]}
                    for error in exc.errors()
                ],
            }, status_code=422)
        return response

    @app.middleware("http")
    async def handle_unexpected_error(request: Request, call_next):
        try:
            return await call_next(request)
        except Exception as exc:
            logger.error("Unexpected spreadsheet request error (%s)", type(exc).__name__)
            return failure(request, "An internal error occurred", 500, uncertain=request.method == "PATCH")

    return app


app = create_app()
