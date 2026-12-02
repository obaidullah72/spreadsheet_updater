"""Application liveness."""

from fastapi import APIRouter

router = APIRouter()


@router.get("/health")
def health() -> dict:
    return {"success": True, "message": "Application is healthy", "status": "ok"}
