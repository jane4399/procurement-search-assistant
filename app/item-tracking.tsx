"use client";

import { type FormEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import "./item-tracking.css";
import { VesselWatch, WatchBadge, type Watch } from "./vessel-watch";
import { DecisionBrief } from "./decision-brief";
import { SourcingAssistant } from "./sourcing-assistant";

export type TrackingResult = "Bought" | "Has it / Quoted" | "Can source" | "Out of stock" | "Doesn’t carry" | "No response";

export type TrackingItem = {
  id: string;
  uso_number: string;
  item_number: string;
  query: string;
  impa_code: string;
  specification: string;
  quantity: number | null;
  unit: string;
  category: string;
  vessel_name: string;
  destination: string;
  due_date: string;
  created_at: string;
  updated_at: string;
  watch?: Watch;
  tried_count?: number;
  untried_count?: number;
};

export type TrackingVendor = {
  vendor_id: string;
  name: string;
  registered: boolean;
  summary: string;
  categories: string[];
  tried: boolean;
  result: TrackingResult | null;
  tried_at: string | null;
  updated_at: string;
  version: number;
  claim?: { ownerName: string; mine: boolean; expiresAt: string } | null;
  score?: number;
  reasons?: string[];
  breakdown?: Record<string, number>;
};

export type TrackingDetail = {
  watch?: Watch;
  can_edit?: boolean;
  brief?: unknown;
  item: TrackingItem;
  vendors: TrackingVendor[];
  tried_count: number;
  untried_count: number;
};

export type TrackingCreateInput = {
  usoNumber: string;
  itemNumber: string;
  query?: string;
  impaCode?: string;
  specification?: string;
  quantity?: number | null;
  unit?: string;
  category?: string;
  vesselName?: string;
  destination?: string;
  dueDate?: string;
  vesselId?: string;
  snapshotId?: string;
  candidateVendorIds?: string[];
};

type VendorOption = { id: string; name: string; registered: boolean; categories: string[]; summary: string };
type TrackingProps = {
  readOnly?: boolean;
  vendors: VendorOption[];
  selectedId: string | null;
  onSelect: (id: string | null) => void;
  onSearch: (item: TrackingItem) => void;
  onVendor: (id: string) => void;
};
type TrackingIntent = { tried: boolean; result: TrackingResult | null };
type VendorConflict = {
  itemId: string;
  intended: TrackingIntent;
  expectedVersion: number | undefined;
  current: TrackingVendor | null;
  message: string;
};

const RESULT_OPTIONS: { value: TrackingResult; label: string; tone: string }[] = [
  { value: "Has it / Quoted", label: "Has it / Quoted", tone: "available" },
  { value: "Out of stock", label: "Out of stock (temporary)", tone: "out-of-stock" },
  { value: "Doesn’t carry", label: "Doesn’t carry", tone: "does-not-carry" },
  { value: "Can source", label: "Can source", tone: "available" },
  { value: "No response", label: "No response", tone: "unknown" },
  { value: "Bought", label: "Bought", tone: "available" },
];
const PAGE_SIZE = 100;
const SCORE_LABELS: Record<string, string> = {
  base: "Base score", relevance: "Product relevance", category: "Category coverage", verifiedProfile: "Verified profile",
  registered: "Registration status", priorPurchases: "Purchase history", positiveOutcomes: "Successful purchases / quotes",
  nonCarry: "Doesn’t carry history", outOfStock: "Temporary stockout history", exactImpa: "Same-IMPA successes",
  expansion: "Expanded search", inactive: "Inactive status", noResponse: "No response", price: "Price", delivery: "Delivery timing",
};

function errorMessage(payload: unknown, fallback: string): string {
  if (!payload || typeof payload !== "object") return fallback;
  const detail = (payload as { detail?: unknown; error?: unknown }).detail ?? (payload as { error?: unknown }).error;
  if (typeof detail === "string") return detail.slice(0, 360);
  if (detail && typeof detail === "object" && "message" in detail && typeof detail.message === "string") return detail.message.slice(0, 360);
  if (Array.isArray(detail)) {
    const issues = detail.slice(0, 3).map((issue: unknown) => {
      if (!issue || typeof issue !== "object") return "Please check your entries";
      const { loc, msg } = issue as { loc?: unknown; msg?: unknown };
      const field = Array.isArray(loc) ? loc.filter((part) => typeof part === "string" && part !== "body").join(".") : "";
      return `${field ? `${field}: ` : ""}${typeof msg === "string" ? msg.slice(0, 160) : "Please check your entries"}`;
    });
    return issues.join("; ");
  }
  return fallback;
}

function hasVersion(vendor: unknown): vendor is TrackingVendor {
  if (!vendor || typeof vendor !== "object") return false;
  const row = vendor as Partial<TrackingVendor>;
  return typeof row.vendor_id === "string" && typeof row.tried === "boolean" && Number.isInteger(row.version) && (row.version ?? 0) >= 1;
}

export class TrackingHttpError extends Error {
  readonly status: number;
  readonly code: string | null;
  readonly current: TrackingVendor | null;

  constructor(status: number, payload: unknown) {
    super(errorMessage(payload, `Request failed (${status}). Please try again.`));
    this.name = "TrackingHttpError";
    this.status = status;
    const detail = payload && typeof payload === "object" ? (payload as { detail?: unknown }).detail : null;
    const structured = detail && typeof detail === "object" ? detail as { code?: unknown; current?: unknown } : null;
    this.code = typeof structured?.code === "string" ? structured.code : null;
    this.current = hasVersion(structured?.current) ? structured.current : null;
  }
}

async function trackingRequest<T>(path: string, options: RequestInit = {}): Promise<T> {
  const response = await fetch(`/api/v1/tracking${path}`, { credentials: "same-origin", cache: "no-store", ...options });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) throw new TrackingHttpError(response.status, payload);
  if (!payload || typeof payload !== "object") throw new Error("Unexpected server response. Refresh and try again.");
  return payload as T;
}

export async function createTracking(input: TrackingCreateInput): Promise<{ item: TrackingItem; created: boolean }> {
  return trackingRequest("", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(input) });
}

function messageFrom(error: unknown): string {
  return error instanceof Error ? error.message : "The request did not complete. Please try again.";
}

function itemLabel(item: TrackingItem): string {
  return item.query || (item.impa_code ? `IMPA ${item.impa_code}` : "Unnamed product");
}

function displayDate(value: string | null): string {
  if (!value) return "Not recorded";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? "Not recorded" : parsed.toLocaleString("en-US", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

function describeIntent(value: TrackingIntent): string {
  if (!value.tried) return "Not tried · No result";
  return `Tried · ${RESULT_OPTIONS.find((option) => option.value === value.result)?.label ?? "Unconfirmed"}`;
}

function replaceVendor(detail: TrackingDetail, vendor: TrackingVendor): TrackingDetail {
  const rows = detail.vendors.map((old) => old.vendor_id === vendor.vendor_id && (!hasVersion(old) || old.version <= vendor.version) ? { ...old, ...vendor } : old);
  return { ...detail, brief: undefined, vendors: rows, tried_count: rows.filter((row) => row.tried).length, untried_count: rows.filter((row) => !row.tried).length };
}

function mergeDetail(previous: TrackingDetail | null, incoming: TrackingDetail, editingVendorIds: Set<string>): TrackingDetail {
  if (!previous || previous.item.id !== incoming.item.id) return incoming;
  // Generations reject old requests; version comparison is a second boundary
  // against a stale replica/snapshot rolling back a confirmed row mutation.
  const known = new Map(previous.vendors.map((vendor) => [vendor.vendor_id, vendor]));
  const rows = incoming.vendors.map((vendor) => {
    const local = known.get(vendor.vendor_id);
    if (local && editingVendorIds.has(vendor.vendor_id) && !vendor.claim && !local.claim) return local;
    return local && hasVersion(local) && (!hasVersion(vendor) || local.version > vendor.version) ? local : vendor;
  });
  return { ...incoming, brief: rows.some((row, i) => row !== incoming.vendors[i]) ? undefined : incoming.brief, vendors: rows, tried_count: rows.filter((row) => row.tried).length, untried_count: rows.filter((row) => !row.tried).length };
}

function HoldTime({expiresAt}: {expiresAt: string}) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 5_000);
    return () => clearInterval(timer);
  }, []);
  const seconds = Math.ceil((Date.parse(expiresAt) - now) / 1000);
  return <time dateTime={expiresAt} title={displayDate(expiresAt)}>
    {seconds > 0 ? (seconds < 60 ? "<1 min left" : `${Math.ceil(seconds / 60)} min left`) : "Check latest status"}
  </time>;
}

export function ItemTracking({ vendors, selectedId, onSelect, onSearch, onVendor, readOnly = false }: TrackingProps) {
  const [items, setItems] = useState<TrackingItem[]>([]);
  const [total, setTotal] = useState(0);
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(0);
  const [reviewOnly, setReviewOnly] = useState(false);
  const [reviewCount, setReviewCount] = useState<number | null>(null);
  const [listRevision, setListRevision] = useState(0);
  const [listLoading, setListLoading] = useState(true);
  const [listError, setListError] = useState("");
  const [detail, setDetail] = useState<TrackingDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState("");
  const [showCreate, setShowCreate] = useState(false);
  const [createBusy, setCreateBusy] = useState(false);
  const [createError, setCreateError] = useState("");
  const [notice, setNotice] = useState("");
  const [vendorQuery, setVendorQuery] = useState("");
  const [vendorChoice, setVendorChoice] = useState("");
  const [busyVendors, setBusyVendors] = useState<Set<string>>(new Set());
  const [mutationError, setMutationError] = useState("");
  const [conflicts, setConflicts] = useState<Record<string, VendorConflict>>({});
  const [lastListSync, setLastListSync] = useState<string | null>(null);
  const [lastDetailSync, setLastDetailSync] = useState<string | null>(null);
  const [visible, setVisible] = useState(true);
  const [draft, setDraft] = useState({ usoNumber: "", itemNumber: "", query: "", impaCode: "", vesselName: "", quantity: "1", unit: "EA" });

  const selectedRef = useRef(selectedId);
  const mounted = useRef(true);
  const detailRequest = useRef<AbortController | null>(null);
  const listRequest = useRef<AbortController | null>(null);
  const detailGeneration = useRef(0);
  const listGeneration = useRef(0);
  const listContext = useRef({ search, page, reviewOnly });
  const mutationLocks = useRef(new Set<string>());
  const createLock = useRef(false);
  const editBases = useRef(new Map<string, number>());
  const invalidateDetail = useCallback(() => {
    detailRequest.current?.abort(); detailRequest.current = null; ++detailGeneration.current;
  }, []);
  const invalidateList = useCallback(() => {
    listRequest.current?.abort(); listRequest.current = null; ++listGeneration.current;
  }, []);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; invalidateDetail(); invalidateList(); };
  }, [invalidateDetail, invalidateList]);

  useEffect(() => { listContext.current = { search, page, reviewOnly }; }, [search, page, reviewOnly]);

  const loadList = useCallback(async (silent = false) => {
    if (document.visibilityState !== "visible" || mutationLocks.current.size > 0) return;
    if (silent && listRequest.current) return;
    listRequest.current?.abort();
    const generation = ++listGeneration.current;
    const queryContext = listContext.current;
    const controller = new AbortController();
    listRequest.current = controller;
    if (!silent) setListLoading(true);
    try {
      const data = await trackingRequest<{ items: TrackingItem[]; total: number; review_count: number }>(`?reviewOnly=${queryContext.reviewOnly}&q=${encodeURIComponent(queryContext.search.trim())}&limit=${PAGE_SIZE}&offset=${queryContext.page * PAGE_SIZE}`, { signal: controller.signal });
      if (!controller.signal.aborted && mounted.current && listGeneration.current === generation) {
        setReviewCount(data.review_count);
        if (queryContext.page && queryContext.page * PAGE_SIZE >= data.total) setPage(0);
        setItems(data.items); setTotal(data.total); setListError(""); setLastListSync(new Date().toISOString());
      }
    } catch (error) {
      if (!controller.signal.aborted && mounted.current && listGeneration.current === generation) setListError(messageFrom(error));
    } finally {
      if (listRequest.current === controller) listRequest.current = null;
      if (mounted.current && listGeneration.current === generation) setListLoading(false);
    }
  }, []);

  useEffect(() => {
    const timeout = setTimeout(() => void loadList(), search ? 220 : 0);
    return () => { clearTimeout(timeout); invalidateList(); };
  }, [search, page, reviewOnly, loadList, listRevision, invalidateList]);

  const loadDetail = useCallback(async (id: string, silent = false) => {
    if (document.visibilityState !== "visible" || [...mutationLocks.current].some((key) => key.startsWith(`${id}:`))) return;
    if (silent && detailRequest.current) return;
    detailRequest.current?.abort();
    const generation = ++detailGeneration.current;
    const controller = new AbortController();
    detailRequest.current = controller;
    if (!silent) setDetailLoading(true);
    try {
      const data = await trackingRequest<TrackingDetail>(`/${encodeURIComponent(id)}`, { signal: controller.signal });
      if (!controller.signal.aborted && mounted.current && selectedRef.current === id && detailGeneration.current === generation) {
        const editingVendorIds = new Set(data.vendors.filter((vendor) => editBases.current.has(`${id}:${vendor.vendor_id}`)).map((vendor) => vendor.vendor_id));
        setDetail((previous) => mergeDetail(previous, data, editingVendorIds));
        setDetailError("");
        setLastDetailSync(new Date().toISOString());
        // A poll may advance the server side of a conflict, never the user's
        // pending intention and never submit it. Retry uses the displayed row.
        setConflicts((previous) => {
          let updated = previous;
          for (const vendor of data.vendors) {
            const key = `${id}:${vendor.vendor_id}`;
            const conflict = previous[key];
            if (conflict && hasVersion(vendor) && (!conflict.current || vendor.version >= conflict.current.version)) {
              if (updated === previous) updated = { ...previous };
              updated[key] = { ...conflict, current: vendor };
            }
          }
          return updated;
        });
      }
    } catch (error) {
      if (!controller.signal.aborted && mounted.current && selectedRef.current === id && detailGeneration.current === generation) setDetailError(messageFrom(error));
    } finally {
      if (detailRequest.current === controller) detailRequest.current = null;
      if (mounted.current && selectedRef.current === id && detailGeneration.current === generation) setDetailLoading(false);
    }
  }, []);

  useEffect(() => {
    selectedRef.current = selectedId;
    invalidateDetail();
    editBases.current.clear();
    // Deferring the external fetch/reset avoids a synchronous effect render;
    // the item-id render guard never displays the previous item's detail.
    const timeout = setTimeout(() => {
      setDetail(null);
      setDetailError("");
      setLastDetailSync(null);
      setMutationError("");
      setVendorChoice("");
      setVendorQuery("");
      if (selectedId) void loadDetail(selectedId);
      else { invalidateDetail(); setDetailLoading(false); }
    }, 0);
    return () => { clearTimeout(timeout); invalidateDetail(); };
  }, [selectedId, loadDetail, invalidateDetail]);

  useEffect(() => {
    let interval: ReturnType<typeof setInterval> | undefined;
    const refresh = () => {
      if (document.visibilityState !== "visible") return;
      void loadList(true);
      if (selectedRef.current) void loadDetail(selectedRef.current, true);
    };
    const visibilityChanged = () => {
      const isVisible = document.visibilityState === "visible";
      setVisible(isVisible);
      if (interval) clearInterval(interval);
      interval = undefined;
      if (isVisible) { refresh(); interval = setInterval(refresh, 15_000); }
      else {
        invalidateList(); invalidateDetail();
        setListLoading(false); setDetailLoading(false);
      }
    };
    const timeout = setTimeout(visibilityChanged, 0);
    document.addEventListener("visibilitychange", visibilityChanged);
    window.addEventListener("focus", refresh);
    return () => { clearTimeout(timeout); if (interval) clearInterval(interval); document.removeEventListener("visibilitychange", visibilityChanged); window.removeEventListener("focus", refresh); };
  }, [loadList, loadDetail, invalidateList, invalidateDetail]);

  const candidateIds = useMemo(() => new Set(detail?.vendors.map((vendor) => vendor.vendor_id) ?? []), [detail]);
  const availableVendors = useMemo(() => {
    const query = vendorQuery.trim().toLocaleLowerCase();
    return vendors.filter((vendor) => !candidateIds.has(vendor.id) && (!query || `${vendor.name} ${vendor.summary} ${vendor.categories.join(" ")}`.toLocaleLowerCase().includes(query)))
      .sort((a, b) => a.name.localeCompare(b.name));
  }, [vendors, candidateIds, vendorQuery]);
  const tried = detail?.vendors.filter((vendor) => vendor.tried) ?? [];
  const untried = detail?.vendors.filter((vendor) => !vendor.tried) ?? [];
  const stale = Boolean(listError || (selectedId && detailError));
  const lastSync = selectedId ? lastDetailSync : lastListSync;
  const activeConflicts = Object.values(conflicts).filter((conflict) => conflict.itemId === selectedId).length;
  const canEdit = !readOnly && detail?.can_edit !== false;

  async function submitCreate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (readOnly || createLock.current) return;
    if (!draft.usoNumber.trim() || !draft.itemNumber.trim() || (!draft.query.trim() && !draft.impaCode.trim())) {
      setCreateError("Enter a USO number, item number, and either a product description or IMPA code.");
      return;
    }
    const quantity = Number(draft.quantity);
    if (!Number.isFinite(quantity) || quantity <= 0) { setCreateError("Quantity must be greater than 0."); return; }
    createLock.current = true;
    setCreateBusy(true);
    setCreateError("");
    try {
      const result = await createTracking({ ...draft, quantity, usoNumber: draft.usoNumber.trim(), itemNumber: draft.itemNumber.trim(), query: draft.query.trim(), impaCode: draft.impaCode.trim(), vesselName: draft.vesselName.trim(), unit: draft.unit.trim() || "EA" });
      if (!mounted.current) return;
      setNotice(result.created ? "Item added." : "Already tracked. Existing item opened without changes.");
      setShowCreate(false);
      setSearch("");
      setPage(0);
      setListRevision((revision) => revision + 1);
      if (selectedRef.current === result.item.id) void loadDetail(result.item.id);
      onSelect(result.item.id);
    } catch (error) {
      if (mounted.current) setCreateError(messageFrom(error));
    } finally {
      createLock.current = false;
      if (mounted.current) setCreateBusy(false);
    }
  }

  async function coordinate(change: {vendor: TrackingVendor} | {vesselId: string; snapshotId: string; expectedVersion: number}) {
    const itemId = selectedId;
    if (!itemId || detail?.item.id !== itemId || !canEdit || detailError) return;
    const vendor = "vendor" in change ? change.vendor : null;
    const key = vendor ? `${itemId}:${vendor.vendor_id}` : `${itemId}::schedule`;
    if (mutationLocks.current.has(key)) return;
    const path = vendor ? `vendors/${encodeURIComponent(vendor.vendor_id)}/claim` : "vessel";
    const body = vendor ? { claim: !vendor.claim, expectedVersion: vendor.version } : change;
    mutationLocks.current.add(key);
    setBusyVendors(new Set(mutationLocks.current));
    setMutationError(""); setNotice("");
    invalidateDetail(); invalidateList();
    setDetailLoading(false); setListLoading(false);
    try {
      const saved = await trackingRequest<{ vendor?: TrackingVendor; item?: TrackingItem }>(
        `/${encodeURIComponent(itemId)}/${path}`,
        {method: "PUT", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)}
      );
      if (!mounted.current || selectedRef.current !== itemId) return;
      if (vendor) {
        const current = saved.vendor;
        if (!hasVersion(current) || current.vendor_id !== vendor.vendor_id || (!vendor.claim && !current.claim?.mine))
          throw new Error("Claim not confirmed. Sync before calling.");
        setDetail(prev => prev?.item.id === itemId ? replaceVendor(prev, current) : prev);
        setNotice(vendor.claim ? `Released ${vendor.name}.` : `Claimed ${vendor.name} for 15 minutes.`);
      } else if (saved.item?.id === itemId) {
        setNotice(`Vessel confirmed. Item cutoff: ${saved.item.due_date}.`);
      } else throw new Error("Schedule confirmation not received. Sync to check the saved cutoff.");
    } catch (error) {
      if (mounted.current && selectedRef.current === itemId)
        setMutationError(error instanceof TrackingHttpError && error.status === 409
          ? (vendor ? "This contact changed. Check who holds it before calling." : "The item or schedule changed. Check the latest row and date before confirming again.")
          : messageFrom(error));
    } finally {
      mutationLocks.current.delete(key);
      if (mounted.current) {
        setBusyVendors(new Set(mutationLocks.current));
        void loadList(true);
        if (selectedRef.current) void loadDetail(selectedRef.current, true);
      }
    }
  }

  async function updateVendor(vendorId: string, hasTried: boolean, result: TrackingResult | null, isAdding = false, expectedVersion?: number) {
    const itemId = selectedId;
    const mutationKey = `${itemId}:${vendorId}`;
    if (!itemId || detail?.item.id !== itemId || !canEdit || detailError || mutationLocks.current.has(mutationKey)) return;
    const intended = { tried: hasTried, result: hasTried ? result : null };
    if (!isAdding && (!Number.isInteger(expectedVersion) || (expectedVersion ?? 0) < 1)) {
      setConflicts((previous) => ({ ...previous, [mutationKey]: { itemId, intended, expectedVersion, current: null, message: "Version missing. No update sent." } }));
      return;
    }
    mutationLocks.current.add(mutationKey);
    setBusyVendors(new Set(mutationLocks.current));
    setMutationError("");
    // Never allow a GET begun before this write to paint over its response.
    invalidateDetail(); invalidateList();
    setDetailLoading(false); setListLoading(false);
    try {
      const saved = await trackingRequest<{ vendor?: TrackingVendor; added?: number }>(isAdding ? `/${encodeURIComponent(itemId)}/candidates` : `/${encodeURIComponent(itemId)}/vendors/${encodeURIComponent(vendorId)}`, {
        method: isAdding ? "POST" : "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(isAdding ? { vendorIds: [vendorId] } : { ...intended, expectedVersion }),
      });
      if (!mounted.current) return;
      if (!isAdding && (!hasVersion(saved.vendor) || saved.vendor.vendor_id !== vendorId)) throw new Error("Sync to check whether the change was saved.");
      setConflicts((previous) => { const remaining = { ...previous }; delete remaining[mutationKey]; return remaining; });
      if (selectedRef.current === itemId) {
        invalidateDetail();
        if (isAdding) { setVendorChoice(""); setVendorQuery(""); }
        if (saved.vendor) {
          const confirmedVendor = saved.vendor;
          setDetail((current) => current?.item.id === itemId ? replaceVendor(current, confirmedVendor) : current);
          setLastDetailSync(new Date().toISOString());
        }
        setNotice(isAdding ? saved.added === 0 ? "Vendor already added. Status unchanged." : "Vendor added." : hasTried ? "Contact saved." : "Result cleared. Moved to Not tried.");
      }
    } catch (error) {
      if (!mounted.current) return;
      if (!isAdding && error instanceof TrackingHttpError && (error.status === 409 || error.status === 428)) {
        const current = error.current?.vendor_id === vendorId ? error.current : null;
        setConflicts((previous) => ({ ...previous, [mutationKey]: { itemId, intended, expectedVersion, current, message: error.status === 428 ? "A current version is required." : "Another user updated this vendor." } }));
        if (selectedRef.current === itemId && current) setDetail((previous) => previous?.item.id === itemId ? replaceVendor(previous, current) : previous);
      } else if (selectedRef.current === itemId) setMutationError(messageFrom(error));
    } finally {
      mutationLocks.current.delete(mutationKey);
      if (mounted.current) {
        setBusyVendors(new Set(mutationLocks.current));
        void loadList(true);
        if (selectedRef.current) void loadDetail(selectedRef.current, true);
      }
    }
  }

  function adoptLatest(key: string, conflict: VendorConflict) {
    if (!conflict.current) { if (selectedId) void loadDetail(selectedId); return; }
    const current = conflict.current;
    setDetail((previous) => previous?.item.id === conflict.itemId ? replaceVendor(previous, current) : previous);
    setConflicts((previous) => { const remaining = { ...previous }; delete remaining[key]; return remaining; });
    setNotice("Unsaved change discarded. Latest result kept.");
  }

  function beginVendorEdit(key: string, version: number) {
    if (!editBases.current.has(key)) editBases.current.set(key, version);
  }

  function endVendorEdit(key: string) {
    editBases.current.delete(key);
  }

  function renderVendor(vendor: TrackingVendor, index: number) {
    const result = RESULT_OPTIONS.find((option) => option.value === vendor.result);
    const key = `${selectedId}:${vendor.vendor_id}`;
    const isBusy = busyVendors.has(key);
    const conflict = conflicts[key];
    const validVersion = hasVersion(vendor);
    const heldByOther = vendor.claim?.mine === false;
    const locked = isBusy || !validVersion || heldByOther || !canEdit || !!detailError;
    const score = typeof vendor.score === "number" && Number.isFinite(vendor.score) ? vendor.score : null;
    const contributions = Object.entries(vendor.breakdown ?? {}).filter(([, value]) => Number.isFinite(value) && value !== 0);
    const scoreLabel = <span className="tracking-score" aria-label={`${vendor.name} recommendation score ${score === null ? "Not scored yet" : `${score.toFixed(2)} / 100`}`}>
      {score === null ? "Unscored" : <>Score <strong>{score.toFixed(2)}</strong> / 100</>}
    </span>;
    return <article className="tracking-vendor" key={vendor.vendor_id} aria-busy={isBusy}>
      <div className="tracking-vendor-top">
        <h4><span className="tracking-rank">#{index + 1}</span> <button type="button" className="vendor-name-link" onClick={() => onVendor(vendor.vendor_id)} aria-label={`Open ${vendor.name} profile`}>{vendor.name}</button></h4>
        {canEdit && <label className="tracking-check">
          <input type="checkbox" checked={vendor.tried} disabled={locked || !!conflict} onFocus={() => beginVendorEdit(key, vendor.version)} onBlur={() => endVendorEdit(key)} onChange={(event) => {
            const checked = event.target.checked;
            if (!checked && vendor.result && !window.confirm(`Clear “${result?.label ?? vendor.result}” for this item and move ${vendor.name} back to Not tried?`)) return;
            const basis = editBases.current.get(key) ?? vendor.version;
            endVendorEdit(key);
            void updateVendor(vendor.vendor_id, checked, checked ? vendor.result : null, false, basis);
          }} aria-label={`${vendor.name} Tried`} />
          <span>Tried</span>
        </label>}
      </div>
      <div className="tracking-score-row">
        <span className={`type-pill ${vendor.registered ? "registered" : "external"}`}>{vendor.registered ? "Registered" : "External"}</span>
        {(vendor.reasons?.length || contributions.length) ? <details className="tracking-score-details">
          <summary aria-label={`${vendor.name} score explanation: ${score === null ? "Unscored" : score.toFixed(2) + " / 100"}`}>{scoreLabel}</summary>
          {!!vendor.reasons?.length && <ul>{vendor.reasons.map((reason, reasonIndex) => <li key={`${reasonIndex}-${reason}`}>{reason}</li>)}</ul>}
          {contributions.length > 0 && <dl>{contributions.map(([key, value]) => <div key={key}><dt>{SCORE_LABELS[key] ?? key}</dt><dd>{value > 0 ? "+" : ""}{value.toFixed(2)}</dd></div>)}</dl>}
        </details> : scoreLabel}
      </div>
      {!vendor.tried && (vendor.claim || (canEdit && detail?.can_edit)) &&
        <div className={`contact-hold ${heldByOther ? "held" : vendor.claim ? "mine" : ""}`}>
          {vendor.claim && <span>
            <strong>{vendor.claim.mine ? "Claimed by you" : `Claimed by ${vendor.claim.ownerName}`}</strong>
            <HoldTime expiresAt={vendor.claim.expiresAt} />
          </span>}
          {canEdit && !heldByOther && <button type="button" className="secondary-button" disabled={locked || !!conflict}
            aria-label={`${vendor.claim ? "Release" : "Claim contact for 15 minutes"} · ${vendor.name}`}
            onClick={() => void coordinate({vendor})}>{vendor.claim ? "Release" : "Claim contact · 15 min"}</button>}
        </div>}
      {canEdit ? <label className="field tracking-result-select">
        <span>Contact result {vendor.tried && <time dateTime={vendor.tried_at ?? undefined}>{displayDate(vendor.tried_at)}</time>}</span>
        <select data-result={result?.tone} value={vendor.result ?? ""} disabled={locked || !!conflict} onFocus={() => beginVendorEdit(key, vendor.version)} onBlur={() => endVendorEdit(key)} onChange={(event) => {
          const basis = editBases.current.get(key) ?? vendor.version;
          endVendorEdit(key);
          void updateVendor(vendor.vendor_id, true, (event.target.value || null) as TrackingResult | null, false, basis);
        }} aria-label={`${vendor.name} contact result for this item`}>
          <option value="">{vendor.tried ? "Unconfirmed" : "Select result"}</option>
          {RESULT_OPTIONS.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
        </select>
      </label> : vendor.tried && <div className="tracking-result-readonly">
        <strong>{result?.label ?? "Unconfirmed"}</strong>
        <time dateTime={vendor.tried_at ?? undefined}>{displayDate(vendor.tried_at)}</time>
      </div>}
      {isBusy && !conflict && <p className="tracking-loading" role="status">Saving…</p>}
      {canEdit && !validVersion && !conflict && <p className="tracking-error" role="alert">Sync to enable editing.</p>}
      {conflict && <div className="tracking-conflict" role="alert" aria-label={`${vendor.name} update conflict`}>
        <strong>Conflict · Your change wasn’t saved</strong>
        <p>{conflict.message}</p>
        <dl>
          <div><dt>Latest {conflict.current && `v${conflict.current.version}`}</dt><dd>{conflict.current ? describeIntent(conflict.current) : "Not loaded"}</dd></div>
          <div><dt>Your change{conflict.expectedVersion ? ` (from v${conflict.expectedVersion})` : ""}</dt><dd>{describeIntent(conflict.intended)}</dd></div>
        </dl>
        <div className="tracking-conflict-actions">
          <button type="button" className="secondary-button" disabled={isBusy} onClick={() => adoptLatest(key, conflict)} aria-label={`${vendor.name} ${conflict.current ? "discard my change and keep latest" : "load latest state"}`}>{conflict.current ? "Discard my change" : "Load latest"}</button>
          {canEdit && <button type="button" className="primary-button" disabled={locked || !conflict.current || conflict.current.claim?.mine === false} onClick={() => { if (conflict.current) void updateVendor(vendor.vendor_id, conflict.intended.tried, conflict.intended.result, false, conflict.current.version); }} aria-label={`${vendor.name} resubmit using the displayed version`}>{isBusy ? "Submitting…" : `Resubmit my change${conflict.current ? " on v" + conflict.current.version : ""}`}</button>}
        </div>
      </div>}
    </article>;
  }

  return <section className="panel-section item-tracking" aria-label="Tracking">
    <div className="tracking-toolbar">
      <label className="field tracking-search">
        <input type="search" aria-label="Find tracked items" placeholder="USO, item, product or vessel" maxLength={200} value={search} onChange={(event) => { setSearch(event.target.value); setPage(0); }} />
      </label>
      <label className="watch-filter">
        <input type="checkbox" checked={reviewOnly} onChange={event => { setReviewOnly(event.target.checked); setPage(0); }} />
        Schedule review <span>{reviewCount ?? "–"}</span>
      </label>
      <div className="tracking-sync-bar">
        <span className={stale ? "is-stale" : undefined} role="status">
          {!visible ? "Sync paused" : stale ? "Sync failed · Data may be stale" : lastSync ? (
            <time dateTime={lastSync} title={displayDate(lastSync)}>Synced {new Date(lastSync).toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" })}</time>
          ) : "Syncing…"}
          {activeConflicts > 0 && <strong> · {activeConflicts} conflict{activeConflicts === 1 ? "" : "s"}</strong>}
        </span>
        <button type="button" className="secondary-button" disabled={!visible || busyVendors.size > 0 || listLoading || detailLoading} onClick={() => { void loadList(); if (selectedId) void loadDetail(selectedId); }}>
          <svg aria-hidden="true" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
            <path d="M3 11a9 9 0 0 1 16-4l2 3m0-6v6h-6M21 13a9 9 0 0 1-16 4l-2-3m0 6v-6h6" />
          </svg>
          Sync
        </button>
      </div>
      {!readOnly && <button type="button" className="primary-button" onClick={() => { setShowCreate(!showCreate); setCreateError(""); }} aria-expanded={showCreate} aria-controls="tracking-create-form" disabled={createBusy}>{showCreate ? "Close form" : "+ Track item"}</button>}
    </div>

    {notice && <div className="tracking-notice" role="status"><span>{notice}</span><button type="button" aria-label="Dismiss notification" onClick={() => setNotice("")}>×</button></div>}

    {!readOnly && showCreate && <form id="tracking-create-form" className="tracking-create" aria-label="Track item" onSubmit={submitCreate} aria-busy={createBusy}>
      <div className="tracking-create-grid">
        <label className="field"><span>USO number *</span><input required maxLength={80} autoComplete="off" value={draft.usoNumber} disabled={createBusy} onChange={(event) => setDraft({ ...draft, usoNumber: event.target.value })} /></label>
        <label className="field"><span>Item number *</span><input required maxLength={80} autoComplete="off" value={draft.itemNumber} disabled={createBusy} onChange={(event) => setDraft({ ...draft, itemNumber: event.target.value })} /></label>
        <label className="field tracking-product-field"><span>Product description</span><input maxLength={240} value={draft.query} disabled={createBusy} onChange={(event) => setDraft({ ...draft, query: event.target.value })} /></label>
        <label className="field"><span>IMPA code</span><input maxLength={40} value={draft.impaCode} disabled={createBusy} onChange={(event) => setDraft({ ...draft, impaCode: event.target.value })} /></label>
        <label className="field"><span>Vessel name</span><input maxLength={160} value={draft.vesselName} disabled={createBusy} onChange={(event) => setDraft({ ...draft, vesselName: event.target.value })} /></label>
        <label className="field"><span>Quantity *</span><input required type="number" min="0.000001" step="any" value={draft.quantity} disabled={createBusy} onChange={(event) => setDraft({ ...draft, quantity: event.target.value })} /></label>
        <label className="field"><span>Unit</span><input maxLength={16} value={draft.unit} disabled={createBusy} onChange={(event) => setDraft({ ...draft, unit: event.target.value })} /></label>
      </div>
      {createError && <p className="tracking-error" role="alert">{createError}</p>}
      <div className="tracking-form-actions"><button type="button" className="secondary-button" disabled={createBusy} onClick={() => setShowCreate(false)}>Cancel</button><button className="primary-button" disabled={createBusy}>{createBusy ? "Saving…" : "Save item"}</button></div>
    </form>}

    <div className={`tracking-workspace ${selectedId ? "has-detail" : ""}`}>
      <aside className="tracking-list-pane" aria-label="Tracked items">
        {(listLoading || total > 0) && <div className="tracking-list-heading" role="status">{listLoading ? "Loading items…" : `${total} item${total === 1 ? "" : "s"}`}</div>}
        {listError && <p className="tracking-error" role="alert">Item list: {listError}</p>}
        <div className="tracking-item-list" aria-busy={listLoading}>
          {items.map((item) => <button type="button" key={item.id} className={`tracking-item-button ${selectedId === item.id ? "is-selected" : ""}`} onClick={() => onSelect(item.id)} aria-pressed={selectedId === item.id}>
            <span className="tracking-item-key"><strong>{item.uso_number}</strong><span>Item {item.item_number}</span></span>
            <span className="tracking-item-product">{itemLabel(item)}</span>
            <span className="tracking-item-vessel">{item.vessel_name || "—"} <WatchBadge watch={item.watch} /></span>
            <span className="tracking-item-counts"><span>{item.tried_count ?? 0} Tried</span><span>{item.untried_count ?? 0} Not tried</span></span>
          </button>)}
          {!listLoading && !listError && items.length === 0 && <div className="tracking-small-empty" role="status">{reviewOnly ? "No schedule alerts" : search ? "No matching items" : "No tracked items"}</div>}
        </div>
        {total > PAGE_SIZE && <nav className="tracking-list-pagination" aria-label="Tracked item pages"><button type="button" className="secondary-button" disabled={listLoading || page === 0} onClick={() => setPage((current) => current - 1)}>Previous</button><span>{page + 1} / {Math.ceil(total / PAGE_SIZE)}</span><button type="button" className="secondary-button" disabled={listLoading || (page + 1) * PAGE_SIZE >= total} onClick={() => setPage((current) => current + 1)}>Next</button></nav>}
      </aside>

      {selectedId && <div className="tracking-detail-pane" data-read-only={!canEdit} aria-busy={detailLoading}>
        <button type="button" className="tracking-close" onClick={() => onSelect(null)} aria-label="Close item details">×</button>
        {detailLoading && !detail && <p className="tracking-loading" role="status">Loading item…</p>}
        {detailError && <div className="tracking-error" role="alert"><p>Item sync failed: {detailError}</p><button type="button" className="secondary-button" disabled={detailLoading} onClick={() => void loadDetail(selectedId)}>Try again</button></div>}
        {detail && selectedId === detail.item.id && <>
          <div className="tracking-detail-heading"><div><p>{detail.item.uso_number} · Item {detail.item.item_number}</p><h2>{itemLabel(detail.item)}</h2></div><button type="button" className="secondary-button" onClick={() => onSearch({...detail.item, watch: detail.watch})}>Search vendors</button></div>
          <dl className="tracking-item-meta">
            {detail.item.vessel_name && <div><dt>Vessel</dt><dd>{detail.item.vessel_name}</dd></div>}
            <div><dt>Quantity</dt><dd>{detail.item.quantity ?? "Unknown"} {detail.item.unit}</dd></div>
            {detail.item.query && detail.item.impa_code && <div><dt>IMPA</dt><dd>{detail.item.impa_code}</dd></div>}
            {detail.item.destination && <div><dt>Destination</dt><dd>{detail.item.destination}</dd></div>}
            {detail.item.due_date && <div><dt>{detail.watch?.confirmed && detail.watch.status !== "current" ? "Last saved cutoff" : "Required by"}</dt><dd>{detail.item.due_date}</dd></div>}
          </dl>
          {detail.item.specification && <p className="tracking-spec"><strong>Specification: </strong>{detail.item.specification}</p>}
          {detail.watch && <VesselWatch
            key={JSON.stringify([detail.item.id, detail.watch.version, detail.watch.status, detail.watch.candidates[0]?.snapshot_id])}
            watch={detail.watch} dueDate={detail.item.due_date}
            disabled={!!detailError || !canEdit || busyVendors.has(`${selectedId}::schedule`)}
            onConfirm={choice => void coordinate(choice)} />}
          {!detailError && !busyVendors.size && <DecisionBrief key={detail.item.id} data={detail.brief} onVendor={onVendor} tracked schedulePending={detail.watch?.status === "changed"} />}
          {canEdit && <details className="tracking-add-disclosure">
          <summary>Add vendor</summary>
          <form className="tracking-add-vendor" onSubmit={(event) => { event.preventDefault(); if (vendorChoice) void updateVendor(vendorChoice, false, null, true); }}>
            <label className="field"><input type="search" aria-label="Filter vendors" placeholder="Vendor name or category" value={vendorQuery} maxLength={200} onChange={(event) => { setVendorQuery(event.target.value); setVendorChoice(""); }} /></label>
            <label className="field"><select aria-label="Select vendor" required value={vendorChoice} onChange={(event) => setVendorChoice(event.target.value)}><option value="">{availableVendors.length ? `Select vendor (${availableVendors.length > 150 ? "150 of " : ""}${availableVendors.length})` : "No matching vendors"}</option>{availableVendors.slice(0, 150).map((vendor) => <option key={vendor.id} value={vendor.id}>{vendor.name}{vendor.registered ? "" : " · External"}</option>)}</select></label>
            <button type="submit" className="secondary-button" disabled={!!detailError || !vendorChoice || busyVendors.has(`${selectedId}:${vendorChoice}`)}>{busyVendors.has(`${selectedId}:${vendorChoice}`) && vendorChoice ? "Adding…" : "Add"}</button>
          </form>
          </details>}
          {mutationError && <p className="tracking-error" role="alert">Update unconfirmed: {mutationError}</p>}
          {detailLoading && <p className="tracking-loading" role="status">Syncing item…</p>}
          <SourcingAssistant key={JSON.stringify([detail.item.id, detail.watch?.version, detail.watch?.status, detail.vendors.map(v => [v.vendor_id, v.version, v.claim?.mine])])} trackingId={detail.item.id} onVendor={onVendor} />
          <div className="tracking-vendor-columns">
            <section className="tracking-vendor-group" aria-labelledby="tracking-untried-heading">
              <h3 id="tracking-untried-heading">Not tried <span>{untried.length}</span></h3>
              {untried.length ? <div className="tracking-vendor-cards">{untried.map(renderVendor)}</div> :
                <div className="tracking-small-empty">{tried.length ? "All vendors contacted" : "No candidates"}</div>}
            </section>
            <section className="tracking-vendor-group" aria-labelledby="tracking-tried-heading">
              <h3 id="tracking-tried-heading">Tried <span>{tried.length}</span></h3>
              {tried.length ? <div className="tracking-vendor-cards">{tried.map(renderVendor)}</div> :
                <div className="tracking-small-empty">No contacts recorded</div>}
            </section>
          </div>
        </>}
      </div>}
    </div>
  </section>;
}
