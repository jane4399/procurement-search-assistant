import { index, integer, real, sqliteTable, text } from "drizzle-orm/sqlite-core";

export const sourcingCases = sqliteTable(
  "sourcing_cases",
  {
    id: text("id").primaryKey(),
    query: text("query").notNull(),
    impaCode: text("impa_code").notNull().default(""),
    specification: text("specification").notNull().default(""),
    quantity: real("quantity").notNull().default(0),
    unit: text("unit").notNull().default("EA"),
    dueDate: text("due_date").notNull().default(""),
    category: text("category").notNull().default("Unclassified"),
    expandSearch: integer("expand_search", { mode: "boolean" }).notNull().default(false),
    status: text("status").notNull().default("Open"),
    createdAt: text("created_at").notNull(),
  },
  (table) => [
    index("idx_sourcing_cases_category_created").on(table.category, table.createdAt),
    index("idx_sourcing_cases_impa_code").on(table.impaCode),
  ],
);

export const vendorOutcomes = sqliteTable(
  "vendor_outcomes",
  {
    id: text("id").primaryKey(),
    caseId: text("case_id"),
    vendorId: text("vendor_id").notNull(),
    productDescription: text("product_description").notNull(),
    impaCode: text("impa_code").notNull().default(""),
    category: text("category").notNull().default("Unclassified"),
    result: text("result").notNull(),
    actualPrice: real("actual_price"),
    currency: text("currency").notNull().default("USD"),
    quantity: real("quantity"),
    unit: text("unit").notNull().default("EA"),
    packSize: real("pack_size"),
    packUnit: text("pack_unit").notNull().default("EA/CS"),
    leadDays: integer("lead_days"),
    notes: text("notes").notNull().default(""),
    createdAt: text("created_at").notNull(),
  },
  (table) => [
    index("idx_vendor_outcomes_vendor_category").on(table.vendorId, table.category),
    index("idx_vendor_outcomes_case_id").on(table.caseId),
    index("idx_vendor_outcomes_impa_code").on(table.impaCode),
  ],
);

export const vendorNotes = sqliteTable("vendor_notes", {
  vendorId: text("vendor_id").primaryKey(),
  note: text("note").notNull().default(""),
  updatedAt: text("updated_at").notNull(),
});
