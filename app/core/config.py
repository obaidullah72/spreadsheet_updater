"""Application settings loaded from the environment and local .env file."""

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.exceptions import SpreadsheetError
from app.integrations.google_sheets import spreadsheet_id
from app.schemas.spreadsheet import SourceSelection, SourceType, Text


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_ignore_empty=True, extra="ignore", hide_input_in_errors=True,
    )

    app_name: str = "Spreadsheet Updater"
    app_env: str = "development"
    debug: bool = True
    api_v1_prefix: str = "/api/v1"
    spreadsheet_type: SourceType | None = None
    spreadsheet_path: Text | None = None
    spreadsheet_name: Text | None = None
    google_spreadsheet_id: Text | None = None
    google_worksheet_name: Text | None = None
    google_application_credentials: Path | None = None
    google_auth_mode: Literal["service_account", "adc"] = "service_account"
    database_url: SecretStr | None = None
    gemini_api_key: SecretStr | None = None
    gemini_model: str | None = None
    financial_growth_min_pct: float = Field(default=2, ge=0, le=100)
    financial_deficit_years: int = Field(default=2, ge=2, le=10)
    default_sheet_name: Text = "Sheet1"
    allowed_directories: list[Path] = [Path("storage")]
    api_key: SecretStr | None = None

    def configured_source(self) -> SourceSelection | None:
        if self.spreadsheet_type is None:
            return None
        if self.spreadsheet_type == SourceType.GOOGLE_SHEETS:
            return SourceSelection(
                source_type=self.spreadsheet_type,
                source=self.google_spreadsheet_id,
                sheet_name=self.google_worksheet_name,
            )
        return SourceSelection(
            source_type=self.spreadsheet_type,
            source=self.spreadsheet_path,
            sheet_name=self.spreadsheet_name if self.spreadsheet_type == SourceType.XLSX else None,
        )

    @model_validator(mode="after")
    def validate_source_configuration(self) -> "Settings":
        if self.spreadsheet_type == SourceType.GOOGLE_SHEETS:
            if self.google_spreadsheet_id is None:
                raise ValueError("GOOGLE_SPREADSHEET_ID is required for a Google Sheets source")
            try:
                spreadsheet_id(self.google_spreadsheet_id)
            except SpreadsheetError:
                raise ValueError("GOOGLE_SPREADSHEET_ID must be a Google Sheets URL or ID") from None
        elif self.spreadsheet_type is not None:
            if self.spreadsheet_path is None:
                raise ValueError("SPREADSHEET_PATH is required for a local source")
            if Path(self.spreadsheet_path).suffix.lower() != "." + self.spreadsheet_type:
                raise ValueError("SPREADSHEET_PATH extension must match SPREADSHEET_TYPE")
        return self

    @field_validator("spreadsheet_type", mode="before")
    @classmethod
    def normalize_spreadsheet_type(cls, value: object) -> object:
        return "google_sheets" if value == "google" else value

    @field_validator("debug", mode="before")
    @classmethod
    def parse_debug_mode(cls, value: object) -> object:
        # Some launch environments export DEBUG=release.
        return False if value == "release" else value

    @model_validator(mode="after")
    def require_production_key(self) -> "Settings":
        if self.app_env.casefold() == "production":
            if not self.api_key or not self.api_key.get_secret_value():
                raise ValueError("API_KEY is required in production")
        return self
