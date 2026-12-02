"""HTTP entry points for spreadsheet operations."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request

from app.core.security import require_api_key
from app.schemas.spreadsheet import PreviewQuery, RegisterRequest, UpdateRequest
from app.services.spreadsheet_service import SpreadsheetService

router = APIRouter(prefix="/spreadsheet", tags=["spreadsheet"], dependencies=[Depends(require_api_key)])


def get_service(request: Request) -> SpreadsheetService:
    return request.app.state.spreadsheets


Service = Annotated[SpreadsheetService, Depends(get_service)]
Selection = Annotated[PreviewQuery, Query()]


@router.post("/register")
def register(payload: RegisterRequest, service: Service) -> dict:
    return service.register(payload)


@router.get("/preview")
def preview(selection: Selection, service: Service) -> dict:
    return service.preview(selection, selection.limit, selection.offset)


@router.patch("/update")
def update(payload: UpdateRequest, service: Service) -> dict:
    return service.update(payload)


@router.get("/status")
def status(service: Service) -> dict:
    return service.status()
