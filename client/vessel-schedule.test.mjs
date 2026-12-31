import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import test from "node:test";
import vm from "node:vm";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";

const require = createRequire(import.meta.url);
const source = readFileSync(new URL("../app/vessel-schedule.tsx", import.meta.url), "utf8");
const code = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
}).outputText;

function schedule(canSync, fresh, snapshot = null) {
  const requests = [], snapshots = [], exports = {};
  const server = { can_sync: canSync, fresh, vessels: [{ id: "v1" }], sync: { completed_at: "test" } };
  let initial, tick;
  const hooks = {
    useCallback: fn => fn, useRef: current => ({ current }),
    useState: value => [value === null ? snapshot : value, () => {}], useEffect: fn => fn(),
  };
  vm.runInNewContext(code, {
    exports, AbortController, document: { visibilityState: "visible" },
    require: id => id === "react" ? hooks : id.endsWith(".css") ? {} : require(id),
    setTimeout: fn => { initial = fn; }, setInterval: fn => { tick = fn; },
    async fetch(url, options) {
      requests.push(options.method ?? "GET");
      const ok = !server.fail || !url.includes(server.fail);
      return { ok, json: async () => ok ? { ...server } : { detail: "Failed" } };
    },
  });
  const render = expanded => exports.VesselSchedule({ expanded, onState: data => snapshots.push(data) });
  function refreshButton(element) {
    if (element?.type === "button" && element.props["aria-label"] === "Refresh schedule") return element;
    return [element?.props?.children].flat().filter(Boolean).map(refreshButton).find(Boolean);
  }
  const click = refreshButton(render(true)).props.onClick;
  const run = async fn => { fn(); await new Promise(resolve => setImmediate(resolve)); };
  return { server, requests, snapshots, initial: () => run(initial), tick: () => run(tick), click: () => run(click),
    html: (expanded = true) => renderToStaticMarkup(render(expanded)) };
}

test("schedule rows distinguish planned dates from ETAs and retain workbook references", () => {
  const row = { id: "v1", name: "Freighter", destination: "Port", source_sheet: "Plan", source_row: 13,
    schedule_date: "2026-07-10", date_kind: "planned_delivery", delivery_time: "After noon" };
  const ui = schedule(true, true, { fresh: true, can_sync: true, total: 2, snapshot_total: 2,
    last_success_at: "2026-06-10T10:15:00Z", vessels: [row, { ...row, id: "v2", date_kind: "eta", schedule_date: null }] });
  const html = ui.html();
  assert.match(html, /Up to date/);
  assert.match(html, /2026-06-10T10:15:00Z/);
  assert.match(html, /DATE \/ DELIVERY DATE/);
  assert.match(html, /Planned delivery/);
  assert.match(html, /ETA/);
  assert.match(html, /Plan · Row 13/);
  assert.match(html, /After noon/);
  assert.match(html, /Unknown/);
  assert.equal(html.match(/<button[^>]+disabled/g)?.length, 1);
  assert.equal(ui.html(false), "");
});

test("only real sync failures surface outside the schedule tab", () => {
  const snapshot = { fresh: false, vessels: [], total: 0, snapshot_total: 0 };
  const warning = schedule(false, false, { ...snapshot, sync: { status: "succeeded", error: "2 rows have unknown dates" } });
  assert.equal(warning.html(false), "");
  assert.match(warning.html(), /2 rows have unknown dates/);
  assert.doesNotMatch(warning.html(), /Previous|Next/);
  const failure = schedule(false, false, { ...snapshot, sync: { status: "failed", error: "Sync failed" } });
  assert.match(failure.html(false), /role="alert"[^>]*>[^<]*Sync failed/);
  assert.match(failure.html(), /Stale/);
});

test("viewers reload the shared snapshot on startup, click and timer without attempting workbook sync", async () => {
  const ui = schedule(false, false);
  await ui.initial();
  ui.server.fresh = true;
  await ui.click();
  await ui.tick();
  assert.deepEqual(ui.snapshots.map(state => state.fresh), [false, true, true]);
  assert.ok(ui.requests.every(method => method === "GET"));
});

test("a failed sync invalidates a previously fresh selector, retaining its last known rows", async () => {
  const ui = schedule(true, true);
  await ui.initial();
  ui.server.fail = "/sync";
  await ui.tick();
  assert.deepEqual(ui.requests, ["GET", "GET", "POST"]);
  assert.deepEqual(ui.snapshots.map(state => state.fresh), [true, false]);
  assert.deepEqual(ui.snapshots.at(-1).vessels, [{ id: "v1" }]);
});

test("a stale editor snapshot is refreshed; a failed selector reload cannot leave fresh state", async () => {
  const ui = schedule(true, false);
  await ui.initial();
  assert.deepEqual(ui.requests, ["GET", "GET", "POST", "GET", "GET"]);
  ui.server.fresh = true;
  await ui.click();
  assert.equal(ui.snapshots.at(-1).fresh, true);
  ui.server.fail = "limit=500";
  await ui.click();
  assert.equal(ui.snapshots.at(-1).fresh, false);
});
