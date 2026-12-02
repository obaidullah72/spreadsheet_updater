"""Optional API key authorization for spreadsheet endpoints."""

from secrets import compare_digest

from fastapi import Request
from fastapi.security import APIKeyHeader

from app.core.exceptions import SpreadsheetError


class SpreadsheetAPIKey(APIKeyHeader):
    async def __call__(self, request: Request) -> str | None:
        supplied = await super().__call__(request)
        configured = request.app.state.settings.api_key
        if configured and not compare_digest(
            (supplied or "").encode(), configured.get_secret_value().encode()
        ):
            raise SpreadsheetError("Valid API key required", 401)
        return supplied


require_api_key = SpreadsheetAPIKey(name="X-API-Key", auto_error=False)
