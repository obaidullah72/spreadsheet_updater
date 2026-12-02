"""Resolve existing spreadsheet files under explicitly allowed directories."""

import stat
from pathlib import Path

from app.core.exceptions import SpreadsheetError


def validate_path(reference: str, suffix: str, allowed_directories: list[Path]) -> Path:
    try:
        supplied = Path(reference)
        path = supplied.resolve()
        allowed = [directory.resolve() for directory in allowed_directories]
        if ".." in supplied.parts or not any(path.is_relative_to(root) for root in allowed):
            raise SpreadsheetError("Spreadsheet path is outside the allowed directories", 403)
        if supplied.suffix.lower() != suffix or path.suffix.lower() != suffix:
            raise SpreadsheetError("Spreadsheet extension does not match source type")
        if not stat.S_ISREG(path.stat().st_mode):
            raise SpreadsheetError("Spreadsheet path must resolve to a regular file", 403)
    except FileNotFoundError:
        raise SpreadsheetError("Spreadsheet file does not exist", 404) from None
    except (OSError, RuntimeError, ValueError):
        raise SpreadsheetError("Spreadsheet path is invalid or inaccessible", 403) from None
    return path
