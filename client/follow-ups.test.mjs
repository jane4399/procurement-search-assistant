import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import vm from "node:vm";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";

const load = createRequire(import.meta.url);
const account = React.createContext(null);
const source = readFileSync(new URL("../app/follow-ups.tsx", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, {compilerOptions: {
  module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
}}).outputText;
const components = {};
vm.runInNewContext(compiled, { exports: components, require(name) {
  if (name === "./auth-gate") return {WorkspaceAccount: account};
  if (name === "./workspace") return {Icon: () => null};
  return name.endsWith(".css") ? {} : load(name);
}});
const row = { id:"change", uso_number:"USO-1", item_number:"009", vessel_name:"Ocean",
  title:"Review delivery", detail:"Schedule changed", reason:"schedule", query:"Bolts",
  due_date:null, revision:"candidate-1", snoozed_until:null };
const queue = { today:"2027-01-01", items:[row, {...row, id:"deferred", query:"Gloves",
  title:"Confirm supply", reason:"deadline", due_date:"2027-01-02", snoozed_until:"2027-01-02"}] };
function render(snoozed = false, role = "editor", data = queue) {
  return renderToStaticMarkup(React.createElement(account.Provider, {value:{user:{role}}},
    React.createElement(components.FollowUpList, {queue:data, snoozed})));
}
test("active queue shows one action and no guessed deadline for schedule changes", () => {
  const html = render();
  assert.match(html,/USO-1/);
  assert.match(html,/009/);
  assert.match(html,/Review delivery/);
  assert.match(html,/Bolts/);
  assert.doesNotMatch(html,/Gloves|Jan 2/);
  assert.match(html,/Snooze/);
});
test("snoozed items can be restored and calendar dates stay on the source day", () => {
  const html = render(true);
  assert.match(html,/Gloves/);
  assert.match(html,/Jan 2/);
  assert.match(html,/Restore/);
  assert.doesNotMatch(html,/Bolts/);
});
test("viewers can open but cannot defer or restore team actions", () => {
  for (const later of [true, false]) {
    const html = render(later, "viewer");
    assert.match(html,/Open /);
    assert.doesNotMatch(html,/Snooze|Restore/);
  }
});
test("an empty queue isn't a loading state", () => {
  assert.match(render(false, "editor", {today:queue.today,items:[]}), /No follow-ups due/);
});
