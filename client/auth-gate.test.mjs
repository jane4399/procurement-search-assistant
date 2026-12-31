import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import vm from "node:vm";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";

// No browser, server, credentials, network, or additional test dependency is
// needed. We compile the actual component in memory. For render branches we
// seed only initial auth state; React still executes its real SSR hooks/render.
const require = createRequire(import.meta.url);
const filename = fileURLToPath(new URL("../app/auth-gate.tsx", import.meta.url));
const compiled = ts.transpileModule(readFileSync(filename, "utf8"), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true },
}).outputText + "\nexports.testHelpers = { parseStatus, inviteTokenFromHash, clearInviteHash, inviteLink };";

const baseStatus = { enabled: true, setup_required: false, local_setup_allowed: false, user: null };
const member = (role = "editor", id = "synthetic-user") => ({ id, username: "synthetic.user", display_name: "Synthetic User", role });
const token = "A".repeat(43);

function harness({ status, url = "https://office.example.test/#tracking/synthetic-item", inertHooks = false } = {}) {
  let currentURL = new URL(url);
  const historyState = { synthetic: "preserved-state" };
  let replacedState = null;
  let hookIndex = 0;
  let fetchCount = 0;
  const seed = (initial) => {
    const index = hookIndex++;
    return status !== undefined && index === 0 ? status : status !== undefined && index === 1 ? false : initial;
  };
  const useSeededState = (initial) => React.useState(seed(initial));
  const inertState = (initial) => { const value = seed(initial); return [typeof value === "function" ? value() : value, () => {}]; };
  const react = { ...React, useState: inertHooks ? inertState : useSeededState };
  if (inertHooks) Object.assign(react, { useRef: (current) => ({ current }), useCallback: (callback) => callback, useEffect: () => {} });
  const fakeWindow = {
    get location() { return currentURL; },
    history: {
      state: historyState,
      replaceState(state, _title, path) { replacedState = state; currentURL = new URL(path, currentURL); },
    },
  };
  const compiledModule = { exports: {} };
  const context = vm.createContext({
    module: compiledModule, exports: compiledModule.exports, window: fakeWindow, URL, AbortController,
    require: (id) => id === "react" ? react : id.endsWith(".css") ? {} : require(id),
    fetch: () => { ++fetchCount; throw new Error("Tests must never make real authentication requests"); },
  });
  vm.runInContext(compiled, context, { filename });
  let mounts = 0;
  function ProtectedHome() {
    ++mounts;
    const session = React.useContext(compiledModule.exports.WorkspaceAccount);
    return React.createElement("div", { "data-protected-home": "true" }, "SYNTHETIC PROTECTED DATA",
      session?.user.display_name, session?.role, session?.controls);
  }
  const children = React.createElement(ProtectedHome);
  return {
    helpers: compiledModule.exports.testHelpers,
    render() { hookIndex = 0; return renderToStaticMarkup(React.createElement(compiledModule.exports.AuthGate, {}, children)); },
    element() { hookIndex = 0; return compiledModule.exports.AuthGate({ children }); },
    get mounts() { return mounts; }, get requests() { return fetchCount; },
    get url() { return currentURL; }, get replacedState() { return replacedState; }, historyState,
  };
}

test("AuthGate unknown state never mounts protected Home or starts a business request", () => {
  const gate = harness();
  const html = gate.render();
  assert.equal(gate.mounts, 0);
  assert.equal(gate.requests, 0);
  assert.match(html, /Verifying access/);
  assert.doesNotMatch(html, /SYNTHETIC PROTECTED DATA/);
});

test("unauthenticated status shows login, not procurement data or setup controls", () => {
  const gate = harness({ status: baseStatus });
  const html = gate.render();
  assert.equal(gate.mounts, 0);
  assert.match(html, /Sign in to your workspace/);
  assert.match(html, /autoComplete="current-password"/i);
  assert.doesNotMatch(html, /Create administrator and continue/);
  assert.doesNotMatch(html, /SYNTHETIC PROTECTED DATA/);
});

test("initial administrator form is shown only when setup is required and local setup is allowed", () => {
  const gate = harness({ status: { ...baseStatus, setup_required: true, local_setup_allowed: true } });
  const html = gate.render();
  assert.equal(gate.mounts, 0);
  assert.match(html, /Create administrator and continue/);
  assert.match(html, /Confirm password/);
  assert.match(html, /minLength="12"/i);
  assert.match(html, /maxLength="128"/i);
  assert.doesNotMatch(html, /SYNTHETIC PROTECTED DATA/);
});

test("LAN visitors cannot create the first administrator and see local-Mac guidance", () => {
  const gate = harness({ status: { ...baseStatus, setup_required: true, local_setup_allowed: false } });
  const html = gate.render();
  assert.equal(gate.mounts, 0);
  assert.match(html, /Complete initial setup on the server Mac/);
  assert.match(html, /127\.0\.0\.1:8080/);
  assert.doesNotMatch(html, /<form|type="password"|Create administrator and continue/);
});

test("confirmed disabled auth preserves legacy behavior while authenticated viewer receives read-only role and no team controls", () => {
  const disabled = harness({ status: { ...baseStatus, enabled: false } });
  assert.match(disabled.render(), /SYNTHETIC PROTECTED DATA/);
  assert.equal(disabled.mounts, 1);
  const viewer = harness({ status: { ...baseStatus, user: member("viewer") } });
  const html = viewer.render();
  assert.equal(viewer.mounts, 1);
  assert.match(html, /Viewer/);
  assert.doesNotMatch(html, /Manage team/);
});

test("an invitation is a gate even for an existing session until the user accepts or declines", () => {
  const gate = harness({ status: { ...baseStatus, user: member("admin") }, url: `https://office.example.test/#join=${token}` });
  const html = gate.render();
  assert.equal(gate.mounts, 0);
  assert.match(html, /Accept your invitation/);
  assert.match(html, /Set password and accept invitation/);
  assert.match(html, /Keep current account and decline invitation/);
});

test("invite consumption removes only its fragment, preserving tracking deep link, query, and history state", () => {
  const gate = harness({ url: `https://office.example.test/?view=compact#tracking/synthetic-item&join=${token}` });
  assert.equal(gate.helpers.inviteTokenFromHash(), token);
  gate.helpers.clearInviteHash(token);
  assert.equal(gate.url.hash, "#tracking/synthetic-item");
  assert.equal(gate.url.search, "?view=compact");
  assert.equal(gate.replacedState, gate.historyState);
  assert.equal(gate.helpers.inviteTokenFromHash(), null);
});

test("late invitation completion cannot erase a new invitation or an unrelated tracking link", () => {
  const newer = "B".repeat(43);
  const gate = harness({ url: `https://office.example.test/#join=${newer}&tracking/second` });
  gate.helpers.clearInviteHash(token);
  assert.equal(gate.helpers.inviteTokenFromHash(), newer);
  assert.equal(gate.url.hash, `#join=${newer}&tracking/second`);
  const trackingOnly = harness();
  trackingOnly.helpers.clearInviteHash(token);
  assert.equal(trackingOnly.url.hash, "#tracking/synthetic-item");
  assert.equal(trackingOnly.replacedState, null);
});

test("invitation link uses configured office origin rather than the administrator's loopback address", () => {
  const gate = harness({ url: "http://127.0.0.1:8080/" });
  assert.equal(gate.helpers.inviteLink({ ...baseStatus, access_url: "https://office.example.test:8443/" }, token), `https://office.example.test:8443/#join=${token}`);
  assert.throws(() => gate.helpers.inviteLink({ ...baseStatus, access_url: "https://username:password@office.example.test" }, token));
  assert.throws(() => gate.helpers.inviteLink({ ...baseStatus, access_url: "javascript:alert(1)" }, token));
});

test("malformed auth status is rejected, never interpreted as disabled auth", () => {
  const { helpers } = harness();
  for (const status of [{}, { ...baseStatus, enabled: "false" }, { ...baseStatus, user: { id: "bad", role: "superuser" } }, { ...baseStatus, user: undefined }]) {
    assert.throws(() => helpers.parseStatus(status));
  }
  assert.equal(helpers.parseStatus(baseStatus), baseStatus);
});

function findSessionFragment(element) {
  if (!element || typeof element !== "object") return null;
  if (element.type === React.Fragment && element.key !== null) return element;
  for (const child of React.Children.toArray(element.props?.children)) {
    const found = findSessionFragment(child);
    if (found) return found;
  }
  return null;
}

test("business subtree is keyed by identity and role so another session cannot inherit old drafts", () => {
  const a = harness({ status: { ...baseStatus, user: member("editor", "account-a") }, inertHooks: true });
  const b = harness({ status: { ...baseStatus, user: member("editor", "account-b") }, inertHooks: true });
  const viewer = harness({ status: { ...baseStatus, user: member("viewer", "account-a") }, inertHooks: true });
  const keyA = findSessionFragment(a.element()).key;
  assert.notEqual(keyA, findSessionFragment(b.element()).key);
  assert.notEqual(keyA, findSessionFragment(viewer.element()).key);
  assert.equal(a.url.hash, "#tracking/synthetic-item");
});

test("authentication UI copy is English and uses network-neutral private access wording", () => {
  const source = readFileSync(filename, "utf8");
  assert.doesNotMatch(source, /\p{Script=Han}/u);
  assert.doesNotMatch(source, /OFFICE ACCESS/);
  assert.match(source, /toLocaleString\("en-US"\)/);
  const html = harness({ status: baseStatus }).render();
  assert.match(html, /Sign in to your workspace/);
  assert.doesNotMatch(html, /PRIVATE ACCESS/);
});

test("English interface preserves user-provided display names", () => {
  const user = { ...member("admin"), display_name: "采购同事" };
  const html = harness({ status: { ...baseStatus, user } }).render();
  assert.match(html, /采购同事/);
  assert.match(html, /Administrator/);
  assert.match(html, /Manage team/);
});
