"use strict";

const byId = (id) => document.getElementById(id);
const labels = {
  growth: "Growth", deficit: "Deficit", low: "Low cash", insufficient_data: "Insufficient Data",
};
const unavailable = {
  not_configured: "Gemini is not configured. The financial calculations are available above.",
  timeout: "Gemini timed out. The financial calculations are available above.",
  quota_exceeded: "Gemini’s request quota was reached.",
  invalid_credentials: "Gemini could not authenticate.",
  invalid_response: "Gemini returned an unreadable analysis.",
  insufficient_data: "There are no usable financial figures for Gemini to interpret.",
};
const money = new Intl.NumberFormat("en-US", {style: "currency", currency: "USD", maximumFractionDigits: 2});
const compact = new Intl.NumberFormat("en-US", {notation: "compact", maximumFractionDigits: 1});
const formatMoney = (value) => value == null ? "—" : money.format(value);
const percent = (value) => value == null ? "—" : `${value}%`;
const add = (parent, tag, text, className) => {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  parent.append(node);
  return node;
};

const configuration = fetch("/dashboard-config")
  .then((response) => {
    if (!response.ok) throw new Error("Dashboard configuration is unavailable.");
    return response.json();
  })
  .then((config) => {
    byId("access-field").hidden = !config.api_key_required;
    byId("access-key").required = config.api_key_required;
    return config;
  })
  .catch(() => null);

let chartRows = [];
let currentResult = null;
let syncing = false;

function drawChart() {
  if (byId("chart-panel").hidden || byId("results").hidden || !chartRows.length) return;
  const canvas = byId("chart");
  const width = Math.max(byId("chart-scroll").clientWidth, chartRows.length * 54 + 70);
  const height = 230;
  const scale = window.devicePixelRatio || 1;
  canvas.width = width * scale;
  canvas.height = height * scale;
  // The canvas uses intrinsic CSS dimensions scaled by its backing pixel ratio.
  canvas.style.width = `${width}px`;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.scale(scale, scale);
  const figures = chartRows.flatMap((row) => [row.revenue, row.expenses]).filter((value) => value !== null);
  const low = Math.min(0, ...figures);
  const high = Math.max(0, ...figures);
  const top = 15, bottom = 195, left = 66;
  const y = (value) => top + (high - value) * (bottom - top) / (high - low || 1);
  ctx.font = "12px system-ui";
  ctx.textAlign = "right";
  const tickCount = high === low ? 1 : 5;
  for (let tick = 0; tick < tickCount; tick++) {
    const value = high - (high - low) * tick / 4;
    const position = y(value);
    ctx.strokeStyle = "#dce5de";
    ctx.beginPath();
    ctx.moveTo(left, position);
    ctx.lineTo(width - 10, position);
    ctx.stroke();
    ctx.fillStyle = "#526561";
    ctx.fillText(compact.format(value), left - 9, position + 4);
  }
  const slot = (width - left - 10) / chartRows.length;
  const barWidth = Math.min(26, slot / 3);
  chartRows.forEach((row, i) => {
    const middle = left + (i + 0.5) * slot;
    for (const [value, shift, color] of [[row.revenue, -barWidth - 1, "#16745e"], [row.expenses, 1, "#a87939"]]) {
      if (value == null) continue;
      ctx.fillStyle = color;
      ctx.fillRect(middle + shift, Math.min(y(0), y(value)), barWidth, Math.max(1, Math.abs(y(0) - y(value))));
    }
    ctx.fillStyle = "#526561";
    ctx.textAlign = "center";
    ctx.fillText(row.financial_year, middle, 218);
  });
}

function renderOrganizationMetadata({organization, metadata}) {
  const ein = organization.ein.replace(/^(..)/, "$1-");
  const formatDate = (value) => new Date(value).toLocaleString(undefined, {
    dateStyle: "medium", timeStyle: "short",
  });
  const updated = metadata.last_updated_at ? formatDate(metadata.last_updated_at) : "unavailable";
  const worksheet = metadata.worksheet_updated_at ? ` · Sheet updated ${formatDate(metadata.worksheet_updated_at)}` : "";
  byId("org-meta").textContent = `EIN ${ein} · Last updated ${updated}${worksheet}`;
}

function render(result) {
  const {organization, analysis, financial_history: history, metadata, insights, warnings} = result;
  byId("organization").textContent = organization.name;
  currentResult = result;
  byId("sync-status").hidden = true;
  renderOrganizationMetadata(result);
  byId("classification").textContent = labels[analysis.classification];
  byId("classification").dataset.category = analysis.classification;
  byId("summary").textContent = analysis.summary;
  byId("confidence").textContent = `Confidence: ${analysis.confidence} · Complete years: ${analysis.complete_years} of ${history.length}`;
  const metricBox = byId("metrics");
  metricBox.replaceChildren();
  const latest = history.at(-1);
  if (latest) {
    const metrics = [["Revenue", latest.revenue], ["Expenses", latest.expenses],
      [latest.net_income < 0 ? "Net deficit" : "Net income", latest.net_income],
      ["Assets", latest.assets], ["Liabilities", latest.liabilities]];
    for (const [label, value] of metrics) {
      const card = add(metricBox, "div", undefined, "metric");
      add(card, "span", `${label} · ${latest.financial_year}`);
      add(card, "strong", formatMoney(value));
    }
  }
  const rows = byId("financial-rows");
  const filings = byId("selected-filings");
  rows.replaceChildren();
  filings.replaceChildren();
  for (const year of history) {
    const row = add(rows, "tr");
    add(row, "th", year.financial_year).scope = "row";
    for (const value of [
      formatMoney(year.revenue), percent(year.revenue_growth_pct), formatMoney(year.expenses),
      percent(year.expense_growth_pct), formatMoney(year.net_income), percent(year.net_margin),
      formatMoney(year.assets), formatMoney(year.assets_change), formatMoney(year.liabilities),
      formatMoney(year.liabilities_change), formatMoney(year.contributions_grants),
      formatMoney(year.program_service_revenue), formatMoney(year.operating_expenses), formatMoney(year.investment_income),
    ]) add(row, "td", value);
    const source = year.filing_source.replaceAll("_", " ");
    const missing = year.missing_fields.map((field) => field.replaceAll("_", " ")).join(", ");
    add(filings, "li", `${year.financial_year}: ${source}${year.filing_id ? ` (${year.filing_id})` : ""} · ${year.filings_considered} candidate(s)${missing ? ` · Missing: ${missing}` : ""}`);
  }
  byId("empty-history").hidden = history.length > 0;
  byId("table-scroll").hidden = !history.length;
  byId("selection").textContent = metadata.filing_selection;
  const warningList = byId("warnings");
  warningList.replaceChildren();
  for (const warning of warnings) add(warningList, "li", warning);
  warningList.hidden = !warnings.length;
  const insightsBox = byId("insights");
  insightsBox.replaceChildren();
  const insightLabels = {executive_summary: "Executive summary", revenue_trend: "Revenue trend",
    expense_trend: "Expense trend", surplus_or_deficit: "Surplus or deficit", strengths: "Strengths",
    concerns: "Concerns", significant_changes: "Significant changes", financial_outlook: "Financial outlook",
    classification_explanation: "Classification", missing_information: "Missing information"};
  if (insights) {
    for (const [key, title] of Object.entries(insightLabels)) {
      const value = insights[key];
      if (!value?.length) continue;
      const section = add(insightsBox, "section", undefined, "insight");
      add(section, "h3", title);
      if (Array.isArray(value)) {
        const list = add(section, "ul");
        for (const item of value) add(list, "li", item);
      } else {
        add(section, "p", value);
      }
    }
  }
  byId("ai-status").hidden = Boolean(insights);
  byId("ai-status").textContent = unavailable[metadata.gemini_status] || "Gemini insights are unavailable.";
  chartRows = history;
  byId("chart-panel").hidden = !history.some((row) => row.revenue !== null || row.expenses !== null);
  byId("results").hidden = false;
  drawChart();
  byId("organization").focus();
}

byId("lookup").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (syncing) return;
  const input = byId("ein");
  const value = input.value.trim();
  const error = byId("form-error");
  error.hidden = true;
  if (!/^(?:[0-9]{8,9}|[0-9]{2}-[0-9]{7})$/.test(value)) {
    error.textContent = "Enter an EIN such as 10015091 or 01-0015091.";
    error.hidden = false;
    input.setAttribute("aria-invalid", "true");
    input.focus();
    return;
  }
  input.removeAttribute("aria-invalid");
  byId("analyze").disabled = true;
  byId("loading").hidden = false;
  byId("results").hidden = true;
  currentResult = null;
  try {
    const config = await configuration;
    if (!config) throw new Error("Dashboard configuration is unavailable. Reload the page and try again.");
    const headers = {"Content-Type": "application/json"};
    if (config.api_key_required) headers["X-API-Key"] = byId("access-key").value;
    const response = await fetch(config.analysis_url, {
      method: "POST", headers, body: JSON.stringify({ein: value.replace("-", "").padStart(9, "0")}),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "Financial analysis could not be completed.");
    render(result);
  } catch (failure) {
    error.textContent = failure.message || "Financial analysis is unavailable. Try again.";
    error.hidden = false;
  } finally {
    byId("loading").hidden = true;
    byId("analyze").disabled = false;
  }
});
byId("sync-sheet").addEventListener("click", async () => {
  if (syncing || !currentResult) return;
  const {organization, metadata} = currentResult;
  const button = byId("sync-sheet");
  const status = byId("sync-status");
  syncing = true;
  button.disabled = true;
  byId("analyze").disabled = true;
  status.hidden = false;
  status.dataset.error = "false";
  status.textContent = "Syncing organization to Google Sheets…";
  try {
    const config = await configuration;
    if (!config) throw new Error("Dashboard configuration is unavailable.");
    const headers = {};
    if (config.api_key_required) headers["X-API-Key"] = byId("access-key").value;
    const url = `${config.organization_url}/${encodeURIComponent(organization.organization_id)}/sync/sheet`;
    const response = await fetch(url, {method: "POST", headers});
    const result = await response.json();
    if (!response.ok || result.sheet_status !== "synced") {
      throw new Error(result.error || "Spreadsheet sync could not be confirmed.");
    }
    if (result.worksheet_updated_at) {
      metadata.worksheet_updated_at = result.worksheet_updated_at;
      if (Date.parse(result.worksheet_updated_at) >= (Date.parse(metadata.last_updated_at) || 0)) {
        metadata.last_updated_at = result.worksheet_updated_at;
      }
      renderOrganizationMetadata(currentResult);
    }
    status.textContent = result.worksheet ? `Synced to Google Sheets · ${result.worksheet}` : "Synced to Google Sheets.";
  } catch (failure) {
    status.dataset.error = "true";
    status.textContent = failure.message || "Spreadsheet sync failed. Try again.";
  } finally {
    syncing = false;
    button.disabled = false;
    byId("analyze").disabled = false;
  }
});

new ResizeObserver(drawChart).observe(byId("chart-panel"));

async function runBulkCategories(generateReports, matchByCompany = false) {
  const buttons = [byId("bulk-categories"), byId("bulk-categories-reports"), byId("bulk-categories-company")];
  let prompt = "Run categories for every organization in the connected spreadsheet?";
  if (generateReports) {
    prompt = "Run categories for every organization and look up public IRS filings by EIN where usable reports are missing?";
  }
  if (matchByCompany) {
    prompt = "Look up public IRS filings by company name, city, and state and write financial categories for unique matches?";
  }
  if (buttons[0].disabled || !window.confirm(prompt)) return;
  const status = byId("bulk-status");
  const progress = byId("bulk-progress");
  const issues = byId("bulk-issues");
  const reports = byId("bulk-reports");
  buttons.forEach((button) => { button.disabled = true; });
  reports.hidden = true;
  reports.open = false;
  reports.querySelector("ul").replaceChildren();
  status.hidden = false;
  status.dataset.error = "false";
  status.textContent = "Starting category run…";
  progress.hidden = false;
  progress.removeAttribute("value");
  issues.hidden = true;
  issues.open = false;
  issues.querySelector("ul").replaceChildren();

  try {
    const config = await configuration;
    if (!config) throw new Error("Dashboard configuration is unavailable.");
    const headers = {};
    if (config.api_key_required) headers["X-API-Key"] = byId("access-key").value;
    const url = `${config.organization_url}/bulk-categories`;
    const request = async (path, method) => {
      const response = await fetch(path, {method, headers, signal: AbortSignal.timeout(10000)});
      const result = await response.json();
      if (matchByCompany && method === "POST" && [404, 405].includes(response.status)) {
        throw new Error("Restart the backend to load the company-name category workflow.");
      }
      if (!response.ok) throw new Error(result.error || "Category run status could not be loaded.");
      return result;
    };
    const startUrl = matchByCompany ? `${url}/company` : generateReports ? `${url}?generate_reports=true` : url;
    let run = await request(startUrl, "POST");
    while (true) {
      if (run.total !== null) {
        progress.max = Math.max(run.total, 1);
        progress.value = run.processed;
      }
      const reportsAvailable = Number.isInteger(run.reports_generated) && Array.isArray(run.reports)
        && run.generate_reports !== false;
      const counts = run.total === null ? "" : [
        `${run.processed} of ${run.total} organizations processed`, `${run.successful} successful`,
        `${run.updated} categories updated`, `${run.skipped} skipped`,
        `${run.unavailable} without ${matchByCompany ? "usable public filings" : "available reports"}`, `${run.failed} failed`,
        ...(generateReports && reportsAvailable ? [`${run.reports_generated} report${run.reports_generated === 1 ? "" : "s"} generated`] : []),
      ].join(" · ");
      if (run.status !== "running") {
        const missingReports = generateReports && !reportsAvailable;
        status.dataset.error = String(run.status === "failed" || missingReports);
        const message = run.status === "failed" ? bulkCategoryError(run.error, matchByCompany)
          : run.failed ? "Category run completed with errors." : "Category run completed.";
        status.textContent = [
          message, counts,
          missingReports ? "The server did not return report-generation results. Restart the backend with the updated code, then try again." : "",
        ].filter(Boolean).join(" ");
        const list = issues.querySelector("ul");
        const runIssues = Array.isArray(run.issues) ? run.issues : [];
        for (const issue of runIssues) {
          const item = document.createElement("li");
          item.textContent = `Row ${issue.row} — ${issue.reason}`;
          list.append(item);
        }
        issues.hidden = !runIssues.length;
        if (generateReports && reportsAvailable) {
          const reportList = reports.querySelector("ul");
          for (const report of run.reports) {
            const item = add(reportList, "li");
            const detail = add(item, "details");
            add(detail, "summary", `${report.ein} · ${report.category} · ${report.source}`);
            add(detail, "p", report.summary);
            const years = add(detail, "ul");
            for (const year of report.financial_history) {
              add(years, "li", `${year.financial_year} · Revenue ${formatMoney(year.revenue)} · Expenses ${formatMoney(year.expenses)} · Net income ${formatMoney(year.net_income)}`);
            }
          }
          reports.hidden = !run.reports.length;
        }
        break;
      }
      status.textContent = counts || "Reading organizations from Google Sheets…";
      await new Promise((resolve) => setTimeout(resolve, 1500));
      run = await request(`${url}/${encodeURIComponent(run.id)}`, "GET");
    }
  } catch (failure) {
    status.dataset.error = "true";
    status.textContent = failure.message || "Category run status could not be loaded.";
  } finally {
    progress.hidden = true;
    buttons.forEach((button) => { button.disabled = false; });
  }
}

function bulkCategoryError(error, matchByCompany) {
  if (!matchByCompany && error === "Organization worksheet is missing required identity or name headers") {
    return "This worksheet is missing the required EIN-based columns. Choose Run Categories by Company Name for a sheet with Company, Company City, and Company State.";
  }
  return error;
}

byId("bulk-categories").addEventListener("click", () => runBulkCategories(false));
byId("bulk-categories-reports").addEventListener("click", () => runBulkCategories(true));
byId("bulk-categories-company").addEventListener("click", () => runBulkCategories(false, true));
