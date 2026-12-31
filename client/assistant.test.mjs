import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import test from "node:test";
import vm from "node:vm";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";

const require = createRequire(import.meta.url);
const code = ts.transpileModule(readFileSync(new URL("../app/sourcing-assistant.tsx", import.meta.url), "utf8"), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
}).outputText;

const brief = {};
vm.runInNewContext(ts.transpileModule(readFileSync(new URL("../app/decision-brief.tsx", import.meta.url), "utf8"), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
}).outputText, { exports: brief, require: id => id.endsWith(".css") ? {} : require(id) });

function render(context, turns = [], cloud = "") {
  // Inject an open panel with a loaded status. Rendering must never call the provider.
  const values = [true, "", cloud, false, turns];
  const react = { ...React, useState: initial => React.useState(values.shift() ?? initial) };
  const exports = {};
  vm.runInNewContext(code, {
    exports, require: id => id === "react" ? react : id === "./decision-brief" ? brief : id.endsWith(".css") ? {} : require(id),
    fetch: () => { throw new Error("Unexpected external request"); },
  });
  return renderToStaticMarkup(React.createElement(exports.SourcingAssistant, context));
}

test("a tracked question uses the untried scope, with a local default", () => {
  const html = render({ trackingId: "demo" });
  assert.match(html, /untried candidates/);
  assert.match(html, /Local mode/);
  assert.match(html, /Find backups/);
  assert.doesNotMatch(html, /checkbox|Send this question/);
});

test("even an available cloud provider requires explicit consent after typing", () => {
  const html = render({ search: { query: "bolts" } }, [], "Azure OpenAI");
  assert.match(html, /type="checkbox" disabled=""/);
  assert.doesNotMatch(html, /checked=""/);
  assert.match(html, /Quick actions stay local/);
});

test("untrusted vendor strings and draft text render as text, with real zero separate from unknown", () => {
  const vendor = { id: "1", name: "<script>vendor</script>", registered: true, score: 51.02,
    reasons: ["Observed"], delivery: { status: "unknown", arrival_date: null, reason: "Check deadline" },
    quote: { total: 0, packs: 11, packSize: 24, packUnit: "EA/CS", received: 264, extra: 14,
      unitPrice: 0, currency: "USD", unit: "ea" } };
  const html = render({ search: { query: "bolts" } }, [{
    id: 1, question: "Compare", mode: "fallback", answer: "Test", vendors: [vendor],
    draft: "<img src=x onerror=alert(1)>",
  }]);
  assert.doesNotMatch(html, /<img|<script/);
  assert.match(html, /Cloud unavailable/);
  assert.match(html, /USD 0.00/);
  assert.match(html, /Unknown/);
  assert.match(html, /14 extra/);
  assert.match(html, /Copy draft/);
});
test("sourcing plan renders cited history as text and rejects malformed evidence", () => {
  const plan = { next: { vendorId: "1", vendorName: "Dock Co", delivery: "unknown", arrival: null,
      currency: "USD", total: 0, rationale: "Evidence", evidence: ["PO example"] },
    deadlineLabel: "Saved cutoff", checked: 1, guidance: "Ask first", tradeoff: "", risks: [],
    cases: [{ caseId: "case-2", product: "<img src=x>", date: "2026-08-01", reason: "Alias", contacts: [
      { vendorId: "1", vendorName: "Dock Co", result: "Bought" },
    ] }] };
  const show = data => render({ trackingId: "demo" }, [{ id: 1, question: "Plan", mode: "shortcut",
    intent: "plan", answer: "Check stock", vendors: [], brief: data }]);
  const html = show(plan);
  assert.match(html, /1 untried/);
  assert.match(html, /Delivery unknown/);
  assert.match(html, /USD 0.00/);
  assert.match(html, /Case case-2/);
  assert.doesNotMatch(html, /<img/);
  assert.match(show({ ...plan, next: { ...plan.next, delivery: "green" } }), /Unable to verify/);
});
