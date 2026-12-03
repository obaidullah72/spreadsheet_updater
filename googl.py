
import google.auth
from googleapiclient.discovery import build

SPREADSHEET_ID = "1sBZodc69eyLVFXUmuAfHxg1bJrscQyhHPYuzUBHTTGI"

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets"
]

credentials, project_id = google.auth.default(
    scopes=SCOPES
)

service = build(
    "sheets",
    "v4",
    credentials=credentials
)

spreadsheet = service.spreadsheets().get(
    spreadsheetId=SPREADSHEET_ID
).execute()

print("Google Sheets connection successful!")
print("Project:", project_id)
print("Spreadsheet:", spreadsheet["properties"]["title"])

print("\nAvailable worksheets:")

for sheet in spreadsheet.get("sheets", []):
    print("-", sheet["properties"]["title"])
