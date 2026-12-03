"""Google Sheets API v4 authentication and sanitized error handling."""

import re
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import google.auth
from google.auth.transport.requests import Request
from google.auth.exceptions import GoogleAuthError
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from httplib2 import Http
from google_auth_httplib2 import AuthorizedHttp

from app.core.exceptions import SpreadsheetError

_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")


def spreadsheet_id(reference: str) -> str:
    if _ID.fullmatch(reference):
        return reference
    try:
        url = urlsplit(reference)
    except ValueError:
        raise SpreadsheetError("Invalid Google Sheets URL or spreadsheet ID") from None
    match = re.fullmatch(r"/spreadsheets/(?:u/[0-9]+/)?d/([A-Za-z0-9_-]{1,256})(?:/.*)?", url.path)
    if url.scheme == "https" and url.netloc == "docs.google.com" and match:
        return match[1]
    raise SpreadsheetError("Invalid Google Sheets URL or spreadsheet ID")


def google_credentials(credentials_path: Path | None, auth_mode: str):
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    try:
        if auth_mode == "adc":
            return google.auth.default(scopes=scopes)[0]
        if credentials_path is None:
            raise SpreadsheetError("Google service account is not configured", 503)
        return service_account.Credentials.from_service_account_file(str(credentials_path), scopes=scopes)
    except (OSError, ValueError, GoogleAuthError):
        raise SpreadsheetError("Google credentials could not be initialized", 503) from None


def refresh_credentials(credentials) -> None:
    try:
        transport = Request()
        credentials.refresh(lambda *args, **kwargs: transport(*args, **{**kwargs, "timeout": 10}))
    except (OSError, ValueError, GoogleAuthError):
        raise SpreadsheetError("Google authentication failed", 503) from None


def sheets_client(credentials, *, timeout=30):
    return build("sheets", "v4", http=AuthorizedHttp(credentials, http=Http(timeout=timeout)))


def build_client(credentials_path: Path | None, auth_mode: str = "service_account"):
    return sheets_client(google_credentials(credentials_path, auth_mode))


def execute(call: Callable, *, write: bool = False) -> dict:
    try:
        return call().execute()
    except HttpError as error:
        status = error.resp.status
        if status in (401, 403):
            raise SpreadsheetError("Google Sheets authorization was denied", 403) from None
        if status == 404:
            raise SpreadsheetError("Google spreadsheet or worksheet could not be found", 404) from None
        if status == 400:
            raise SpreadsheetError("Google Sheets rejected the worksheet or cell ranges") from None
        if status == 429:
            raise SpreadsheetError("Google Sheets quota exceeded", 503) from None
        raise SpreadsheetError("Google Sheets API request failed", 502, uncertain=write) from None
    except Exception:
        raise SpreadsheetError("Google Sheets request could not be completed", 502, uncertain=write) from None
