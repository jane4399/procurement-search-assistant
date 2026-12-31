import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";
import ts from "typescript";

const source = readFileSync(new URL("../app/use-vendor-search.ts", import.meta.url), "utf8");
const code = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText;

const submitted = {
  query: "清洁剂", specification: "5 L", impaCode: "001234", category: "Auto detect",
  quantity: "48", unit: "EA", dueDate: "2026-11-06",
};
const filters = {
  expandSearch: false, registeredOnly: false, includeExternal: true, sortBy: "likelihood",
  vesselId: "", outcomes: [],
};
const result = { vendors: [{ id: "vendor", score: 53.2 }], elapsed_ms: 7, category: "Cleaning" };

// Run the hook with explicit renders and controlled fetch completion. A canceled
// request can still resolve here, so tests exercise the response guard too.
function createHarness() {
  const state = [];
  let index = 0;
  function changed(previous, next) {
    return !previous || previous.length !== next.length || next.some((item, i) => !Object.is(item, previous[i]));
  }
  const react = {
    useMemo(factory, deps) {
      const i = index++;
      if (changed(state[i]?.deps, deps)) state[i] = { deps, value: factory() };
      return state[i].value;
    },
    useState(initial) {
      const i = index++;
      if (!(i in state)) state[i] = initial;
      return [state[i], value => { state[i] = typeof value === "function" ? value(state[i]) : value; }];
    },
    useEffect(effect, deps) {
      const i = index++;
      if (changed(state[i]?.deps, deps)) {
        state[i]?.cleanup?.();
        state[i] = { deps, cleanup: effect() };
      }
    },
  };
  const timers = new Set();
  const requests = [];
  const exports = {};
  vm.runInNewContext(code, {
    exports, AbortController,
    require(name) { assert.equal(name, "react"); return react; },
    setTimeout(fn) { timers.add(fn); return fn; },
    clearTimeout(fn) { timers.delete(fn); },
    fetch(path, options) {
      return new Promise(resolve => requests.push({
        path, ...options,
        finish(data, ok = true) { resolve({ ok, json: async () => data }); },
      }));
    },
  });
  return {
    render(form = submitted, options = filters) {
      index = 0;
      return exports.useVendorSearch(form, options);
    },
    start() {
      assert.equal(timers.size, 1, "Only the latest submission should remain scheduled");
      const [run] = timers;
      timers.clear();
      const done = run();
      return { ...requests.at(-1), done };
    },
    timers,
  };
}

test("the submitted form is the only search payload and the server owns classification and vendor order", async () => {
  const ui = createHarness();
  assert.equal(ui.render(null).searching, false);
  assert.equal(ui.timers.size, 0);
  const outcomes = [{ toJSON() { throw new Error("History should never be serialized"); } }];
  const options = { ...filters, outcomes, scheduleRevision: "rev1" };
  const initial = ui.render(submitted, options);
  assert.equal(initial.searching, true);
  assert.equal(initial.searchResult, null);
  const req = ui.start();
  assert.equal(req.path, "/api/v1/search");
  assert.equal(req.method, "POST");
  assert.deepEqual(JSON.parse(req.body), {
    ...submitted, quantity: 48, expandSearch: false, registeredOnly: false, includeExternal: true,
    sortBy: "likelihood", vesselId: null, useScheduleDate: true,
  });
  assert.equal(req.body, JSON.stringify(initial.searchRequest));
  const vendors = [{ id: "B", score: 78 }, { id: "A", score: 78 }];
  req.finish({ ...result, vendors });
  await req.done;
  const view = ui.render(submitted, { ...options });
  assert.equal(view.searchResult.category, "Cleaning");
  assert.equal(view.searchResult.vendors, vendors);
  assert.equal(view.searching, false);
  assert.equal(ui.timers.size, 0);
});

test("switching filters hides stale candidates before debounce and ignores out-of-order responses", async () => {
  const ui = createHarness();
  ui.render();
  const first = ui.start();
  first.finish(result);
  await first.done;
  assert.equal(ui.render().searchResult.category, "Cleaning");
  assert.equal(ui.render(submitted, { ...filters, registeredOnly: true }).searchResult, null);
  const middle = ui.start();
  const options = { ...filters, vesselId: "v1", sortBy: "lead", expandSearch: true };
  ui.render(submitted, options);
  assert.equal(middle.signal.aborted, true);
  const last = ui.start();
  assert.equal(JSON.parse(last.body).vesselId, "v1");
  assert.equal(JSON.parse(last.body).sortBy, "lead");
  last.finish({ ...result, category: "Chemicals", vendors: [] });
  await last.done;
  middle.finish(result);
  await middle.done;
  const view = ui.render(submitted, options);
  assert.equal(view.searchResult.category, "Chemicals");
  assert.equal(view.searchResult.vendors.length, 0);
  assert.equal(view.searchError, "");
});

test("identical new submissions, refreshed evidence, and refreshed vessel dates each invalidate the result", async () => {
  const ui = createHarness();
  const repeated = { ...submitted };
  const updated = { ...filters, outcomes: [{ id: "event" }] };
  for (const [form, options] of [[submitted, filters], [repeated, filters], [repeated, updated],
    [repeated, { ...updated, scheduleRevision: "new" }]]) {
    const current = ui.render(form, options);
    assert.equal(current.searching, true);
    assert.equal(current.searchResult, null);
    const req = ui.start();
    req.finish(result);
    await req.done;
    assert.equal(ui.render(form, options).searchResult.category, "Cleaning");
  }
});

test("a failed schedule refresh invalidates delivery even with the same snapshot timestamp", async () => {
  const ui = createHarness();
  const options = { ...filters, vesselId: "v1", scheduleRevision: "s1", scheduleFresh: true };
  ui.render(submitted, options);
  const req = ui.start();
  assert.equal(JSON.parse(req.body).useScheduleDate, true);
  req.finish(result);
  await req.done;
  assert.equal(ui.render(submitted, { ...options, scheduleFresh: false }).searchResult, null);
  assert.equal(JSON.parse(ui.start().body).useScheduleDate, false);
});

test("incomplete results and service errors never expose a savable result", async () => {
  const ui = createHarness();
  ui.render();
  const first = ui.start();
  first.finish({ ...result, category: "" });
  await first.done;
  assert.equal(ui.render().searchResult, null);
  assert.match(ui.render().searchError, /Incomplete/);
  const retry = { ...submitted };
  assert.equal(ui.render(retry).searchError, "");
  const req = ui.start();
  req.finish({ detail: "Vessel not found" }, false);
  await req.done;
  const view = ui.render(retry);
  assert.equal(view.searchResult, null);
  assert.equal(view.searchError, "Vessel not found");
  assert.equal(view.searching, false);
});
