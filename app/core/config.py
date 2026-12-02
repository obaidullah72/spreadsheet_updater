"""Application settings loaded from the environment and local .env file."""

from pathlib import Path

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_ignore_empty=True, extra="ignore")

    app_name: str = "Spreadsheet Updater"
    app_env: str = "development"
    debug: bool = True
    api_v1_prefix: str = "/api/v1"
    google_application_credentials: Path | None = None
    default_sheet_name: str = "Sheet1"
    allowed_directories: list[Path] = [Path("storage")]
    api_key: SecretStr | None = None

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
