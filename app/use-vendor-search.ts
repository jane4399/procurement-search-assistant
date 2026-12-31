import { useEffect, useMemo, useState } from "react";
import type vendorSeed from "./data/vendors.json";

export type Vendor = (typeof vendorSeed)[number] & {
  registration?: { bought: number; spend: number | null; categories: string[] } | null;
};
export type OutcomeResult = "Bought" | "Has it / Quoted" | "Can source" | "Out of stock" | "Doesn’t carry" | "No response";

export type Outcome = {
  id: string;
  case_id: string | null;
  vendor_id: string;
  product_description: string;
  impa_code: string;
  category: string;
  result: OutcomeResult;
  actual_price: number | null;
  price_basis?: "per_pack" | "per_unit" | "unknown";
  currency: string;
  quantity: number | null;
  unit: string;
  pack_size: number | null;
  pack_unit: string;
  lead_days: number | null;
  notes: string;
  created_at: string;
  source_kind?: "Email evidence" | "User feedback";
  source_mailbox?: string;
  source_folder?: string;
  source_subject?: string;
  confidence?: "High" | "Medium";
  evidence_count?: number;
  lead_days_min?: number | null;
  document_total?: number | null;
};

export type MailboxActivity = {
  vendor_id: string;
  folder: string;
  processed_messages: number | null;
  quote_previews?: number;
  ambiguous_declines?: number;
  note: string;
};

export type SearchForm = {
  query: string;
  impaCode: string;
  specification: string;
  quantity: string;
  unit: string;
  dueDate: string;
  category: string;
  destination?: string;
};

export type RankedVendor = Vendor & {
  score: number;
  reasons: string[];
  availabilityWarning?: "Doesn’t carry" | "Out of stock" | null;
  matchFacts?: {exact: number; bought: number; quoted: number; sourced: number; category: string | null};
  relevantOutcomes: Outcome[];
  lastKnownPrice: number | null;
  lastKnownLead: number | null;
  mailboxActivity: MailboxActivity | null;
  priceEvidence?: Outcome | null;
  quote?: {packSize: number; packs: number | null; received: number | null; extra: number | null; unitPrice: number; total: number | null; currency: string} | null;
  delivery: {status: "green" | "yellow" | "red" | "unknown"; arrival_date: string | null; reason: string};
  breakdown: Record<string, number>;
  evidenceCount: number;
  staleCount: number;
};

type Filters = {
  expandSearch: boolean;
  registeredOnly: boolean;
  includeExternal: boolean;
  sortBy: "likelihood" | "price" | "lead";
};

export type SearchRequest = Omit<SearchForm, "quantity"> & Filters & {
  quantity: number;
  vesselId: string | null;
  useScheduleDate: boolean;
  excludeTriedFor?: string;
};

export type SearchResult = {
  brief?: unknown;
  vendors: RankedVendor[];
  category: string;
  elapsed_ms: number;
  effectiveDeadline?: string;
  trackedVessel?: { name: string; destination: string; status: string } | null;
};

type SearchOptions = Filters & {
  vesselId: string;
  scheduleRevision?: string;
  excludeTriedFor?: string;
  scheduleFresh?: boolean;
  outcomes: readonly Outcome[];
};

async function searchVendors(request: SearchRequest, signal: AbortSignal): Promise<SearchResult> {
  const response = await fetch("/api/v1/search", {
    method: "POST", signal, headers: { "Content-Type": "application/json" }, body: JSON.stringify(request),
  });
  const data = await response.json() as Partial<SearchResult> & { detail?: unknown };
  if (!response.ok) throw new Error(typeof data?.detail === "string" ? data.detail : "Search service unavailable");
  if (!Array.isArray(data?.vendors) || typeof data.category !== "string" || !data.category.trim() ||
      typeof data.elapsed_ms !== "number" || !Number.isFinite(data.elapsed_ms) ||
      data.vendors.some(vendor => !vendor?.id || !Number.isFinite(vendor.score))) {
    throw new Error("Incomplete search results. Please search again.");
  }
  return { brief: data.brief, vendors: data.vendors, category: data.category, elapsed_ms: data.elapsed_ms, effectiveDeadline: data.effectiveDeadline, trackedVessel: data.trackedVessel };
}

export function useVendorSearch(form: SearchForm | null, options: SearchOptions) {
  const { expandSearch, registeredOnly, includeExternal, sortBy, vesselId, excludeTriedFor, scheduleRevision, scheduleFresh, outcomes } = options;
  // Each submission has a new form identity, even when the user repeats the same search.
  // Local evidence and schedule changes invalidate the result without entering the POST body.
  const snapshot = useMemo(() => {
    const request: SearchRequest | null = form && {
      ...form, quantity: Number(form.quantity) || 0, expandSearch, registeredOnly, includeExternal,
      sortBy, excludeTriedFor, vesselId: vesselId || null, useScheduleDate: !vesselId || scheduleFresh === true,
    };
    return { request, scheduleRevision, outcomes };
  }, [form, expandSearch, registeredOnly, includeExternal, sortBy, vesselId, excludeTriedFor, scheduleRevision, scheduleFresh, outcomes]);
  const [completed, setCompleted] = useState<{
    snapshot: typeof snapshot;
    result: SearchResult | null;
    error: string;
  } | null>(null);

  useEffect(() => {
    const { request } = snapshot;
    if (!request) return;
    const controller = new AbortController();
    const timer = setTimeout(async () => {
      try {
        const result = await searchVendors(request, controller.signal);
        if (!controller.signal.aborted) setCompleted({ snapshot, result, error: "" });
      } catch (error) {
        if (!controller.signal.aborted) {
          setCompleted({ snapshot, result: null, error: error instanceof Error ? error.message : "Search failed" });
        }
      }
    }, 120);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [snapshot]);

  // Also hide stale results during the debounce and before React runs effect cleanup.
  const current = completed?.snapshot === snapshot ? completed : null;
  return {
    searchRequest: snapshot.request,
    searchResult: current?.result ?? null,
    searching: !!snapshot.request && !current,
    searchError: current?.error ?? "",
  };
}
