# Spreadsheet Updater

A FastAPI service that previews and updates existing XLSX files, CSV files, and Google Sheets. Local updates are committed at the original path. Google Sheets updates use the existing spreadsheet ID. Registration stores a reference in memory. Each successful update reports zero created files.

## Installation and startup

Use Python 3.11 or newer on macOS or Linux. Run these commands from the project root.

```sh
python3 -m venv venv
venv/bin/python -m pip install -r requirements.txt
cp -n .env.example .env
venv/bin/python run.py
```

The server listens on `http://127.0.0.1:8000`. Open `/docs` for the interactive API or check liveness with:

```sh
curl -fsS http://127.0.0.1:8000/api/v1/health
```

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `APP_NAME` | `Spreadsheet Updater` | OpenAPI application title |
| `APP_ENV` | `development` | Set to `production` to require an API key |
| `DEBUG` | `True` | Application debug setting. Error responses are sanitized in all environments. |
| `API_V1_PREFIX` | `/api/v1` | Route prefix |
| `SPREADSHEET_TYPE` | Empty | Default source type: `xlsx`, `csv`, or `google_sheets` |
| `SPREADSHEET_PATH` | Empty | Existing XLSX or CSV path for the configured local source |
| `SPREADSHEET_NAME` | Empty | Worksheet title for the configured XLSX source |
| `GOOGLE_SPREADSHEET_ID` | Empty | Existing spreadsheet ID or Google Sheets URL |
| `GOOGLE_WORKSHEET_NAME` | Empty | Google worksheet title when the request omits it |
| `GOOGLE_APPLICATION_CREDENTIALS` | Empty | Local path to the service account JSON file |
| `DEFAULT_SHEET_NAME` | `Sheet1` | Default worksheet for XLSX and Google Sheets |
| `ALLOWED_DIRECTORIES` | `["storage"]` | JSON array of allowed local directories |
| `API_KEY` | Empty | Key supplied as `X-API-Key` on spreadsheet requests |

Relative paths are resolved from the project root when you launch from there. Put your existing XLSX or CSV in an allowed directory or configure the directory that already contains it. The service account running FastAPI needs read access to the file and read and write access to its directory for atomic replacement. Keep allowed directories under trusted OS ownership. Local workbook paths passed to callers are canonical absolute paths. Run behind a TLS reverse proxy for remote access and add `-H "X-API-Key: $API_KEY"` to the example spreadsheet requests when a key is configured.

### Select an existing source in .env

For Excel, use the existing file path and worksheet title.

```dotenv
SPREADSHEET_TYPE=xlsx
SPREADSHEET_PATH=storage/existing_data.xlsx
SPREADSHEET_NAME=Sheet1
```

For CSV, set the existing file path.

```dotenv
SPREADSHEET_TYPE=csv
SPREADSHEET_PATH=storage/existing_data.csv
```

For Google Sheets, set the existing spreadsheet ID or URL, worksheet title, and key path.

```dotenv
SPREADSHEET_TYPE=google_sheets
GOOGLE_SPREADSHEET_ID=https://docs.google.com/spreadsheets/d/YOUR_EXISTING_ID/edit
GOOGLE_WORKSHEET_NAME=Sheet1
GOOGLE_APPLICATION_CREDENTIALS=credentials/service-account.json
```

Restart after editing `.env`. Preview, update, and status use the configured source immediately. A successful API registration overrides it until restart. An explicit source in a preview or update applies only to that request. If `SPREADSHEET_TYPE` is empty, register a source or pass one in the request. The service checks file access and worksheet existence when a request uses the source. Worksheet titles default to `DEFAULT_SHEET_NAME`.

### Google Sheets setup

1. Enable Google Sheets API in your Google Cloud project.
2. Create a service account and provide its JSON credentials file to the server through `GOOGLE_APPLICATION_CREDENTIALS`. Keep the key outside the allowed spreadsheet directories and out of version control.
3. Share the existing spreadsheet with the service account email. Viewer access allows registration and preview. Editor access and any applicable protected-range permissions are required for updates.
4. Configure the source in `.env` or register the spreadsheet URL or ID. Select the worksheet by title. An optional `gid` in the URL has no effect on worksheet selection.

The service uses Google Sheets API v4 and its spreadsheets OAuth scope. It submits one batch of `UpdateCells` operations and reads back the cells before reporting success. [Google Sheets batchUpdate reference](https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets/batchUpdate)

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/v1/health` | Check whether the application is running |
| POST | `/api/v1/spreadsheet/register` | Check read access and select the active source |
| GET | `/api/v1/spreadsheet/preview` | Return headers, physical row addresses, and a limited preview |
| PATCH | `/api/v1/spreadsheet/update` | Validate and apply a batch to existing cells |
| GET | `/api/v1/spreadsheet/status` | Check the registered or configured source's accessibility and latest update outcome |

### Register and preview

Skip the registration command if you want to use the source selected in `.env`.

```sh
curl -fsS -X POST http://127.0.0.1:8000/api/v1/spreadsheet/register \
  -H 'Content-Type: application/json' \
  -d '{"source_type":"xlsx","source":"storage/data.xlsx","sheet_name":"Sheet1"}'

curl -fsS 'http://127.0.0.1:8000/api/v1/spreadsheet/preview?limit=5'
```

Omit `source_type` to infer `xlsx`, `csv`, or `google_sheets` from the reference. For CSV, omit `sheet_name`. For Google Sheets, a valid registration body is `{"source":"https://docs.google.com/spreadsheets/d/YOUR_EXISTING_ID/edit","sheet_name":"Records"}`. Preview and update can also take an explicit `source` with optional `source_type` and `sheet_name` without changing the active registration.

Preview defaults to 20 rows and accepts a `limit` from 0 through 1,000. Use a zero-based `offset` to page through the data, for example `?offset=1000&limit=100`. Each page includes the total row count and physical row IDs. Row 1 supplies the headers. The first data row has `row_id: 2`. CSV row numbers count logical records, including quoted multiline fields. XLSX and Google Sheets previews count through the last nonempty row, including internal blanks. CSV counts each record following the header. Blank rows cannot be selected for updates.

### Update existing records

This request assumes the existing sheet has `id`, `name`, and `status` columns and that ID 7 and row 5 identify different records.

```sh
curl -fsS -X PATCH http://127.0.0.1:8000/api/v1/spreadsheet/update \
  -H 'Content-Type: application/json' \
  -d '{
    "updates": [
      {"id_column":"id","record_id":7,"values":{"name":"Updated Name"}},
      {"row_id":5,"values":{"status":"Completed"}}
    ]
  }'
```

```json
{
  "success": true,
  "message": "Existing spreadsheet updated successfully",
  "source_type": "xlsx",
  "source": "/project/storage/data.xlsx",
  "sheet_name": "Sheet1",
  "updated_records": 2,
  "updated_cells": 2,
  "created_files": 0,
  "details": [
    {"row_id": 2, "columns": ["name"]},
    {"row_id": 5, "columns": ["status"]}
  ]
}
```

Identifiers must match exactly one row. Use strings for CSV identifiers to preserve leading zeros. Requests support up to 1,000 update entries and 5,000 cells. Repeated targets, missing headers or columns, duplicate identifiers, out-of-range rows, protected targets, and incompatible typed cell values fail the batch. `null` and the empty string clear cells. Excel date and time values accept compatible ISO strings. XLSX and Google Sheets store new text beginning with `=` as literal text. CSV values are stored as text.

A validation failure returns an appropriate 4xx status and a body such as:

```json
{
  "success": false,
  "message": "Spreadsheet update failed",
  "error": "Requested column does not exist",
  "updated_records": 0
}
```

Check `GET /api/v1/spreadsheet/status` for `accessible`, `last_successful_update` in UTC, and `last_update_status` (`never_updated`, `success`, `failed`, or `unverified`). If a write may have reached the source but could not be verified, the update returns an error with `update_status: "unverified"` and `updated_records: null`. Inspect the current source before retrying an unverified request.

## Architecture and operating limits

- `app/api` handles HTTP and dependency injection. `app/schemas` defines request and cell data. `app/services/spreadsheet_service.py` resolves sources and validates update plans before dispatching to the format-specific services.
- `app/repositories` maintains the registry, locks operations, and stages local writes. Local file writes use an advisory parent directory lock, verification before atomic replacement, and verification after replacement. Temporary files live in the source directory and are removed on handled failures. An abrupt process termination before replacement can leave a hidden `.spreadsheet-*` staging file.
- The CSV service accepts UTF-8 (with optional BOM) and BOM-marked UTF-16 with comma, semicolon, tab, or pipe delimiters. It retains the original header and untouched records byte for byte. A changed CSV record may be re-quoted.
- OpenPyXL preserves standard workbook styles, formulas, merges, and worksheets. Saving can invalidate cached formula results until the workbook recalculates. The service rejects updates when it detects workbook parts or features that would be discarded.
- Run one server worker and one replica for each managed Google spreadsheet. Registration and status are in-memory and reset when the server restarts. Google updates are serialized within the server, and local API writers cooperate through the filesystem lock. Avoid direct edits or structural changes from other tools while a batch is in progress. Google Sheets provides batch atomicity but offers no compare-and-set protection against external editors.
- Preview and update load the selected source into memory. Size the deployment for the spreadsheets it manages.

## Tests

```sh
venv/bin/python -m pytest -q
```

Tests create temporary local fixtures and mock Google Sheets requests, including authorization failures and verification outcomes.
