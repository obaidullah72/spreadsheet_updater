import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {runInNewContext} from "node:vm";

const elements = new Map();
function element() {
  return {
    hidden: true, disabled: false, dataset: {}, children: [],
    addEventListener(event, handler) { this[event] = handler; },
    removeAttribute(name) { delete this[name]; },
    replaceChildren() { this.children = []; },
    append(child) { this.children.push(child); },
    querySelector() { return this.list ??= element(); },
  };
}
function get(id) {
  if (!elements.has(id)) elements.set(id, element());
  return elements.get(id);
}

const requests = [];
let confirmed = false;
let nextPoll;
let fail = false;
let reportRun = false;
let legacyRun = false;
const progress = {id: "run", total: 2, processed: 1, successful: 1, updated: 1,
  skipped: 0, unavailable: 0, failed: 0, status: "running", issues: []};
get("access-key").value = "test-key";
runInNewContext(readFileSync(new URL("../app/dashboard/dashboard.js", import.meta.url), "utf8"), {
  document: {getElementById: get, createElement: element},
  window: {confirm: () => confirmed},
  ResizeObserver: class { observe() {} },
  Response, AbortSignal,
  setTimeout(resolve) { nextPoll = resolve; },
  async fetch(url, options) {
    if (url === "/dashboard-config") return Response.json({organization_url: "/orgs", api_key_required: true});
    requests.push([url, options.method, options.headers["X-API-Key"]]);
    if (fail) return Response.json({error: "Worksheet unavailable"}, {status: 503});
    if (options.method === "POST") return Response.json(progress, {status: 202});
    return Response.json({...progress, status: "completed", processed: 2, skipped: 1,
      issues: [{row: 3, reason: "Missing EIN"}],
      ...(legacyRun ? {} : {reports_generated: reportRun ? 1 : 0,
      reports: reportRun ? [{ein: "010000003", source: "ProPublica", category: "Deficit",
        summary: "Expenses exceeded revenue.", financial_history: [
          {financial_year: 2024, revenue: 100, expenses: 120, net_income: -20},
        ]}] : []}),
    });
  },
});

const button = get("bulk-categories");
const status = get("bulk-status");
await button.click();
assert.equal(requests.length, 0);
confirmed = true;
const run = button.click();
assert.equal(button.disabled, true);
assert.equal(get("bulk-progress").hidden, false);
assert.match(status.textContent, /Starting/);
await button.click();
while (!nextPoll) await new Promise(setImmediate);
assert.equal(requests.length, 1);
assert.match(status.textContent, /1 of 2 organizations processed/);
nextPoll();
await run;
assert.deepEqual(requests, [
  ["/orgs/bulk-categories", "POST", "test-key"],
  ["/orgs/bulk-categories/run", "GET", "test-key"],
]);
assert.match(status.textContent, /completed.*2 of 2 organizations processed/);
assert.match(get("bulk-issues").querySelector().children[0].textContent, /Row 3.*Missing EIN/);
assert.equal(button.disabled, false);
assert.equal(get("bulk-progress").hidden, true);

fail = true;
await button.click();
assert.equal(status.textContent, "Worksheet unavailable");
assert.equal(status.dataset.error, "true");
assert.equal(button.disabled, false);

fail = false;
reportRun = true;
nextPoll = null;
const reportButton = get("bulk-categories-reports");
const reportRequest = reportButton.click();
assert.equal(button.disabled, true);
assert.equal(reportButton.disabled, true);
while (!nextPoll) await new Promise(setImmediate);
assert.equal(requests.at(-1)[0], "/orgs/bulk-categories?generate_reports=true");
nextPoll();
await reportRequest;
assert.match(status.textContent, /1 report generated/);
const report = get("bulk-reports");
assert.equal(report.hidden, false);
assert.match(report.querySelector().children[0].children[0].children[0].textContent, /010000003.*Deficit.*ProPublica/);
assert.equal(button.disabled, false);
assert.equal(reportButton.disabled, false);

nextPoll = null;
const companyButton = get("bulk-categories-company");
const companyRequest = companyButton.click();
assert.equal(button.disabled, true);
assert.equal(companyButton.disabled, true);
while (!nextPoll) await new Promise(setImmediate);
assert.equal(requests.at(-1)[0], "/orgs/bulk-categories/company");
nextPoll();
await companyRequest;
assert.match(status.textContent, /without usable public filings/);
assert.equal(companyButton.disabled, false);

legacyRun = true;
nextPoll = null;
const legacyRequest = reportButton.click();
while (!nextPoll) await new Promise(setImmediate);
nextPoll();
await legacyRequest;
assert.match(status.textContent, /2 of 2 organizations processed/);
assert.match(status.textContent, /server did not return report-generation results/);
assert.equal(status.dataset.error, "true");
assert.equal(report.hidden, true);
assert.equal(get("bulk-issues").hidden, false);
assert.equal(reportButton.disabled, false);
