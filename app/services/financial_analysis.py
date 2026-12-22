"""Build one coherent financial observation per fiscal year from stored filings."""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from app.core.config import Settings
from app.core.exceptions import SpreadsheetError
from app.db.connection import Database
from app.integrations.gemini import Gemini
from app.repositories.organization_repository import OrganizationRepository
from app.schemas.financial_analysis import (
    Classification, FinancialAnalysisResponse, FinancialMetadata, FinancialOrganization, FinancialYear,
)

METRICS = {
    "revenue": ("total_revenue", "cy_total_revenue", "revenue"),
    "expenses": ("total_expenses", "cy_total_expenses", "expenses"),
    "assets": ("total_assets_end_of_year", "total_assets", "assets"),
    "liabilities": ("total_liabilities_end_of_year", "total_liabilities", "liabilities"),
    "contributions_grants": ("contributions_gifts_grants", "cy_contributions_grants", "contributions_grants"),
    "program_service_revenue": ("cy_program_service_revenue", "program_service_revenue"),
    "operating_expenses": ("total_operating_expenses", "operating_expenses"),
    "investment_income": ("investment_income", "cy_investment_income"),
}
IRS_SOURCES = ("irs_data_990", "irs_data_990ez", "irs_data_990pf")
SELECTION = (
    "One filing per tax or fiscal year. Rank explicit amendments, filings with both revenue and expenses, "
    "IRS source records, filing date, then completeness. Keep financial metrics from the selected filing. "
    "Flattened arrays with unverified year alignment establish years only."
)


def decimal_value(value):
    if type(value) not in (int, float, str, Decimal):
        return None
    try:
        number = Decimal(str(value).strip())
        if number.is_finite() and (number == 0 or Decimal("1e-100") <= abs(number) <= Decimal("1e100")):
            return number
    except InvalidOperation:
        pass
    return None


def timestamp(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return value.astimezone(timezone.utc) if isinstance(value, datetime) and value.tzinfo else None


def fiscal_year(filing: dict) -> int | None:
    begin = filing.get("tax_period_begin_date")
    end = filing.get("tax_period_end_date")
    for value in (
        filing.get("tax_year"), filing.get("fiscal_year"), filing.get("financial_year"),
        begin[:4] if isinstance(begin, str) else None, filing.get("year"),
        end[:4] if isinstance(end, str) else None,
    ):
        number = decimal_value(value)
        if number is not None and 1900 <= number <= 2200 and number == int(number):
            return int(number)
    return None


def records(value):
    if isinstance(value, dict):
        yield value
    elif isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))


def filing_candidates(data: dict):
    source = data.get("source_records")
    if isinstance(source, dict):
        for label in IRS_SOURCES:
            for item in records(source.get(label)):
                yield label, item
    for label in ("historical_filings", "filing"):
        for item in records(data.get(label)):
            years = item.get("tax_year")
            if not isinstance(years, list):
                years = item.get("year")
            if isinstance(years, list):
                for year in years:
                    yield label, {"tax_year": year}
            else:
                yield label, item


def filing_metrics(filing):
    metrics = {}
    for name, aliases in METRICS.items():
        for key in aliases:
            value = decimal_value(filing.get(key))
            if value is not None:
                metrics[name] = value
                break
    return metrics


def percentage(current, previous):
    if current is None or previous is None or previous <= 0:
        return None
    return round(float((Decimal(str(current)) - Decimal(str(previous))) * 100 / Decimal(str(previous))), 2)


def difference(current, previous):
    if current is None or previous is None:
        return None
    return float(Decimal(str(current)) - Decimal(str(previous)))


def history(data: dict) -> list[FinancialYear]:
    candidates = {}
    for label, filing in filing_candidates(data):
        year = fiscal_year(filing)
        if year is None:
            continue
        metrics = filing_metrics(filing)
        amended = any(str(filing.get(key)).strip().lower() in ("true", "1", "yes", "x", "amended")
                      for key in ("amended", "is_amended", "amended_return", "filing_status"))
        revised = filing.get("return_timestamp") or filing.get("filed_at") or filing.get("updated_at")
        revised_at = timestamp(revised)
        if revised_at is None and isinstance(revised, str):
            try:
                revised_at = datetime.fromisoformat(revised).replace(tzinfo=timezone.utc)
            except ValueError:
                pass
        rank = (amended, {"revenue", "expenses"} <= metrics.keys(), label in IRS_SOURCES,
                revised_at.timestamp() if revised_at else 0, len(metrics), str(filing.get("id", "")))
        candidates.setdefault(year, []).append((rank, label, filing, metrics))
    result = []
    for year, filings in sorted(candidates.items()):
        _, label, filing, metrics = max(filings, key=lambda item: item[0])
        values = {key: float(value) for key, value in metrics.items()}
        revenue, expenses = metrics.get("revenue"), metrics.get("expenses")
        net = revenue - expenses if revenue is not None and expenses is not None else None
        end = filing.get("tax_period_end_date")
        previous = result[-1] if result else None
        row = FinancialYear(
            financial_year=year, fiscal_period_end=end if isinstance(end, str) else None,
            filing_source=label, filing_id=str(filing["id"]) if type(filing.get("id")) in (str, int) else None,
            filings_considered=len(filings), **values,
            net_income=float(net) if net is not None else None,
            net_deficit=float(-net) if net is not None and net < 0 else None,
            net_margin=round(float(net * 100 / revenue), 2) if net is not None and revenue > 0 else None,
            missing_fields=[key for key in METRICS if key not in metrics],
        )
        if previous:
            row.compared_to_year = previous.financial_year
            row.revenue_growth_pct = percentage(row.revenue, previous.revenue)
            row.expense_growth_pct = percentage(row.expenses, previous.expenses)
            row.assets_change = difference(row.assets, previous.assets)
            row.liabilities_change = difference(row.liabilities, previous.liabilities)
        result.append(row)
    return result


def classify(rows: list[FinancialYear], growth_min: float, deficit_years: int) -> Classification:
    complete = [row for row in rows if row.net_income is not None]
    counts = {"financial_years_analyzed": len(rows), "complete_years": len(complete)}
    if not complete or complete[-1] != rows[-1]:
        return Classification(classification="insufficient_data", confidence="low", data_sufficiency="insufficient",
                              summary=("The latest available fiscal year lacks a comparable revenue and expense pair."
                                       if rows else "No filings with an identifiable fiscal year are available."),
                              **counts)
    latest = complete[-1]
    comparison = complete[-2] if len(complete) >= 2 else None
    sufficient = comparison is not None
    confidence = "high" if len(complete) >= 3 and len(complete) == len(rows) else "moderate"
    if latest.net_income < 0:
        window = rows[-deficit_years:]
        sustained = len(window) == deficit_years and all(
            year.net_income is not None and year.net_income < 0 for year in window
        )
        reason = (f"Expenses exceeded revenue in the latest {deficit_years} reported fiscal years." if sustained
                  else "Expenses exceeded revenue in the latest fiscal year. A sustained deficit is not established.")
        return Classification(classification="deficit", confidence=confidence if sustained else "moderate",
                              data_sufficiency="sufficient" if sufficient else "partial", summary=reason, **counts)
    if comparison is None:
        return Classification(classification="insufficient_data", confidence="low", data_sufficiency="partial",
                              summary="One fiscal year has revenue and expenses. A trend requires at least two.",
                              **counts)
    improvement = latest.net_income - comparison.net_income
    baseline = max(abs(comparison.revenue), abs(comparison.expenses), 1)
    if latest.net_income > 0 and improvement > 0 and improvement >= baseline * (growth_min / 100):
        return Classification(classification="growth", confidence=confidence, data_sufficiency="sufficient",
                              summary="The latest filing shows a surplus and net income improved enough to meet the growth threshold.",
                              **counts)
    return Classification(classification="low", confidence=confidence, data_sufficiency="sufficient",
                          summary="The latest year has no deficit and the improvement in net income falls below the growth rule.",
                          **counts)


class FinancialAnalysis:
    def __init__(self, database: Database, settings: Settings):
        self.database = database
        self.repository = OrganizationRepository()
        self.gemini = Gemini(settings.gemini_api_key, settings.gemini_model)
        self.growth_min = settings.financial_growth_min_pct
        self.deficit_years = settings.financial_deficit_years

    def analyze(self, ein: str) -> FinancialAnalysisResponse:
        with self.database.transaction() as session:
            record = self.repository.by_ein(session, ein)
            if record is None:
                raise SpreadsheetError("Organization EIN was not found in PostgreSQL", 404)
            organization = FinancialOrganization(organization_id=record.organization_id, ein=record.ein, name=record.name)
            data = record.data
            worksheet_updated_at = timestamp(data.get("updated_at"))
            dates = [parsed for value in (data.get("updated_at"), record.db_synced_at, record.created_at)
                     if (parsed := timestamp(value)) is not None]
        financial_history = history(data)
        classification = classify(financial_history, self.growth_min, self.deficit_years)
        warnings = []
        if not financial_history:
            warnings.append("No filings with an identifiable tax or fiscal year are stored.")
        if any(row.missing_fields for row in financial_history):
            warnings.append("Missing figures are left blank. Comparisons use the previous available filing year.")
        if any(row.filings_considered > 1 for row in financial_history):
            warnings.append("Multiple candidates in a fiscal year were evaluated and one was selected.")
        summary = {"analysis": classification.model_dump(), "financial_history": [
            row.model_dump(exclude={"filing_id"}) for row in financial_history
        ], "warnings": warnings}
        insights, status = self.gemini.analyze(summary) if any(
            any(getattr(row, metric) is not None for metric in METRICS) for row in financial_history
        ) else (None, "insufficient_data")
        return FinancialAnalysisResponse(
            organization=organization, analysis=classification, financial_history=financial_history,
            insights=insights, warnings=warnings,
            metadata=FinancialMetadata(
                gemini_status=status, last_updated_at=max(dates, default=None), worksheet_updated_at=worksheet_updated_at,
                filing_selection=SELECTION,
                growth_min_pct=self.growth_min, sustained_deficit_years=self.deficit_years,
            ),
        )
def _fmt_money(amount: float | None) -> str:
    if amount is None:
        return "N/A"
    sign = "-" if amount < 0 else ""
    val = abs(amount)
    if val >= 1_000_000:
        return f"{sign}${val / 1_000_000:.2f}M"
    if val >= 1_000:
        return f"{sign}${val / 1_000:.1f}K"
    return f"{sign}${val:,.0f}"


def yearly_summary(rows: list[FinancialYear], max_years: int = 4) -> str:
    valid = [r for r in rows if r.revenue is not None or r.expenses is not None]
    recent = valid[-max_years:] if max_years > 0 else valid
    parts = []
    for row in recent:
        net_str = ""
        if row.net_income is not None:
            prefix = "+" if row.net_income >= 0 else ""
            net_str = f", Net {prefix}{_fmt_money(row.net_income)}"
        growth_str = f" ({row.revenue_growth_pct:+.1f}% YoY)" if row.revenue_growth_pct is not None else ""
        parts.append(
            f"FY{row.financial_year}: Rev {_fmt_money(row.revenue)}, Exp {_fmt_money(row.expenses)}{net_str}{growth_str}"
        )
    return " | ".join(parts)