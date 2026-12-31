import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import vm from "node:vm";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";

const require = createRequire(import.meta.url);
const filename = fileURLToPath(new URL("../app/email-sync.tsx", import.meta.url));
const compiled = ts.transpileModule(readFileSync(filename, "utf8"), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true },
}).outputText + "\nexports.testHelpers = { canReview, displayDate, displayPrice, sourceLabel };";

const vendor = { id: "synthetic-vendor", name: "Synthetic Vendor" };
const observation = {
  id: "synthetic-observation", version: 3, mailbox: "purchase@example.test", sender: "sales@example.test", subject: "IMPA availability",
  received_at: "2026-10-05T12:00:00Z", vendor_id: vendor.id, vendor_name: vendor.name, product_description: "",
  impa_code: "590101", result: "Out of stock", actual_price: 4.25, currency: "USD", unit: "EA", quantity: 10,
  restock_date: "2026-10-12", restock_text: "Expected October 12", source_locator: { attachment_name: "stock.xlsx", sheet: "Stock", row: 7 },
  evidence_text: "IMPA 590101 — temporarily out of stock", issues: [], status: "pending", confidence: "high",
};
const state = {
  runs: [], counts: { pending: 1, approved: 0, rejected: 0 }, configured: false,
  connection_status: "not_configured", read_only: true, read_messages_only: true,
};

function harness({ auth = { enabled: true, user: { role: "editor" } }, rows = [observation], drafts = {}, fakeFetch, sync = state } = {}) {
  const seeds = [sync, auth, rows, rows.length, "pending", 0, false, "", "", drafts, false, false];
  let index = 0;
  const react = { ...React, useState: initial => React.useState(seeds[index++] ?? initial) };
  const compiledModule = { exports: {} };
  vm.runInNewContext(compiled, {
    module: compiledModule, exports: compiledModule.exports,
    require: name => name === "react" ? react : name.endsWith(".css") ? {} : require(name),
    fetch: fakeFetch ?? (() => { throw new Error("Tests must not access the network"); }),
  }, { filename });
  return {
    helpers: compiledModule.exports.testHelpers,
    render() { index = 0; return renderToStaticMarkup(React.createElement(compiledModule.exports.EmailSync, { vendors: [vendor] })); },
  };
}

test("email review permissions fail closed for unknown sessions and are read-only for viewers", () => {
  const { canReview } = harness().helpers;
  assert.equal(canReview(null), false);
  assert.equal(canReview({}), false);
  assert.equal(canReview({ enabled: "false" }), false);
  assert.equal(canReview({ enabled: true, user: { role: "viewer" } }), false);
  assert.equal(canReview({ enabled: true, user: { role: "admin" } }), true);
  assert.equal(canReview({ enabled: true, user: { role: "editor" } }), true);
  assert.equal(canReview({ enabled: false, user: null }), true);
  const html = harness({ auth: { enabled: true, user: { role: "viewer" } } }).render();
  assert.match(html, /Read-only view/);
  assert.match(html, /<button[^>]*disabled=""[^>]*>Reject evidence/);
  assert.match(html, /<button[^>]*disabled=""[^>]*>Approve evidence/);
});

test("IMPA-only evidence preserves product identity and shows worksheet row provenance", () => {
  const html = harness().render();
  assert.match(html, /IMPA 590101/);
  assert.match(html, /stock\.xlsx · Stock · Row 7/);
  assert.match(html, /2026-10-12/);
  assert.match(html, /Restock is not delivery/);
  assert.match(harness({ rows: [{ ...observation, restock_date: null, restock_text: "" }] }).render(), /Restock date<\/dt><dd>Unknown/);
  assert.match(html, /UPO-only references/);
  assert.match(html, /Excluded: unread messages/);
});

test("extracted stock result is never silently selected for approval", () => {
  const html = harness().render();
  assert.match(html, /<dd>Out of stock<\/dd>/);
  assert.match(html, /<option value="" selected="">Select supported result/);
  assert.match(html, /<button[^>]*disabled=""[^>]*>Approve evidence/);
  const withConfirmation = harness({ drafts: { [observation.id]: { vendorId: vendor.id, result: "Out of stock", version: 3 } } }).render();
  assert.match(withConfirmation, /<button type="button" class="primary-button">Approve evidence/);
  assert.match(withConfirmation, /Price alone does not confirm stock/);
  assert.match(withConfirmation, /Approvals affect recommendations/);
});

test("missing prices, currency and unit remain unknown and date-only values do not shift timezones", () => {
  const { displayPrice, displayDate } = harness().helpers;
  assert.equal(displayPrice({ ...observation, actual_price: null }), "Unknown");
  assert.equal(displayPrice({ ...observation, actual_price: NaN }), "Unknown");
  assert.equal(displayPrice({ ...observation, currency: "", unit: "" }), "4.25 (currency unknown) / unit unknown");
  assert.equal(displayDate("2026-10-12"), "2026-10-12");
  assert.equal(displayDate(null), "Unknown");
  assert.equal(displayDate("not-a-date"), "Unknown");
});

test("source metadata and evidence text are rendered as escaped text, never executable HTML", () => {
  const html = harness({ rows: [{ ...observation, evidence_text: '<img src=x onerror="alert(1)">', source_locator: { attachment_name: '<script>alert(1)</script>', row: 2 } }] }).render();
  assert.match(html, /&lt;img/);
  assert.match(html, /&lt;script&gt;/);
  assert.doesNotMatch(html, /<img src=x|<script>/);
  assert.equal(harness().helpers.sourceLabel({ access_token: "not-for-display" }), "Email body");
});

test("unconfigured connection makes no live-sync claim and offers no start-sync action", () => {
  const html = harness().render();
  assert.match(html, /Mailbox: <strong>Not configured<\/strong>/);
  assert.match(html, /Read-only mailbox/);
  assert.doesNotMatch(html, /Last successful read|>Connected</);
  assert.doesNotMatch(html, />Start sync<|>Sync now</);
});

test("an empty review queue retains actions without duplicate headings or warnings for absent data", () => {
  const html = harness({ rows: [], sync: { ...state, counts: { ...state.counts, pending: 0 } } }).render();
  assert.match(html, /No evidence awaiting review/);
  assert.match(html, /Refresh evidence/);
  assert.match(html, /Preview vendor reply/);
  assert.match(html, /No storage, import or AI sharing/);
  assert.doesNotMatch(html, /<h[12]|Price alone|Restock is not delivery|Approvals affect|Page 1 of 1/);
});

test("unsupported and ambiguous attachment issues remain visible even without an observation", () => {
  const html = harness({ rows: [], sync: { ...state, source_issues: [{
    mailbox: "purchase@example.test", subject: "Synthetic attachment", received_at: observation.received_at,
    issues: ["Unsupported attachment: stock.xls", "Ambiguous attachment: <script>bad</script>"],
  }] } }).render();
  assert.match(html, /Source issues \(1\)/);
  assert.match(html, /Unsupported attachment: stock.xls/);
  assert.match(html, /&lt;script&gt;bad&lt;\/script&gt;/);
  assert.doesNotMatch(html, /<script>/);
  assert.match(html, /Unsupported or ambiguous attachments are not used as inventory evidence/);
});

function interactiveHarness() {
  const states = [state, { enabled: true, user: { role: "editor" } }, [observation], 1, "pending", 0, false, "", "", {
    [observation.id]: { vendorId: vendor.id, result: "Out of stock", version: 3 },
  }, false, false];
  const refs = [];
  let stateIndex = 0;
  let refIndex = 0;
  let respond;
  const requests = [];
  const react = {
    ...React,
    useState(initial) {
      const index = stateIndex++;
      if (states.length <= index) states[index] = initial;
      return [states[index], next => { states[index] = typeof next === "function" ? next(states[index]) : next; }];
    },
    useRef(initial) { const index = refIndex++; refs[index] ??= { current: index === 0 ? true : initial }; return refs[index]; },
    useEffect() {}, useCallback(callback) { return callback; },
  };
  const compiledModule = { exports: {} };
  vm.runInNewContext(compiled, {
    module: compiledModule, exports: compiledModule.exports, AbortController,
    require: name => name === "react" ? react : name.endsWith(".css") ? {} : require(name),
    fetch(path, options) { requests.push({ path, ...options }); return new Promise(resolve => { respond = resolve; }); },
  }, { filename });
  function textOf(node) {
    if (typeof node === "string" || typeof node === "number") return String(node);
    if (Array.isArray(node)) return node.map(textOf).join("");
    return node?.props ? textOf(node.props.children) : "";
  }
  function find(node, predicate) {
    if (!node || typeof node !== "object") return null;
    if (Array.isArray(node)) return node.map(item => find(item, predicate)).find(Boolean) ?? null;
    return predicate(node) ? node : find(node.props?.children, predicate);
  }
  return {
    requests, states,
    button(label) {
      stateIndex = 0; refIndex = 0;
      return find(compiledModule.exports.EmailSync({ vendors: [vendor] }), node => node.type === "button" && textOf(node) === label);
    },
    respond(status, payload) { respond({ ok: status < 400, status, json: async () => payload }); },
  };
}

test("concurrent clicks submit one versioned review and 409 blocks retries until refresh", async () => {
  const ui = interactiveHarness();
  const submit = ui.button("Approve evidence");
  assert.equal(submit.props.disabled, false);
  submit.props.onClick();
  submit.props.onClick();
  assert.equal(ui.requests.length, 1, "A synchronous lock must prevent double submission before React rerenders");
  assert.equal(ui.requests[0].method, "POST");
  assert.deepEqual(JSON.parse(ui.requests[0].body), { expectedVersion: 3, decision: "approve", vendor_id: vendor.id, result: "Out of stock" });
  ui.respond(409, { detail: { message: "Version conflict" } });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(ui.requests.length, 1, "A conflict must not auto-retry a mutation");
  assert.match(ui.states[7], /Another user already changed/);
  assert.match(ui.states[7], /No automatic retry/);
  assert.equal(ui.button("Approve evidence").props.disabled, true);
  assert.equal(ui.button("Reject evidence").props.disabled, true);
  assert.equal(ui.button("Refresh evidence").props.disabled, false);
});
