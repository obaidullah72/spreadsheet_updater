"""Versioned API routes."""

from fastapi import APIRouter

from app.api.v1.endpoints import health, organizations, spreadsheet

router = APIRouter()
router.include_router(health.router)
router.include_router(spreadsheet.router)
router.include_router(organizations.router)
