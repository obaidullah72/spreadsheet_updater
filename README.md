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

## PostgreSQL and organization APIs

Configure PostgreSQL through `DATABASE_URL` in `.env`. For a local server that already
allows the current connection without a password, use a URL like
`postgresql+psycopg://postgres@localhost:5432/spreadsheet`. For other environments use
a dedicated database role and supply credentials through the deployment environment.
Apply the additive migration once before using the organization routes.

```sh
venv/bin/alembic upgrade head
venv/bin/python run.py
```

The migration creates `spreadsheet_organizations` with an ID primary key, a unique EIN,
a JSONB document for filing and source data, and separate status, timestamp, and error
columns for each sync direction. FastAPI opens database connections on demand.

To use existing Application Default Credentials, set `GOOGLE_AUTH_MODE=adc`.
The app resolves ADC through Google's standard credential chain. In
`service_account` mode it loads the JSON file named by
`GOOGLE_APPLICATION_CREDENTIALS`. In both cases set `GOOGLE_SPREADSHEET_ID` and
`GOOGLE_WORKSHEET_NAME` to the target spreadsheet and exact tab title.
The configured Google identity needs Viewer access for reads and Editor access for writes.

| Method | Route | Result |
| --- | --- | --- |
| GET | `/api/v1/health` | Application liveness and version |
| GET | `/api/v1/status` | PostgreSQL connection and independent Google authentication, access, and worksheet checks |
| POST | `/api/v1/organizations` | Create in PostgreSQL and attempt Google sync when configured |
| POST | `/api/v1/organizations/demo` | Create or retrieve the single synthetic demo in PostgreSQL |
| GET | `/api/v1/organizations/{organization_id}` | Retrieve the JSONB document and both synchronization states |
| POST | `/api/v1/organizations/{organization_id}/sync/db` | Import or update one organization from the worksheet |
| POST | `/api/v1/organizations/{organization_id}/sync/sheet` | Export one stored organization to the worksheet |
| DELETE | `/api/v1/organizations/{organization_id}/demo` | Clean up the reserved demo and clear its worksheet cells if synced |

Use the interactive Swagger UI at `http://127.0.0.1:8000/docs`. If `API_KEY` is
configured, pass it as `X-API-Key` for status and organization routes. Example workflow
for a disposable spreadsheet or the reserved demo in a test deployment:

```sh
curl -sS http://127.0.0.1:8000/api/v1/status
curl -sS -X POST http://127.0.0.1:8000/api/v1/organizations/demo
curl -sS http://127.0.0.1:8000/api/v1/organizations/demo:000000001
curl -sS -X POST http://127.0.0.1:8000/api/v1/organizations/demo:000000001/sync/sheet
curl -sS -X POST http://127.0.0.1:8000/api/v1/organizations/demo:000000001/sync/db
curl -i -X DELETE http://127.0.0.1:8000/api/v1/organizations/demo:000000001/demo
```

Use `POST /api/v1/organizations` with `ein` and `name` and optionally
`filing`, `historical_filings`, `source_records`, `generated_report` or
either verification object. A creation response includes `organization_id`, the
normalized EIN, `data` and each integration's sync state. An unsuccessful sheet
write after a committed create is reported in `google_sheets.status` and
`google_sheets.error`. Use the sheet sync endpoint to retry. The two sync endpoints
report the requested direction and return a conflict for duplicate identities.

### Worksheet mapping and verification

- New organizations use `ein:<nine digits>`. Imports retain the ID in
  `organization_key` and restore leading zeroes in numeric worksheet EIN cells.
  Organization names and contacts map to `filing.*` columns.
- Dotted headers map to nested objects. JSON arrays and objects stay structured
  in PostgreSQL. The exporter preserves the two-cell `source_records.irs_data_990`
  convention and serializes structured values as literal JSON text. Date-formatted
  worksheet numbers are read as ISO dates or timestamps.
- A worksheet with historical filings uses a `historical_filings` JSON column.
  The app appends this header on the first write that requires it. Unmapped
  fields fail with a validation error. Existing data columns keep their positions.
- Sheet writes target specific cells, protect formulas and derived cells, and
  check formulas for changes or newly returned errors on readback. An accepted
  write with failed verification produces `unverified` sync status. The same
  PostgreSQL advisory lock serializes organization writers within deployments
  sharing one database. Coordinate independent edits to the same worksheet with
  synchronization requests.

### Running the tests

```sh
venv/bin/python -m pytest -q
```

For the PostgreSQL-backed organization tests, set `TEST_DATABASE_URL` to a
migrated disposable PostgreSQL database, then run the same command. The fixtures
remove their synthetic rows and mock Google API calls. The PostgreSQL-backed
tests are skipped when `TEST_DATABASE_URL` is absent.

## Financial analysis dashboard

Install the project dependencies with `venv/bin/python -m pip install -r requirements.txt`.
Set `DATABASE_URL` and the Google Sheets settings described above, then apply the
existing organization migration if needed. Run `venv/bin/python run.py` and open
`http://127.0.0.1:8000/`. Enter a nine-digit EIN with or without a hyphen, or paste an eight-digit EIN
from Sheets if its leading zero was dropped. The dashboard
uses stored PostgreSQL organizations. To analyze an organization that only exists
in Sheets, first import it through that organization's `/sync/db` endpoint.
After an analysis loads, **Sync to spreadsheet** sends that organization's stored
fields to the configured tab and displays the outcome. It stores the deterministic
financial classification in `Categories` as Growth, Low cash, Deficit, or
Insufficient Data. Gemini insights stay in
the analysis view.

Set `GEMINI_API_KEY` and `GEMINI_MODEL` to use Gemini. For example, select
`gemini-3.5-flash-lite` if your key has access to it. Both values are passed to
the backend through the environment. Gemini receives calculated metrics and
missing-data indicators, with no raw filing records, organization IDs, or contacts.
If Gemini is unavailable, the API still returns the deterministic analysis with
a provider status. See the [Gemini REST API reference](https://ai.google.dev/api/generate-content).

```sh
curl -sS http://127.0.0.1:8000/api/v1/organizations/financial-analysis \
  -H 'Content-Type: application/json' \
  -d '{"ein":"010015091"}'
```

The example requires that EIN to exist in PostgreSQL. The endpoint returns 404
for an unknown EIN and 422 for an invalid format. If application `API_KEY` is
configured, pass it as `X-API-Key` or supply it in the dashboard's access field.
The API contract and response schema are at `/docs`. A successful response includes
`organization` (ID, EIN, name), `analysis` (classification, confidence and
reason), `financial_history` (yearly metrics, filing selection and missing values),
`insights` (validated Gemini JSON or null), `warnings`, and `metadata` including
the provider status and the latest known update timestamps. For an example
deterministic result, an organization with only a single complete fiscal year
and a surplus can return this analysis object:

```json
{
  "classification": "insufficient_data",
  "confidence": "low",
  "data_sufficiency": "partial",
  "summary": "One fiscal year has revenue and expenses. A trend requires at least two.",
  "financial_years_analyzed": 1,
  "complete_years": 1
}
```

### How the analysis works

- Select one filing for each reported tax or fiscal year. Explicit amendments
  rank first, followed by filings with both revenue and expenses, then IRS source,
  filing timestamp, and completeness. Figures come from the selected filing.
  Unverified flattened arrays supply year labels only because their values may
  not line up with those years.
- Net income uses revenue minus expenses. Margin and percentage changes require a
  positive denominator. Comparisons use the previous reported fiscal year;
  missing figures remain null. Asset and liability changes are dollar differences.
- The latest complete year with negative net income is classified as deficit.
  `FINANCIAL_DEFICIT_YEARS` controls how many latest reported deficits establish a
  sustained pattern. Growth requires a positive latest net income and improvement
  over the previous complete result of at least `FINANCIAL_GROWTH_MIN_PCT` percent
  of the previous period's larger absolute revenue or expense total. Remaining
  comparable results are low. Without comparable data, the API reports
  `insufficient_data`.
- Organization writes include the UTC `updated_at` stamp in the same Sheets batch
  as the changed cells. Rejected batches leave the previous stamp intact.
  An accepted batch whose readback fails is marked unverified. An identical row
  with a stamp uses its previous update time. Existing spreadsheet rows may have
  a blank stamp until first synchronized. PostgreSQL stores the stamp in JSONB,
  so this enhancement requires no additional database migration.

Run the optional browser interaction check with `node tests/dashboard_browser.mjs`
(Node.js 22+ and Chrome). It uses the existing PostgreSQL demo created by
`POST /api/v1/organizations/demo`. Set `CHROME_BIN` if Chrome is installed
elsewhere. This test starts its own local server and uses the locally configured
integrations. Run it against a local deployment without an application API key.
