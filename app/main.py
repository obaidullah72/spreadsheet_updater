"""FastAPI application factory and safe error responses."""

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from app.api.v1.router import router
from app.core.config import Settings
from app.core.exceptions import SpreadsheetError
from app.core.logging import logger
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
    app = FastAPI(title=settings.app_name)
    app.state.settings = settings
    app.state.spreadsheets = SpreadsheetService(settings, SpreadsheetRepository())
    app.include_router(router, prefix=settings.api_v1_prefix)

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
        return failure(request, "Request validation failed. Check required fields, types, and row selectors.", 422)

    @app.middleware("http")
    async def handle_unexpected_error(request: Request, call_next):
        try:
            return await call_next(request)
        except Exception as exc:
            logger.error("Unexpected spreadsheet request error (%s)", type(exc).__name__)
            return failure(request, "An internal error occurred", 500, uncertain=request.method == "PATCH")

    return app


app = create_app()
