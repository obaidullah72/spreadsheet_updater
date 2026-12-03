"""EIN analysis request, deterministic results, and validated Gemini commentary."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

from app.core.exceptions import SpreadsheetError
from app.schemas.organization import normalize_ein


class FinancialRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ein: str

    @field_validator("ein")
    @classmethod
    def normalize(cls, value: str) -> str:
        value = value.strip()
        if len(value) == 8 and value.isascii() and value.isdecimal():
            value = "0" + value
        try:
            return normalize_ein(value)
        except SpreadsheetError as exc:
            raise ValueError(str(exc)) from None


class FinancialYear(BaseModel):
    financial_year: int
    fiscal_period_end: str | None = None
    filing_source: str
    filing_id: str | None = None
    filings_considered: int = 1
    revenue: float | None = None
    expenses: float | None = None
    assets: float | None = None
    liabilities: float | None = None
    contributions_grants: float | None = None
    program_service_revenue: float | None = None
    operating_expenses: float | None = None
    investment_income: float | None = None
    net_income: float | None = None
    net_deficit: float | None = None
    net_margin: float | None = None
    compared_to_year: int | None = None
    revenue_growth_pct: float | None = None
    expense_growth_pct: float | None = None
    assets_change: float | None = None
    liabilities_change: float | None = None
    missing_fields: list[str]


class Classification(BaseModel):
    classification: Literal["growth", "deficit", "low", "insufficient_data"]
    confidence: Literal["high", "moderate", "low"]
    data_sufficiency: Literal["sufficient", "partial", "insufficient"]
    summary: str
    financial_years_analyzed: int
    complete_years: int


class FinancialInsights(BaseModel):
    model_config = ConfigDict(extra="forbid")
    executive_summary: str
    revenue_trend: str
    expense_trend: str
    surplus_or_deficit: str
    strengths: list[str]
    concerns: list[str]
    significant_changes: list[str]
    financial_outlook: str
    classification_explanation: str
    missing_information: list[str]


class FinancialOrganization(BaseModel):
    organization_id: str
    ein: str
    name: str


class FinancialMetadata(BaseModel):
    data_source: Literal["postgresql"] = "postgresql"
    gemini_status: Literal["success", "not_configured", "timeout", "quota_exceeded", "invalid_credentials",
                           "invalid_response", "unavailable", "insufficient_data"]
    last_updated_at: datetime | None = None
    worksheet_updated_at: datetime | None = None
    filing_selection: str
    growth_min_pct: float
    sustained_deficit_years: int


class FinancialAnalysisResponse(BaseModel):
    success: bool = True
    organization: FinancialOrganization
    analysis: Classification
    financial_history: list[FinancialYear]
    insights: FinancialInsights | None = None
    warnings: list[str]
    metadata: FinancialMetadata
