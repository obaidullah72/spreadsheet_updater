"""Check Google Sheets access and print worksheet headers from row 1."""

import argparse
import sys
from pathlib import Path

from pydantic import ValidationError

from app.core.config import Settings
from app.core.exceptions import SpreadsheetError
from app.integrations.google_sheets import build_client, execute, spreadsheet_id


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all", action="store_true", help="Check every grid worksheet")
    args = parser.parse_args()

    try:
        settings = Settings(_env_file=Path(__file__).with_name(".env"))
        if not settings.google_spreadsheet_id:
            raise SpreadsheetError("Set GOOGLE_SPREADSHEET_ID in .env")

        sheet_id = spreadsheet_id(settings.google_spreadsheet_id)
        api = build_client(
            settings.google_application_credentials, settings.google_auth_mode,
        ).spreadsheets()
        metadata = execute(lambda: api.get(
            spreadsheetId=sheet_id,
            fields="properties(title),sheets(properties(title,sheetType))",
        ))
        worksheets = [
            tab["properties"]["title"]
            for tab in metadata.get("sheets", [])
            if tab["properties"].get("sheetType", "GRID") == "GRID"
        ]
        print(f'Connected to Google Sheets: {metadata["properties"]["title"]}')

        worksheet = settings.google_worksheet_name
        if worksheet and not args.all:
            if worksheet not in worksheets:
                raise SpreadsheetError(
                    f"Configured worksheet is missing or is not a grid: {worksheet}. "
                    "Use --all to see available worksheets and their headers."
                )
            worksheets = [worksheet]
        if not worksheets:
            raise SpreadsheetError("The spreadsheet has no grid worksheets")

        for title in worksheets:
            quoted_title = title.replace("'", "''")
            result = execute(lambda: api.values().get(
                spreadsheetId=sheet_id, range=f"'{quoted_title}'!1:1",
            ))
            headers = next(iter(result.get("values", [])), [])
            print(f"\n{title} — column headers (row 1)")
            if not headers:
                print("  Row 1 is empty.")
            for column, header in enumerate(headers, start=1):
                print(f"  {column}. {header if header not in ('', None) else '(blank)'}")
    except (SpreadsheetError, ValidationError) as error:
        print(f"Spreadsheet check failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
