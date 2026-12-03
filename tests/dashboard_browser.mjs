import assert from "node:assert/strict";
import {mkdtempSync, rmSync} from "node:fs";
import {spawn} from "node:child_process";
import {once} from "node:events";
import {tmpdir} from "node:os";
import {join} from "node:path";

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const appPort = process.env.DASHBOARD_TEST_PORT || "18243";
const chromePort = process.env.DASHBOARD_TEST_CHROME_PORT || "18244";
const base = `http://127.0.0.1:${appPort}`;
const chromeBase = `http://127.0.0.1:${chromePort}`;
const profile = mkdtempSync(join(tmpdir(), "dashboard-chrome-"));
const app = spawn("venv/bin/python", ["-m", "uvicorn", "app.main:app", "--port", appPort], {stdio: "ignore"});
const chrome = spawn(process.env.CHROME_BIN || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", [
  "--headless", "--no-first-run", "--disable-background-networking", "--remote-debugging-port=" + chromePort,
  "--user-data-dir=" + profile, "about:blank",
], {stdio: "ignore"});
let socket;
async function retry(fn) {
  for (let i = 0; i < 100; i++) {
    try { if (await fn()) return; } catch {}
    await sleep(200);
  }
  throw new Error("Browser check timed out");
}
try {
  await retry(async () => (await fetch(base)).ok);
  let targets;
  await retry(async () => (targets = await (await fetch(chromeBase + "/json/list")).json()).length);
  socket = new WebSocket(targets.find((target) => target.type === "page").webSocketDebuggerUrl);
  await once(socket, "open");
  let id = 0;
  const pending = new Map();
  socket.onmessage = ({data}) => {
    const response = JSON.parse(data);
    if (!pending.has(response.id)) return;
    const done = pending.get(response.id);
    pending.delete(response.id);
    done(response.result);
  };
  const command = (method, params = {}) => new Promise((resolve) => {
    pending.set(++id, resolve);
    socket.send(JSON.stringify({id, method, params}));
  });
  const evaluate = async (expression) => (await command("Runtime.evaluate", {expression, returnByValue: true})).result.value;
  await command("Emulation.setDeviceMetricsOverride", {width: 390, height: 844, deviceScaleFactor: 2, mobile: true});
  await command("Page.navigate", {url: base});
  await retry(() => evaluate("document.readyState === 'complete' && Boolean(document.getElementById('lookup'))"));
  await evaluate("document.getElementById('ein').value = 'invalid'; document.getElementById('lookup').requestSubmit()");
  assert.match(await evaluate("document.getElementById('form-error').textContent"), /Enter an EIN/);
  await evaluate("document.getElementById('ein').value = '99999998'; document.getElementById('lookup').requestSubmit()");
  await retry(() => evaluate("!document.getElementById('form-error').hidden"));
  assert.match(await evaluate("document.getElementById('form-error').textContent"), /not found/);
  await evaluate("document.getElementById('ein').value = '00000001'; document.getElementById('lookup').requestSubmit()");
  assert.equal(await evaluate("!document.getElementById('loading').hidden && document.getElementById('analyze').disabled"), true);
  await retry(() => evaluate("!document.getElementById('results').hidden"));
  assert.equal(await evaluate("document.querySelectorAll('#financial-rows tr').length"), 2);
  assert.ok(await evaluate("document.getElementById('classification').textContent.length > 0"));
  assert.ok(await evaluate("document.documentElement.scrollWidth <= window.innerWidth"));
  await evaluate(`(() => {
    const originalFetch = window.fetch;
    window.fetch = (url, options) => {
      if (!String(url).endsWith("/sync/sheet")) return originalFetch(url, options);
      window.syncRequest = [url, options.method];
      const ok = !window.failSync;
      return Promise.resolve(new Response(JSON.stringify(ok
        ? {sheet_status: "synced", worksheet: "Org", worksheet_updated_at: "2026-12-04T12:00:00Z"}
        : {error: "Worksheet denied the update"}), {status: ok ? 200 : 403}));
    };
  })()`);
  await evaluate("document.getElementById('sync-sheet').click()");
  await retry(() => evaluate("document.getElementById('sync-status').textContent.includes('Synced to Google Sheets')"));
  assert.deepEqual(await evaluate("window.syncRequest"), ["/api/v1/organizations/demo%3A000000001/sync/sheet", "POST"]);
  assert.match(await evaluate("document.getElementById('org-meta').textContent"), /Sheet updated/);
  await evaluate("window.failSync = true; document.getElementById('sync-sheet').click()");
  await retry(() => evaluate("document.getElementById('sync-status').dataset.error === 'true'"));
  assert.match(await evaluate("document.getElementById('sync-status').textContent"), /denied the update/);
  await command("Emulation.setDeviceMetricsOverride", {width: 1440, height: 900, deviceScaleFactor: 1, mobile: false});
  await sleep(300);
  assert.ok(await evaluate("document.querySelector('canvas').width >= 1000"));
  console.log("Chrome desktop/mobile: invalid EIN, API 404, loading, live analysis, chart, classification, and two-row history passed.");
} finally {
  socket?.close();
  const chromeClosed = chrome.exitCode === null && chrome.signalCode === null ? once(chrome, "close") : null;
  chrome.kill();
  app.kill();
  await chromeClosed;
  rmSync(profile, {recursive: true, force: true});
}
