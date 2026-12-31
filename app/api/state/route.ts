import { env } from "cloudflare:workers";
import { NextResponse } from "next/server";

type RuntimeEnv = { DB?: D1Database };

async function getDatabase() {
  const database = (env as unknown as RuntimeEnv).DB;
  if (!database) throw new Error("Persistent database is unavailable.");

  await database.batch([
    database.prepare(`CREATE TABLE IF NOT EXISTS sourcing_cases (
      id TEXT PRIMARY KEY,
      query TEXT NOT NULL,
      impa_code TEXT NOT NULL DEFAULT '',
      specification TEXT NOT NULL DEFAULT '',
      quantity REAL NOT NULL DEFAULT 0,
      unit TEXT NOT NULL DEFAULT 'EA',
      due_date TEXT NOT NULL DEFAULT '',
      category TEXT NOT NULL DEFAULT 'Unclassified',
      expand_search INTEGER NOT NULL DEFAULT 0,
      status TEXT NOT NULL DEFAULT 'Open',
      created_at TEXT NOT NULL
    )`),
    database.prepare(`CREATE TABLE IF NOT EXISTS vendor_outcomes (
      id TEXT PRIMARY KEY,
      case_id TEXT,
      vendor_id TEXT NOT NULL,
      product_description TEXT NOT NULL,
      impa_code TEXT NOT NULL DEFAULT '',
      category TEXT NOT NULL DEFAULT 'Unclassified',
      result TEXT NOT NULL,
      actual_price REAL,
      currency TEXT NOT NULL DEFAULT 'USD',
      quantity REAL,
      unit TEXT NOT NULL DEFAULT 'EA',
      pack_size REAL,
      pack_unit TEXT NOT NULL DEFAULT 'EA/CS',
      lead_days INTEGER,
      notes TEXT NOT NULL DEFAULT '',
      created_at TEXT NOT NULL
    )`),
    database.prepare(`CREATE TABLE IF NOT EXISTS vendor_notes (
      vendor_id TEXT PRIMARY KEY,
      note TEXT NOT NULL DEFAULT '',
      updated_at TEXT NOT NULL
    )`),
    database.prepare("CREATE INDEX IF NOT EXISTS idx_sourcing_cases_category_created ON sourcing_cases(category, created_at)"),
    database.prepare("CREATE INDEX IF NOT EXISTS idx_sourcing_cases_impa_code ON sourcing_cases(impa_code)"),
    database.prepare("CREATE INDEX IF NOT EXISTS idx_vendor_outcomes_vendor_category ON vendor_outcomes(vendor_id, category)"),
    database.prepare("CREATE INDEX IF NOT EXISTS idx_vendor_outcomes_case_id ON vendor_outcomes(case_id)"),
    database.prepare("CREATE INDEX IF NOT EXISTS idx_vendor_outcomes_impa_code ON vendor_outcomes(impa_code)"),
  ]);
  return database;
}

function cleanString(value: unknown, max = 500) {
  return String(value ?? "").trim().slice(0, max);
}

function optionalNumber(value: unknown) {
  if (value === "" || value === null || value === undefined) return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

export async function GET() {
  try {
    const database = await getDatabase();
    const [cases, outcomes, notes] = await Promise.all([
      database.prepare("SELECT * FROM sourcing_cases ORDER BY created_at DESC LIMIT 300").all(),
      database.prepare("SELECT * FROM vendor_outcomes ORDER BY created_at DESC LIMIT 1000").all(),
      database.prepare("SELECT * FROM vendor_notes ORDER BY updated_at DESC").all(),
    ]);
    return NextResponse.json({
      cases: cases.results,
      outcomes: outcomes.results,
      notes: notes.results,
    });
  } catch (error) {
    return NextResponse.json(
      { error: error instanceof Error ? error.message : "Unable to load sourcing data." },
      { status: 500 },
    );
  }
}

export async function POST(request: Request) {
  try {
    const database = await getDatabase();
    const body = (await request.json()) as Record<string, unknown>;
    const action = cleanString(body.action, 40);
    const now = new Date().toISOString();

    if (action === "createCase") {
      const id = crypto.randomUUID();
      const query = cleanString(body.query, 240);
      if (!query && !cleanString(body.impaCode, 40)) {
        return NextResponse.json({ error: "Product description or IMPA code is required." }, { status: 400 });
      }
      await database.prepare(`INSERT INTO sourcing_cases
        (id, query, impa_code, specification, quantity, unit, due_date, category, expand_search, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Open', ?)`)
        .bind(
          id,
          query,
          cleanString(body.impaCode, 40),
          cleanString(body.specification, 500),
          optionalNumber(body.quantity) ?? 0,
          cleanString(body.unit, 16) || "EA",
          cleanString(body.dueDate, 20),
          cleanString(body.category, 40) || "Unclassified",
          body.expandSearch ? 1 : 0,
          now,
        ).run();
      return NextResponse.json({ ok: true, id });
    }

    if (action === "recordOutcome") {
      const vendorId = cleanString(body.vendorId, 120);
      const result = cleanString(body.result, 40);
      if (!vendorId || !result) {
        return NextResponse.json({ error: "Vendor and result are required." }, { status: 400 });
      }
      const id = crypto.randomUUID();
      await database.prepare(`INSERT INTO vendor_outcomes
        (id, case_id, vendor_id, product_description, impa_code, category, result, actual_price, currency,
         quantity, unit, pack_size, pack_unit, lead_days, notes, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`)
        .bind(
          id,
          cleanString(body.caseId, 120) || null,
          vendorId,
          cleanString(body.productDescription, 240),
          cleanString(body.impaCode, 40),
          cleanString(body.category, 40) || "Unclassified",
          result,
          optionalNumber(body.actualPrice),
          cleanString(body.currency, 8) || "USD",
          optionalNumber(body.quantity),
          cleanString(body.unit, 16) || "EA",
          optionalNumber(body.packSize),
          cleanString(body.packUnit, 24) || "EA/CS",
          optionalNumber(body.leadDays),
          cleanString(body.notes, 800),
          now,
        ).run();
      return NextResponse.json({ ok: true, id });
    }

    if (action === "saveNote") {
      const vendorId = cleanString(body.vendorId, 120);
      if (!vendorId) return NextResponse.json({ error: "Vendor is required." }, { status: 400 });
      await database.prepare(`INSERT INTO vendor_notes (vendor_id, note, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(vendor_id) DO UPDATE SET note = excluded.note, updated_at = excluded.updated_at`)
        .bind(vendorId, cleanString(body.note, 1000), now).run();
      return NextResponse.json({ ok: true });
    }

    return NextResponse.json({ error: "Unsupported action." }, { status: 400 });
  } catch (error) {
    return NextResponse.json(
      { error: error instanceof Error ? error.message : "Unable to save sourcing data." },
      { status: 500 },
    );
  }
}
