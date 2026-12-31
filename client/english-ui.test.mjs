import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import vm from "node:vm";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";

const root = new URL("../", import.meta.url);
const require = createRequire(import.meta.url);
const han = /\p{Script=Han}/u;
const components = readdirSync(new URL("app/", root)).filter((file) => file.endsWith(".tsx") || file === "use-vendor-search.ts");

test("application copy is English including the vendor search hook", () => {
  const failures = [];
  for (const name of components) {
    const source = readFileSync(new URL(`app/${name}`, root), "utf8");
    const tree = ts.createSourceFile(name, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
    function visit(node) {
      const isText = ts.isStringLiteralLike(node) || ts.isJsxText(node) ||
        [ts.SyntaxKind.TemplateHead, ts.SyntaxKind.TemplateMiddle, ts.SyntaxKind.TemplateTail].includes(node.kind);
      if (isText && han.test(node.text)) {
        const { line } = tree.getLineAndCharacterOfPosition(node.getStart(tree));
        failures.push(`${name}:${line + 1}`);
      }
      ts.forEachChild(node, visit);
    }
    visit(tree);
    assert.doesNotMatch(source, /["']zh(?:-CN|-Hans|-Hant)?["']/u, `${name} must not force a Chinese display locale`);
  }
  assert.deepEqual(failures, [], "Unexpected non-English UI literals (source data is not scanned)");
});

test("both application entry points declare English document language", () => {
  for (const name of ["client/index.html", "app/layout.tsx"]) {
    assert.match(readFileSync(new URL(name, root), "utf8"), /<html lang="en">/u);
  }
});

function component(name, exported) {
  const file = fileURLToPath(new URL(`app/${name}`, root));
  const code = ts.transpileModule(readFileSync(file, "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020,
      jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true },
  }).outputText;
  const compiledModule = { exports: {} };
  vm.runInNewContext(code, {
    module: compiledModule, exports: compiledModule.exports,
    require: (id) => id.endsWith(".css") ? {} : require(id),
    fetch: () => { throw new Error("Language tests must not access the network"); },
  }, { filename: file });
  return compiledModule.exports[exported];
}

test("notes UI is English without translating or discarding a user's original note", () => {
  const VendorNotesEditor = component("vendor-notes.tsx", "VendorNotesEditor");
  const note = "User-entered note: 急单请先电话确认";
  const html = renderToStaticMarkup(React.createElement(VendorNotesEditor, {
    vendorId: "synthetic-vendor", initialNote: note, onSaved() {},
  }));
  assert.match(html, /My notes draft/);
  assert.match(html, /Save note/);
  assert.ok(html.includes(note), "Original business text must remain unchanged");
  assert.equal(han.test(html.replace(note, "")), false);
});

test("the collapsed schedule stays out of the way and the schedule tab loads in English", () => {
  const VesselSchedule = component("vessel-schedule.tsx", "VesselSchedule");
  const render = expanded => renderToStaticMarkup(React.createElement(VesselSchedule, {
    expanded, selectedId: "", onState() {}, onSelect() {},
  }));
  assert.equal(render(false), "");
  const html = render(true);
  assert.equal(han.test(html), false);
  assert.match(html, /Loading schedule/);
  assert.match(html, /Filter vessels/);
  assert.doesNotMatch(html, /No matching|Previous|Next/);
});
