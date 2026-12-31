import assert from "node:assert/strict";
import { access, readFile } from "node:fs/promises";
import test from "node:test";

const root = new URL("../", import.meta.url);

test("ships the procurement product rather than the starter preview", async () => {
  const [page, layout, packageJson] = await Promise.all([
    readFile(new URL("../app/page.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/layout.tsx", import.meta.url), "utf8"),
    readFile(new URL("../package.json", import.meta.url), "utf8"),
  ]);

  assert.match(page, /aria-label="Product search"/);
  assert.doesNotMatch(page, /Find the right supplier, faster|DAILY PROCUREMENT WORKSPACE|brand-mark/);
  assert.match(page, /Expand Search/);
  assert.match(page, /Record outcome/);
  assert.match(page, /Math\.ceil\(requested \/ pack\)/);
  assert.match(page, /Consider registering this vendor/);
  assert.match(layout, /Procure — Supplier Search Assistant/);
  assert.match(layout, /\/favicon\.svg/);
  assert.doesNotMatch(page, /SkeletonPreview|codex-preview/);
  assert.doesNotMatch(packageJson, /react-loading-skeleton/);
  await assert.rejects(access(new URL("../app/_sites-preview", import.meta.url)));
});

test("imports a traceable vendor knowledge base", async () => {
  const source = await readFile(new URL("../app/data/vendors.json", import.meta.url), "utf8");
  const vendors = JSON.parse(source);
  const registered = vendors.filter((vendor) => vendor.registered);
  const verified = vendors.filter((vendor) => vendor.researchStatus === "verified");

  assert.equal(vendors.length, 6);
  assert.equal(registered.length, 5);
  assert.ok(verified.length === 2);
  assert.ok(verified.every((vendor) => vendor.sourceUrl && vendor.sourceLabel));
  assert.ok(vendors.some((vendor) => !vendor.registered && vendor.name === "Port Supply"));
  assert.ok(vendors.some((vendor) => vendor.registered && vendor.orderCount > 250));
});

test("keeps mailbox evidence traceable and preserves availability semantics", async () => {
  const [registeredSource, discoveredSource, evidenceSource, activitySource] = await Promise.all([
    readFile(new URL("../app/data/vendors.json", import.meta.url), "utf8"),
    readFile(new URL("../app/data/email-vendors.json", import.meta.url), "utf8"),
    readFile(new URL("../app/data/email-evidence.json", import.meta.url), "utf8"),
    readFile(new URL("../app/data/mailbox-activity.json", import.meta.url), "utf8"),
  ]);
  const vendors = [...JSON.parse(registeredSource), ...JSON.parse(discoveredSource)];
  const evidence = JSON.parse(evidenceSource);
  const activity = JSON.parse(activitySource);
  const vendorIds = new Set(vendors.map((vendor) => vendor.id));

  assert.ok(evidence.length === 4);
  assert.ok(evidence.every((item) => vendorIds.has(item.vendor_id)));
  assert.ok(evidence.every((item) => item.source_kind === "Email evidence" && item.source_folder && item.source_subject));
  assert.ok(evidence.some((item) => item.result === "Out of stock" && /temporary|backorder/i.test(item.notes)));
  assert.ok(evidence.some((item) => item.result === "Doesn’t carry" && /don't stock|do not stock/i.test(item.notes)));
  assert.ok(evidence.some((item) => item.document_total > 0 && item.actual_price === null));
  assert.ok(evidence.some((item) => item.pack_unit === "M/ROLL" && item.pack_size === 30));
  assert.ok(activity.every((item) => item.note.includes("not a success count")));
});

test("persists sourcing cases, outcomes and notes with indexed tables", async () => {
  const [schema, migration, route] = await Promise.all([
    readFile(new URL("../db/schema.ts", import.meta.url), "utf8"),
    readFile(new URL("../drizzle/0000_flippant_sunfire.sql", import.meta.url), "utf8"),
    readFile(new URL("../app/api/state/route.ts", import.meta.url), "utf8"),
  ]);

  for (const table of ["sourcing_cases", "vendor_outcomes", "vendor_notes"]) {
    assert.match(schema, new RegExp(table));
    assert.match(migration, new RegExp(`CREATE TABLE .${table}.`));
  }
  assert.match(migration, /idx_vendor_outcomes_vendor_category/);
  assert.match(route, /CREATE TABLE IF NOT EXISTS vendor_outcomes/);
  assert.match(route, /ON CONFLICT\(vendor_id\) DO UPDATE/);
  assert.match(route, /PRAGMA optimize|CREATE INDEX IF NOT EXISTS/);
  await access(new URL("../public/favicon.svg", import.meta.url));
  await access(root);
});
