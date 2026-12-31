"use client";

import { FormEvent, useContext, useEffect, useMemo, useRef, useState } from "react";
import { WorkspaceAccount } from "./auth-gate";
import {
  useVendorSearch, type MailboxActivity, type Outcome, type OutcomeResult, type RankedVendor,
  type SearchForm, type SearchRequest, type Vendor,
} from "./use-vendor-search";
import { VesselSchedule, type Vessel, type ScheduleState } from "./vessel-schedule";
import { ItemTracking, createTracking, type TrackingItem, type TrackingCreateInput } from "./item-tracking";
import { VendorNotesEditor } from "./vendor-notes";
import { DecisionBrief } from "./decision-brief";
import { SourcingAssistant } from "./sourcing-assistant";
import { FollowUps } from "./follow-ups";
import { EmailSync } from "./email-sync";

import { Workspace, initialTab, Icon, type Tab } from "./workspace";

type SourcingCase = {
  id: string;
  query: string;
  impa_code: string;
  specification: string;
  quantity: number;
  unit: string;
  due_date: string;
  category: string;
  expand_search: number;
  status: string;
  created_at: string;
};

type VendorNote = { vendor_id: string; note: string; updated_at: string };

const CATEGORIES = ["Galley", "Cleaning", "Deck", "Safety", "Hardware", "Electrical", "Plumbing", "Provisions", "Medical", "Chemicals", "Steel"];
const SUCCESS_RESULTS: OutcomeResult[] = ["Bought", "Has it / Quoted", "Can source"];
const RESULT_OPTIONS: OutcomeResult[] = ["Bought", "Has it / Quoted", "Can source", "Out of stock", "Doesn’t carry", "No response"];

function money(value: number | null | undefined, currency = "USD") {
  if (value === null || value === undefined || !Number.isFinite(value)) return "Unknown";
  if (!currency || !/^[a-z]{3}$/i.test(currency)) return value.toLocaleString("en-US") + " (currency unknown)";
  return new Intl.NumberFormat("en-US", { style: "currency", currency, maximumFractionDigits: 2 }).format(value);
}

function compactMoney(value: number) {
  return new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", notation: "compact", maximumFractionDigits: 1 }).format(value);
}

function friendlyDate(value: string) {
  if (!value) return "Unknown";
  const parsed = new Date(/^\d{4}-\d{2}-\d{2}$/.test(value) ? value + "T12:00:00" : value);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" });
}

function likelihoodLabel(score: number) {
  if (score >= 78) return "High fit";
  if (score >= 58) return "Good fit";
  if (score >= 38) return "Possible fit";
  return "Needs verification";
}

function wholePacks(requested: number, pack: number) {
  if (pack <= 0 || requested <= 0 || !Number.isFinite(requested / pack)) return 0;
  // Avoid a phantom pack for inputs like 0.07 / 0.01 in the live preview.
  const nearest = Math.round(requested / pack);
  return nearest > 0 && Number((nearest * pack).toPrecision(15)) === requested
    ? nearest : Math.ceil(requested / pack);
}

function trackingIdFromHash() {
  if (typeof window === "undefined") return null;
  const match = /^#tracking\/([^/]+)$/.exec(window.location.hash);
  try { return match ? decodeURIComponent(match[1]).slice(0, 120) : null; }
  catch { return null; }
}

export default function Home() {
  const readOnly = useContext(WorkspaceAccount)?.user.role === "viewer";
  const [tab, setTab] = useState<Tab>(initialTab);
  const [selectedTrackingId, setSelectedTrackingId] = useState<string | null>(trackingIdFromHash);
  const [trackingEnabled, setTrackingEnabled] = useState(false);
  const [usoNumber, setUsoNumber] = useState("");
  const [itemNumber, setItemNumber] = useState("");
  const [trackingDraft, setTrackingDraft] = useState<Pick<TrackingCreateInput, "usoNumber" | "itemNumber"> | null>(null);
  const [searchTracking, setSearchTracking] = useState<TrackingItem | null>(null);
  const [savingTracking, setSavingTracking] = useState(false);
  const [trackingError, setTrackingError] = useState("");
  const trackingRevision = useRef(0);
  const [form, setForm] = useState<SearchForm>({ query: "", impaCode: "", specification: "", quantity: "250", unit: "EA", dueDate: "", category: "Auto detect" });
  const resultsHeading = useRef<HTMLHeadingElement>(null);
  const [searchedForm, setSearchedForm] = useState<SearchForm | null>(null);
  const [expandSearch, setExpandSearch] = useState(false);
  const [registeredOnly, setRegisteredOnly] = useState(false);
  const includeExternal = !registeredOnly;
  const [sortBy, setSortBy] = useState<SearchRequest["sortBy"]>("likelihood");
  const [outcomes, setOutcomes] = useState<Outcome[]>([]);
  const [ALL_VENDORS, setVendors] = useState<Vendor[]>([]);
  const [mailboxActivity, setMailboxActivity] = useState<MailboxActivity[]>([]);
  const MAILBOX_ACTIVITY_BY_VENDOR = useMemo(() => Object.fromEntries(mailboxActivity.map(item => [item.vendor_id, item])), [mailboxActivity]);
  const [cases, setCases] = useState<SourcingCase[]>([]);
  const [notes, setNotes] = useState<VendorNote[]>([]);
  const [demo, setDemo] = useState(false);
  const [loadingState, setLoadingState] = useState(true);
  const [stateError, setStateError] = useState("");
  const [caseContext, setCaseContext] = useState<{ key: string; id: string | null }>(() => ({ key: crypto.randomUUID(), id: null }));
  const activeCaseId = caseContext.id;
  const [savingCase, setSavingCase] = useState(false);
  const stateRevision = useRef(0);
  const [selectedVendor, setSelectedVendor] = useState<Vendor | null>(null);
  const openVendor = (id: string) => setSelectedVendor(ALL_VENDORS.find(v => v.id === id) ?? null);
  const [feedbackVendor, setFeedbackVendor] = useState<Vendor | null>(null);
  const [vendorFilter, setVendorFilter] = useState("");
  const [toast, setToast] = useState("");
  const [vessels, setVessels] = useState<Vessel[]>([]);
  const [schedule, setSchedule] = useState<ScheduleState | null>(null);
  const [vesselId, setVesselId] = useState("");
  const selectedVessel = vessels.find(v => v.id === vesselId);
  const [expandedResults, setExpandedResults] = useState<{ request: SearchRequest; limit: number } | null>(null);
  const linkedSearch = !!searchTracking?.watch?.confirmed;
  const { searchRequest, searchResult, searching, searchError } = useVendorSearch(
    searchTracking && tab !== "search" ? null : searchedForm, {
    expandSearch, registeredOnly, includeExternal, sortBy, vesselId, excludeTriedFor: searchTracking?.id,
    scheduleRevision: vesselId || searchTracking ? schedule?.sync?.completed_at : undefined,
    scheduleFresh: vesselId || searchTracking ? schedule?.fresh === true : undefined, outcomes,
  });
  const resultLimit = expandedResults?.request === searchRequest ? expandedResults.limit : 18;
  const ranked = searchResult?.vendors ?? [];
  const deadline = searchResult?.effectiveDeadline ?? searchedForm?.dueDate ?? "";
  const trackedVessel = searchResult?.trackedVessel;
  const destination = trackedVessel?.destination ?? selectedVessel?.destination ?? (searchedForm ?? form).destination ?? "";

  function beginCase(id: string | null = null) {
    setCaseContext({ key: crypto.randomUUID(), id });
  }

  function clearSearchTracking() {
    trackingRevision.current += 1;
    setTrackingDraft(null); setSearchTracking(null); setTrackingError("");
  }

  function openTracking(id: string | null) {
    setSelectedTrackingId(id); setTab("tracking");
    visit(id ? `#tracking/${encodeURIComponent(id)}` : "#tracking");
  }

  function visit(hash: string) {
    if (window.location.hash === hash) return;
    window.history.pushState(null, "", hash);
    window.scrollTo(0, 0);
  }

  function changeTab(next: Tab) {
    if (next === "tracking") { openTracking(selectedTrackingId); return; }
    setTab(next); visit(`#${next}`);
  }

  useEffect(() => {
    const restoreLocation = () => {
      const next = initialTab();
      if (next === "tracking") setSelectedTrackingId(trackingIdFromHash());
      setTab(next);
    };
    window.addEventListener("hashchange", restoreLocation);
    return () => window.removeEventListener("hashchange", restoreLocation);
  }, []);

  async function loadState() {
    const revision = ++stateRevision.current;
    try {
      const response = await fetch("/api/v1/state", { cache: "no-store" });
      const data = await response.json() as { demo?: boolean; error?: string; cases?: SourcingCase[]; outcomes?: Outcome[]; notes?: VendorNote[]; vendors?: Vendor[]; mailboxActivity?: MailboxActivity[] };
      if (revision !== stateRevision.current) return;
      if (!response.ok) throw new Error(data.error || "Unable to load saved data.");
      setDemo(data.demo === true);
      setOutcomes(data.outcomes ?? []);
      setCases(data.cases ?? []);
      setNotes(data.notes ?? []);
      setVendors(data.vendors ?? []);
      setMailboxActivity(data.mailboxActivity ?? []);
      setStateError("");
    } catch (error) {
      if (revision !== stateRevision.current) return;
      setStateError(error instanceof Error ? error.message : "Saved data is temporarily unavailable.");
    } finally {
      if (revision === stateRevision.current) setLoadingState(false);
    }
  }

  useEffect(() => {
    const timer = window.setTimeout(() => { void loadState(); }, 0);
    return () => window.clearTimeout(timer);
  }, []);
  useEffect(() => {
    if (!toast) return;
    const timer = window.setTimeout(() => setToast(""), 3200);
    return () => window.clearTimeout(timer);
  }, [toast]);

  const visibleVendors = useMemo(() => {
    const term = vendorFilter.toLowerCase().trim();
    return ALL_VENDORS
      .filter((vendor) => !term || `${vendor.name} ${vendor.categories.join(" ")} ${vendor.summary}`.toLowerCase().includes(term))
      .sort((a, b) => b.orderCount - a.orderCount);
  }, [vendorFilter, ALL_VENDORS]);

  const noteByVendor = useMemo(() => Object.fromEntries(notes.map((note) => [note.vendor_id, note.note])), [notes]);
  const openCases = cases.filter((item) => item.status === "Open").length;

  const jumpToResults = useRef(false);
  useEffect(() => {
    // Wait for the result rows to give the page its final scroll height.
    // Background refreshes and filter changes do not move the reader.
    if (tab !== "search") jumpToResults.current = false;
    if (!jumpToResults.current || searching) return;
    jumpToResults.current = false;
    const heading = resultsHeading.current;
    if (!heading || heading.getBoundingClientRect().top < window.innerHeight * .6) return;
    heading.focus({preventScroll:true});
    heading.closest(".results-section")?.scrollIntoView({block:"start"});
  }, [searchedForm, searching, tab]);

  function runSearch(event?: FormEvent, forceExpand?: boolean) {
    event?.preventDefault();
    if (!form.query.trim() && !form.impaCode.trim()) {
      setToast("Enter a product description or IMPA code.");
      return;
    }
    if (trackingEnabled && (!usoNumber.trim() || !itemNumber.trim())) {
      setToast("Enter a USO number and item number to track this item.");
      return;
    }
    trackingRevision.current += 1;
    setTrackingDraft(trackingEnabled && !searchTracking ? { usoNumber: usoNumber.trim(), itemNumber: itemNumber.trim() } : null);
    setTrackingError("");
    setExpandSearch(forceExpand ?? false);
    beginCase();
    setSearchedForm({ ...form });
    jumpToResults.current = true;
  }

  function repeatCase(item: SourcingCase) {
    const next = { query: item.query, impaCode: item.impa_code, specification: item.specification,
      quantity: String(item.quantity || ""), unit: item.unit, dueDate: item.due_date, category: item.category };
    setVesselId(""); setForm(next); setSearchedForm(next);
    setExpandSearch(Boolean(item.expand_search)); beginCase(item.id);
    setTrackingEnabled(false); clearSearchTracking(); changeTab("search");
    jumpToResults.current = true;
  }

  async function saveTracking() {
    if (readOnly || !trackingDraft || savingTracking || !searchResult || !searchRequest || stateError) return;
    setSavingTracking(true); setTrackingError("");
    const revision = trackingRevision.current;
    try {
      const { query, impaCode, specification, quantity, unit } = searchRequest;
      const link = selectedVessel && searchRequest.vesselId === selectedVessel.id && searchRequest.useScheduleDate
        && selectedVessel.schedule_date && selectedVessel.snapshot_id ? selectedVessel : null;
      const result = await createTracking({
        ...trackingDraft, query, impaCode, specification, quantity, unit,
        category: searchResult.category, vesselName: selectedVessel?.name ?? "", destination, dueDate: searchRequest.dueDate,
        ...(link ? { vesselId: link.id, snapshotId: link.snapshot_id } : {}),
        candidateVendorIds: ranked.slice(0, 300).map(vendor => vendor.id),
      });
      if (revision !== trackingRevision.current) { setToast(`Tracking saved for ${result.item.uso_number} / ${result.item.item_number}. Open Tracking to view it.`); return; }
      // A duplicate key may refer to another description. Never bind the new
      // query's candidates to that original item without reopening its context.
      setSearchTracking(result.created ? result.item : null);
      if (!result.created) setTrackingDraft(null);
      setToast(result.created ? "Tracking created. Search results were saved as vendors not yet tried." : "This USO and item are already being tracked. The existing record is open and unchanged.");
      openTracking(result.item.id);
    } catch (error) { if (revision === trackingRevision.current) setTrackingError(error instanceof Error ? error.message : "Unable to save tracking. Please try again."); }
    finally { setSavingTracking(false); }
  }

  async function addTrackingCandidates() {
    if (readOnly || !searchTracking || savingTracking || !searchResult || !ranked.length) return;
    setSavingTracking(true); setTrackingError("");
    const revision = trackingRevision.current;
    try {
      const response = await fetch(`/api/v1/tracking/${encodeURIComponent(searchTracking.id)}/candidates`, {
        method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({vendorIds: ranked.slice(0, 300).map(v => v.id)}),
      });
      const data = await response.json() as {added?: number; detail?: unknown};
      if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Unable to save candidates. Please try again.");
      setToast(`Added ${data.added ?? 0} new candidates. Existing contact history is unchanged.`);
      if (revision === trackingRevision.current) openTracking(searchTracking.id);
    } catch (error) { if (revision === trackingRevision.current) setTrackingError(error instanceof Error ? error.message : "Unable to save candidates. Please try again."); }
    finally { setSavingTracking(false); }
  }

  function searchTrackedItem(item: TrackingItem) {
    trackingRevision.current += 1;
    const next: SearchForm = {query: item.query, impaCode: item.impa_code, specification: item.specification,
      quantity: String(item.quantity ?? 1), unit: item.unit, dueDate: item.watch?.confirmed ? "" : item.due_date,
      category: item.category || "Auto detect", destination: item.destination};
    setVesselId(""); setForm(next); setSearchedForm(next);
    setExpandSearch(false); beginCase();
    setUsoNumber(item.uso_number); setItemNumber(item.item_number); setTrackingEnabled(!readOnly);
    setTrackingDraft(null); setSearchTracking(item); setTrackingError(""); changeTab("search");
    jumpToResults.current = true;
  }

  async function saveCase() {
    if (readOnly || !searchResult || !searchRequest || savingCase || activeCaseId || stateError) return;
    setSavingCase(true);
    try {
      const { query, impaCode, specification, quantity, unit, expandSearch } = searchRequest;
      const response = await fetch("/api/v1/cases", {
        method: "POST", headers: {"Content-Type": "application/json", "Idempotency-Key": caseContext.key},
        body: JSON.stringify({ query, impaCode, specification, quantity, unit, dueDate: deadline, category: searchResult.category, expandSearch }),
      });
      const data = await response.json() as {detail?: unknown; id?: string};
      if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Unable to save.");
      // A late response from a previous search must not attach that case to the next item.
      setCaseContext(current => current.key === caseContext.key ? { ...current, id: data.id ?? null } : current);
      setToast("Sourcing case saved."); await loadState();
    } catch (error) {setToast(error instanceof Error ? error.message : "Unable to save. Please try again.");}
    finally {setSavingCase(false);}
  }

  return (
    <Workspace tab={tab} navigate={changeTab} openCases={openCases} demo={demo}
      loading={loadingState} scheduleFresh={schedule?.fresh}>
        {stateError && <div className="notice warning-notice" role="alert">{stateError}</div>}
        <VesselSchedule readOnly={readOnly} expanded={tab === "vessels"} onState={(state) => { setVessels(previous => [...state.vessels, ...previous.filter(v => v.id === vesselId && !state.vessels.some(current => current.id === v.id))]); setSchedule(state); }} selectedId={vesselId} onSelect={(vessel) => {setVessels(previous => previous.some(v => v.id === vessel.id) ? previous : [vessel, ...previous]); setVesselId(vessel.id); beginCase(); clearSearchTracking(); changeTab("search");}} />

        {tab === "follow-ups" && <FollowUps onOpen={openTracking} />}
        {tab === "tracking" && <ItemTracking readOnly={readOnly} vendors={ALL_VENDORS} selectedId={selectedTrackingId} onSelect={openTracking} onSearch={searchTrackedItem} onVendor={openVendor} />}
        {tab === "email-sync" && <EmailSync vendors={ALL_VENDORS} onApproved={() => void loadState()} />}

        {tab === "search" && (
          <>
            <section className="search-hero">
              <form onSubmit={event => runSearch(event)} className="search-form" aria-label="Product search" onChange={() => {jumpToResults.current = false;}}>
                <label className="field product-field"><span>Product</span><div className="product-control"><Icon name="search" />
                  <input value={form.query} onChange={e => setForm({...form, query:e.target.value})} placeholder="Product name or description" />
                </div></label>
                <label className="field impa-field"><span>IMPA code</span><input value={form.impaCode} onChange={e => setForm({...form, impaCode:e.target.value})} placeholder="Code" /></label>
                <label className="field spec-field"><span>Specifications</span><input value={form.specification} onChange={e => setForm({...form, specification:e.target.value})} placeholder="Size, material, model" /></label>
                <label className="field category-field"><span>Category</span><select value={form.category} onChange={e => setForm({...form,category:e.target.value})}><option>Auto detect</option>{CATEGORIES.map(category => <option key={category}>{category}</option>)}</select></label>
                <label className="field qty-field"><span>Quantity</span><input type="number" min="0.001" required step="any" value={form.quantity} onChange={e => setForm({...form,quantity:e.target.value})} /></label>
                <label className="field unit-field"><span>Unit</span><select value={form.unit} onChange={e => setForm({...form,unit:e.target.value})}>{["EA","CS","PK","FT","M","KG","GAL","L"].map(unit => <option key={unit}>{unit}</option>)}</select></label>
                {searchTracking && (linkedSearch || trackedVessel) ? <div className="vessel-context field-wide">
                  <strong>{trackedVessel?.name || searchTracking.vessel_name} · {destination || "Port unknown"}</strong>
                  <span>{!trackedVessel ? "Checking tracked schedule…" : trackedVessel.status === "current" ? `Tracked cutoff: ${deadline}` : "Delivery unknown · Review schedule in Tracking"}</span>
                  <button type="button" className="text-button" onClick={() => openTracking(searchTracking.id)}>Open tracked item</button>
                </div> : <>
                  <label className="field ship-field"><span>Vessel</span>
                    <select value={vesselId} onChange={e => { setVesselId(e.target.value); beginCase(); }}>
                      <option value="">Select vessel</option>
                      {vessels.filter(v => !!v.schedule_date).map(v => <option key={v.id} value={v.id}>{v.name} · {v.schedule_date} · {v.destination}</option>)}
                    </select>
                  </label>
                  <label className="field port-field"><span>{selectedVessel ? selectedVessel.date_kind === "eta" ? "ETA" : "DATE / DELIVERY DATE" : "Destination"}</span>
                    {selectedVessel ? <output>{schedule?.fresh ? selectedVessel.schedule_date : "Unknown · Stale"}</output> :
                      <input value={form.destination ?? ""} onChange={e => setForm({...form, destination:e.target.value})} placeholder="Port or city" />}
                  </label>
                  <label className="field cutoff-field"><span>{vesselId ? "Earlier deadline" : "Needed by"}</span>
                    <input type="date" value={form.dueDate} onChange={e => setForm({...form,dueDate:e.target.value})} />
                  </label>
                </>}
                {!readOnly && <div className="search-tracking-option">
                  <label className="tracking-toggle"><input type="checkbox" checked={trackingEnabled} onChange={e => {setTrackingEnabled(e.target.checked); clearSearchTracking();}} />Track this item</label>
                  {trackingEnabled && <div className="search-tracking-fields">
                    <label className="field"><span>USO number *</span><input value={usoNumber} required maxLength={80} onChange={e => {setUsoNumber(e.target.value); clearSearchTracking();}} placeholder="e.g. USO260001" /></label>
                    <label className="field"><span>Item Number *</span><input value={itemNumber} required maxLength={80} onChange={e => {setItemNumber(e.target.value); clearSearchTracking();}} placeholder="001" /></label>
                  </div>}
                </div>}
                <div className="search-actions">
                  <button type="button" className="secondary-button" onClick={() => runSearch(undefined, true)}>Expand Search</button>
                  <button type="submit" className="primary-button">Search vendors</button>
                </div>
              </form>
            </section>

            {searchedForm ? (
              <section className="results-section">
                {(trackingDraft || searchTracking) && <div className="search-tracking-banner">
                  <div><strong>{searchTracking ? "Tracking active" : "Tracking not yet saved"} · {searchTracking?.uso_number ?? trackingDraft?.usoNumber} / Item {searchTracking?.item_number ?? trackingDraft?.itemNumber}</strong></div>
                  <div className="toolbar-actions">
                    {searchTracking && <button type="button" className="text-button" onClick={() => openTracking(searchTracking.id)}>View tracking</button>}
                    {readOnly ? <button type="button" className="secondary-button" onClick={clearSearchTracking}>Exit tracked search</button> :
                      searchTracking ? <button type="button" className="secondary-button" disabled={savingTracking || !searchResult || !ranked.length} onClick={addTrackingCandidates}>{savingTracking ? "Saving…" : "Add these candidates"}</button> :
                        <button type="button" className="secondary-button" disabled={savingTracking || !searchResult || !!stateError} onClick={saveTracking}>{savingTracking ? "Saving…" : "＋ Track this item"}</button>}
                  </div>
                </div>}
                {trackingError && <div className="notice warning-notice" role="alert">{trackingError}</div>}
                {trackingEnabled && !trackingDraft && !searchTracking && <div className="notice">New search required to track this item.</div>}
                {ranked.length > 300 && trackingEnabled && <p className="notice">Only the first 300 vendors will be saved.</p>}
                <div className="results-toolbar">
                  <div>
                    <h3 ref={resultsHeading} tabIndex={-1}>{searchResult ? ranked.length + (ranked.length === 1 ? " candidate" : " candidates") : "Results"} for <span>“{searchedForm.query || searchedForm.impaCode}”</span></h3>
                    <p>{searchResult && `${searchResult.category}${expandSearch ? " · Expansion mode" : ""}`}</p>
                  </div>
                  <div className="toolbar-actions">
                    {!readOnly && <button className="text-button" onClick={saveCase} disabled={!searchResult || !!activeCaseId || !!stateError || savingCase}>{savingCase ? "Saving…" : activeCaseId ? "✓ Case saved" : "＋ Save sourcing case"}</button>}
                    <label>Sort<select value={sortBy} onChange={(e) => setSortBy(e.target.value as SearchRequest["sortBy"])}><option value="likelihood">Most likely</option><option value="price">Lowest known price</option><option value="lead">Fastest known lead</option></select></label>
                  </div>
                </div>
                <div className="filter-strip">
                  <label><input type="checkbox" checked={registeredOnly} onChange={(e) => setRegisteredOnly(e.target.checked)} /> Registered vendors only</label>
                </div>
                {searching && <div className="notice" role="status">Searching vendor profiles and purchase history…</div>}
                {searchError && <div className="notice warning-notice" role="alert">{searchError}</div>}
                {searchResult && <DecisionBrief data={searchResult.brief} onVendor={openVendor} tracked={!!searchTracking} />}
                {searchResult && searchRequest && <SourcingAssistant key={JSON.stringify([searchRequest, trackedVessel, deadline, searchTracking && ranked.map(v => v.id)])} search={searchRequest} onVendor={openVendor} />}
                {searchResult && ranked.length === 0 && <div className="empty-state compact"><h3>No matching vendors</h3></div>}
                <div className="result-list">
                  {ranked.slice(0, resultLimit).map((vendor, index) => (
                    <VendorResultCard key={vendor.id} vendor={vendor} index={index} unit={searchedForm.unit} onProfile={() => setSelectedVendor(vendor)} onFeedback={readOnly ? undefined : () => setFeedbackVendor(vendor)} />
                  ))}
                </div>
                {searchRequest && ranked.length > resultLimit && <button className="secondary-button load-more" onClick={() => setExpandedResults({ request: searchRequest, limit: resultLimit + 18 })}>Show more candidates ({ranked.length - resultLimit})</button>}
              </section>
            ) : (
              cases.length > 0 && <section className="recent-cases" aria-label="Recent cases">
                <header><h2>Recent cases</h2><button type="button" className="text-button" onClick={() => changeTab("cases")}>View all →</button></header>
                {cases.slice(0, 5).map(item => <button type="button" className="recent-case" key={item.id} onClick={() => repeatCase(item)}>
                  <Icon name="cases" /><strong>{item.query || `IMPA ${item.impa_code}`}</strong>
                  <span>{item.quantity} {item.unit}</span><time>{friendlyDate(item.created_at)}</time><span aria-hidden="true">↗</span>
                </button>)}
              </section>
            )}
          </>
        )}

        {tab === "vendors" && (
          <section className="panel-section">
            <div className="section-title vendor-section-head">
              <label className="vendor-search"><Icon name="search" /><input aria-label="Search vendors" value={vendorFilter} onChange={e => setVendorFilter(e.target.value)} placeholder="Vendor, category or product" /></label>
              <span>{visibleVendors.length} {visibleVendors.length === 1 ? "vendor" : "vendors"}</span>
            </div>
            <div className="vendor-table-wrap"><table className="vendor-table"><thead><tr><th>Vendor</th><th>Type</th><th>Category evidence</th><th>Vendor List history</th><th>Recorded success</th></tr></thead><tbody>{visibleVendors.map((vendor) => {
              const vendorOutcomes = outcomes.filter((outcome) => outcome.vendor_id === vendor.id);
              const successes = vendorOutcomes.filter((outcome) => SUCCESS_RESULTS.includes(outcome.result)).length;
              const signal = vendor.registration;
              const observedCategories = [...new Set(vendorOutcomes.map((outcome) => outcome.category).filter((category) => category && category !== "Unclassified"))];
              const displayCategories = [...new Set([...vendor.categories, ...observedCategories])];
              const activity = MAILBOX_ACTIVITY_BY_VENDOR[vendor.id];
              return <tr key={vendor.id}><td><strong><button type="button" className="vendor-name-link" onClick={() => setSelectedVendor(vendor)} aria-label={`Open ${vendor.name} profile`}>{vendor.name}</button></strong><small>{vendor.location}</small>{signal && <span className="register-badge">Consider registering</span>}</td><td><span className={vendor.registered ? "type-pill registered" : "type-pill external"}>{vendor.registered ? "Registered" : "External"}</span></td><td><div className="category-chips">{displayCategories.slice(0, 3).map((category) => <span key={category}>{category}</span>)}{!displayCategories.length && <em>Pending research</em>}</div></td><td><strong>{vendor.orderCount}</strong><small>{vendor.lastPurchased ? `Last ${friendlyDate(vendor.lastPurchased)}` : "No matched POs"}</small>{activity?.processed_messages ? <small>{activity.processed_messages.toLocaleString("en-US")} processed emails</small> : null}</td><td><strong>{successes}</strong><small>{vendorOutcomes.length ? `${vendorOutcomes.length} recorded responses` : "No category outcomes yet"}</small></td></tr>;
            })}</tbody></table></div>
          </section>
        )}

        {tab === "matrix" && <CategoryMatrix vendors={ALL_VENDORS} outcomes={outcomes} onSelect={setSelectedVendor} />}
        {tab === "cases" && <CasesView vendors={ALL_VENDORS} cases={cases} outcomes={outcomes} onRepeat={repeatCase} />}

      {selectedVendor && <VendorDrawer vendor={selectedVendor} activity={MAILBOX_ACTIVITY_BY_VENDOR[selectedVendor.id]} outcomes={outcomes} note={noteByVendor[selectedVendor.id] || ""} onClose={() => setSelectedVendor(null)} onFeedback={readOnly || tab !== "search" || !searchedForm ? undefined : () => { setFeedbackVendor(selectedVendor); setSelectedVendor(null); }} onSaved={async () => { await loadState(); setToast("Vendor note saved."); }} />}
      {!readOnly && feedbackVendor && <FeedbackModal vendor={feedbackVendor} destination={destination} search={searchedForm ?? form} category={searchResult?.category ?? (searchedForm ?? form).category} caseId={activeCaseId} onClose={() => setFeedbackVendor(null)} onSaved={async () => { setFeedbackVendor(null); await loadState(); setToast("Outcome saved."); }} />}
      {toast && <div className="toast">{toast}</div>}
    </Workspace>
  );
}

function VendorResultCard({ vendor, index, unit, onProfile, onFeedback }: { vendor: RankedVendor; index: number; unit: string; onProfile: () => void; onFeedback?: () => void }) {
  const signal = vendor.registration;
  const priceEvidence = vendor.priceEvidence;
  const quote = vendor.quote;
  const emailEvidenceCount = vendor.relevantOutcomes.filter((outcome) => outcome.source_kind === "Email evidence").length;

  const facts = vendor.matchFacts;
  const risk = vendor.availabilityWarning;
  const evidence = facts ? [
    facts.exact && facts.exact + (facts.exact === 1 ? " exact match" : " exact matches"),
    facts.bought && facts.bought + (facts.bought === 1 ? " related purchase" : " related purchases"),
    facts.quoted && facts.quoted + (facts.quoted === 1 ? " related quote" : " related quotes"),
    facts.sourced && facts.sourced + " sourcing offers",
    facts.category && facts.category + " supplier",
  ].filter(Boolean).slice(0, 3).join(" · ") : "";
  const delivery = vendor.delivery;
  const priceUnit = priceEvidence?.price_basis === "per_unit" ? priceEvidence.unit :
    priceEvidence?.price_basis === "unknown" ? null : priceEvidence?.pack_unit?.split("/").at(-1);
  return <article className="supplier-result">
    <header>
      <span className="supplier-rank">#{index + 1}</span>
      <h4><button type="button" className="vendor-name-link" onClick={onProfile}
        aria-label={`Open ${vendor.name} profile`}>{vendor.name}</button></h4>
      <span className="supplier-type">{vendor.registered ? "Registered" : "External"}</span>
      <span className="supplier-score" title={likelihoodLabel(vendor.score)}>Score <b>{vendor.score}</b> / 100</span>
    </header>
    {risk && <p className="supplier-risk" data-temporary={risk === "Out of stock"}>Last reported: {risk}</p>}
    <p className="match-facts">{evidence || vendor.reasons[0] || "No matching records"}</p>
    {signal && <div className="registration-callout"><strong>Consider registering this vendor</strong>
      <span>{signal.bought} successful purchases · {signal.categories.join(", ") || "category unknown"}
      {signal.spend !== null && " · " + compactMoney(signal.spend) + " recorded USD spend"}</span></div>}
    <dl>
      <div><dt>Order total</dt><dd>{money(quote?.total, quote?.currency)}</dd>
        {quote && <small>{money(quote.unitPrice, quote.currency)} / {unit}</small>}</div>
      <div><dt>Quoted price</dt><dd>{money(vendor.lastKnownPrice, priceEvidence?.currency)}</dd>
        {vendor.lastKnownPrice !== null && <small>{priceUnit ? "Per " + priceUnit : "Basis unknown"}</small>}</div>
      <div><dt>Packaging</dt><dd>{quote ? (quote.packs == null ? "" : quote.packs + " × ") + quote.packSize + " " + unit : "Unknown"}</dd>
        {quote?.received != null && <small>{quote.received} {unit} · {quote.extra} extra</small>}</div>
      <div><dt>Lead time</dt><dd>{vendor.lastKnownLead === null ? "Unknown" :
        vendor.lastKnownLead === 1 ? "1 day" : vendor.lastKnownLead + " days"}</dd></div>
      <div><dt>Delivery</dt><dd data-status={delivery?.status}>
        {({green: "Early", yellow: "On cutoff", red: "Late", unknown: "Unknown"})[delivery?.status ?? "unknown"]}</dd>
        {delivery?.arrival_date && <small>Est. {friendlyDate(delivery.arrival_date)}</small>}</div>
    </dl>
    <footer>
      <span>{vendor.location || "Location unknown"} · Pickup: {vendor.pickup || "Unknown"}</span>
      {onFeedback && <button className="secondary-button" onClick={onFeedback}>Record result</button>}
    </footer>
    <details className="supplier-evidence">
      <summary>Why this vendor</summary>
      {vendor.summary && <p>{vendor.summary}</p>}
      {delivery?.reason && <p><b>Delivery:</b> {delivery.reason}</p>}
      <ul>{vendor.reasons.map(reason => <li key={reason}>{reason}</li>)}</ul>
      <p>{vendor.evidenceCount ?? 0} related records · {emailEvidenceCount} from email · {vendor.staleCount ?? 0} stale
        {vendor.researchStatus === "verified" && " · Web evidence"}</p>
      <div className="score-factors">{Object.entries(vendor.breakdown ?? {}).map(([key, value]) =>
        <span key={key}>{key.replace(/([A-Z])/g, " $1")} <b>{value > 0 ? "+" : ""}{Number(value).toFixed(1)}</b></span>)}</div>
    </details>
  </article>;
}

function FeedbackModal({ vendor, search, category, caseId, destination, onClose, onSaved }: { vendor: Vendor; search: SearchForm; category: string; caseId: string | null; destination: string; onClose: () => void; onSaved: () => void }) {
  const [result, setResult] = useState<OutcomeResult>("Has it / Quoted");
  const [price, setPrice] = useState("");
  const [quantity, setQuantity] = useState(search.quantity || "");
  const [packSize, setPackSize] = useState("");
  const [leadDays, setLeadDays] = useState("");
  const [leadScope, setLeadScope] = useState("unknown");
  const [leadBasis, setLeadBasis] = useState("unknown");
  const [deliveryDestination, setDeliveryDestination] = useState(destination);
  const [validUntil, setValidUntil] = useState("");
  const [notes, setNotes] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [requestKey] = useState(() => crypto.randomUUID());
  const requested = Number(quantity) || 0;
  const pack = Number(packSize) || 0;
  const packPrice = price === "" ? null : Number(price);
  const casesNeeded = wholePacks(requested, pack);

  async function submit(event: FormEvent) {
    event.preventDefault(); setSaving(true); setError("");
    try {
      const response = await fetch("/api/v1/outcomes", { method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": requestKey }, body: JSON.stringify({ caseId, vendorId: vendor.id, productDescription: search.query, specification: search.specification, impaCode: search.impaCode, category, result, actualPrice: price === "" ? null : Number(price), currency: "USD", quantity: quantity === "" ? null : Number(quantity), unit: search.unit, packSize: packSize === "" ? null : Number(packSize), packUnit: search.unit + "/CS", leadDays: leadDays === "" ? null : Number(leadDays), leadScope, leadBasis, destination: deliveryDestination, validUntil: validUntil || null, notes }) });
      const data = await response.json() as {detail?: unknown; error?: string};
      if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail ?? data.error));
      onSaved();
    } catch (err) {setError(err instanceof Error ? err.message : "Unable to save outcome");}
    finally {setSaving(false);}
  }

  const modal = useRef<HTMLDialogElement>(null);
  useEffect(() => { modal.current?.showModal(); }, []);
  return <dialog ref={modal} className="feedback-dialog" aria-labelledby="feedback-title"
    onCancel={event => {if (saving) event.preventDefault(); else onClose();}}
    onClick={event => { if (event.target === modal.current && !saving) onClose(); }}>
    <section className="modal">
      <button className="close-button" disabled={saving} onClick={onClose} aria-label="Close">×</button><h2 id="feedback-title">Record outcome</h2><p className="modal-subtitle">{vendor.name} · {search.query || search.impaCode}</p>
      <form onSubmit={submit} className="feedback-form">
        <label className="field field-wide"><span>Outcome *</span><select value={result} onChange={(e) => setResult(e.target.value as OutcomeResult)}>{RESULT_OPTIONS.map((option) => <option key={option} value={option}>{option === "Out of stock" ? "Out of stock (temporary)" : option}</option>)}</select></label>
        <label className="field"><span>{result === "Bought" ? "Paid" : "Quoted price"} / case (USD)</span><input type="number" min="0" step="0.01" value={price} onChange={(e) => setPrice(e.target.value)} placeholder="Unknown" /></label>
        <label className="field"><span>Pack size ({search.unit}/CS)</span><input type="number" min="0.001" step="any" value={packSize} onChange={(e) => setPackSize(e.target.value)} placeholder="e.g. 24" /></label>
        <label className="field"><span>{result === "Bought" ? "Quantity purchased" : "Quantity"} ({search.unit})</span><input type="number" min="0" step="any" value={quantity} onChange={(e) => setQuantity(e.target.value)} /></label>
        <label className="field"><span>Lead time, upper bound (days)</span><input type="number" min="0" max="365" step="1" value={leadDays} onChange={(e) => setLeadDays(e.target.value)} placeholder="Unknown" /></label>
        <label className="field"><span>Lead time scope</span><select value={leadScope} onChange={e => setLeadScope(e.target.value)}><option value="unknown">Unknown / unconfirmed</option><option value="delivered">Delivered, including shipping</option><option value="supplier_ready">Ready for pickup</option></select></label>
        <label className="field"><span>Day-count basis</span><select value={leadBasis} onChange={e => setLeadBasis(e.target.value)}><option value="unknown">Unknown / unconfirmed</option><option value="calendar">Calendar days</option><option value="business">Business days (Monday–Friday)</option></select></label>
        <label className="field field-wide"><span>Destination covered by this lead time</span><input value={deliveryDestination} onChange={e => setDeliveryDestination(e.target.value)} placeholder="Port or city" /></label>
        <label className="field field-wide"><span>Quote valid until</span><input type="date" value={validUntil} onChange={e => setValidUntil(e.target.value)} /></label>
        {casesNeeded > 0 && <div className="pack-calculation"><p>To fulfill <strong>{requested} {search.unit}</strong></p><div><span><b>{casesNeeded}</b> Cases</span><span><b>{Number((casesNeeded * pack).toPrecision(15))}</b> {search.unit}</span><span><b>{Math.max(0, Number((casesNeeded * pack).toPrecision(15)) - requested)}</b> extra</span><span><b>{money(packPrice === null ? null : packPrice / pack)}</b> / {search.unit}</span><span><b>{money(packPrice === null ? null : casesNeeded * packPrice)}</b> total</span></div></div>}
        <label className="field field-wide"><span>Notes / evidence</span><textarea value={notes} onChange={(e) => setNotes(e.target.value)} placeholder="Quote date, contact person, shipping restrictions…" /></label>
        {error && <p className="field-wide warning-notice" role="alert">{error}</p>}
        <div className="modal-actions"><button type="button" className="secondary-button" disabled={saving} onClick={onClose}>Cancel</button><button type="submit" className="primary-button" disabled={saving}>{saving ? "Saving…" : "Save outcome"}</button></div>
      </form>
    </section>
  </dialog>;
}

function VendorDrawer({ vendor, activity, outcomes, note, onClose, onFeedback, onSaved }: { vendor: Vendor; activity?: MailboxActivity; outcomes: Outcome[]; note: string; onClose: () => void; onFeedback?: () => void; onSaved: () => void }) {
  const readOnly = useContext(WorkspaceAccount)?.user.role === "viewer";
  const vendorOutcomes = outcomes.filter((outcome) => outcome.vendor_id === vendor.id).sort((a, b) => b.created_at.localeCompare(a.created_at));
  const stats = Object.fromEntries(CATEGORIES.map((category) => {
    const categoryOutcomes = vendorOutcomes.filter((outcome) => outcome.category === category);
    return [category, { total: categoryOutcomes.length, bought: categoryOutcomes.filter((outcome) => outcome.result === "Bought").length, quoted: categoryOutcomes.filter((outcome) => outcome.result === "Has it / Quoted").length, out: categoryOutcomes.filter((outcome) => outcome.result === "Out of stock").length, cannot: categoryOutcomes.filter((outcome) => outcome.result === "Doesn’t carry").length }];
  }));
  const leadTimes = vendorOutcomes.map((outcome) => outcome.lead_days).filter((value): value is number => value !== null);
  const avgLead = leadTimes.length ? Math.round(leadTimes.reduce((sum, value) => sum + value, 0) / leadTimes.length) : null;
  const signal = vendor.registration;
  const emailEvidenceCount = vendorOutcomes.filter((outcome) => outcome.source_kind === "Email evidence").length;
  const observedCategories = [...new Set(vendorOutcomes.map((outcome) => outcome.category).filter((category) => category && category !== "Unclassified"))];
  const displayCategories = [...new Set([...vendor.categories, ...observedCategories])];

  const drawer = useRef<HTMLDialogElement>(null);
  useEffect(() => { drawer.current?.showModal(); }, []);
  return <dialog className="vendor-dialog" ref={drawer} aria-labelledby="vendor-title"
    onCancel={onClose} onClick={event => { if (event.target === drawer.current) onClose(); }}>
    <aside className="drawer">
      <button type="button" className="close-button" aria-label="Close vendor profile" onClick={onClose}>×</button>
      <div className="drawer-head">
        <h2 id="vendor-title">{vendor.name}</h2>
        <div className="vendor-name-row">
          <span className={vendor.registered ? "type-pill registered" : "type-pill external"}>{vendor.registered ? "Registered Vendor" : "External Vendor"}</span>
          <span className={vendor.researchStatus === "verified" ? "verified-pill" : "type-pill pending"}>{vendor.researchStatus === "verified" ? "✓ Public source verified" : vendor.researchStatus === "inferred" ? "Name-based inference" : "Research pending"}</span>
          {emailEvidenceCount > 0 && <span className="email-pill">✉ {emailEvidenceCount} mailbox records</span>}
        </div>
      </div>
      {signal && <div className="registration-callout large"><strong>Consider registering this vendor</strong><span>{signal.bought} {signal.bought === 1 ? "purchase" : "purchases"} · {signal.categories.join(", ") || "category unknown"}{signal.spend !== null && " · " + compactMoney(signal.spend) + " recorded USD spend"}.</span></div>}
      <div className="profile-summary">
        <p>{vendor.summary}</p>
        <dl>
          <div><dt>Location</dt><dd>{vendor.location}</dd></div>
          <div><dt>Pickup</dt><dd>{vendor.pickup}</dd></div>
          <div><dt>Vendor List POs</dt><dd>{vendor.orderCount} · {compactMoney(vendor.deliveredAmount)} delivered</dd></div>
          <div><dt>Last used</dt><dd>{friendlyDate(vendor.lastPurchased)}</dd></div>
          <div><dt>Observed lead time</dt><dd>{avgLead === null ? "Unknown" : `${avgLead} ${avgLead === 1 ? "day" : "days"} avg. (${leadTimes.length} ${leadTimes.length === 1 ? "observation" : "observations"})`}</dd></div>
          <div><dt>Mailbox activity</dt><dd>{activity?.processed_messages ? `${activity.processed_messages.toLocaleString("en-US")} processed messages` : activity?.quote_previews ? `${activity.quote_previews} quote previews sampled` : "Unknown"}</dd></div>
        </dl>
        {activity && <details className="mailbox-caveat"><summary>{activity.folder}</summary>{activity.note}</details>}
        {vendor.sourceUrl && <a className="source-link" href={vendor.sourceUrl} target="_blank" rel="noreferrer">↗ {vendor.sourceLabel || "Open public source"}</a>}
      </div>
      <section className="profile-section">
        <h3>Product categories</h3>
        <div className="category-chips large">{displayCategories.map((category) => <span key={category}>{category}</span>)}{!displayCategories.length && <em>No verified category evidence yet</em>}</div>
        <p className="evidence-note">{vendor.categoryEvidence}</p>
      </section>
      <section className="profile-section">
        <h3>Recorded category outcomes</h3>
        <div className="category-stats">{CATEGORIES.filter((category) => displayCategories.includes(category) || stats[category].total).map((category) => <div key={category}><strong>{category}</strong><span><b>{stats[category].bought}</b> bought</span><span><b>{stats[category].quoted}</b> quoted</span><span><b>{stats[category].out}</b> stockouts</span><span><b>{stats[category].cannot}</b> not carried</span></div>)}</div>
        {!vendorOutcomes.length && <p className="empty-inline">No product outcomes yet.</p>}
      </section>
      <section className="profile-section">
        <h3>User notes</h3>
        <VendorNotesEditor key={vendor.id} readOnly={readOnly} vendorId={vendor.id} initialNote={note} onSaved={onSaved} />
      </section>
      <section className="profile-section">
        <h3>Recent sourcing history</h3>
        {vendorOutcomes.length ? <div className="history-list">{vendorOutcomes.slice(0, 10).map((outcome) => <div key={outcome.id}>
          <span className={`outcome-dot ${outcome.result.toLowerCase().replace(/\W+/g, "-")}`} />
          <div>
            <div className="history-title"><strong>{outcome.product_description || outcome.impa_code}</strong><span className={outcome.source_kind === "Email evidence" ? "email-pill" : "feedback-pill"}>{outcome.source_kind || "User feedback"}</span></div>
            <small>{outcome.result} · {friendlyDate(outcome.created_at)} · {outcome.actual_price === null ? "Price unknown" : money(outcome.actual_price, outcome.currency)} · {outcome.document_total == null ? "" : `Invoice total ${money(outcome.document_total, outcome.currency)} · `}{outcome.lead_days === null ? "Lead time unknown" : outcome.lead_days_min !== null && outcome.lead_days_min !== undefined && outcome.lead_days_min !== outcome.lead_days ? `${outcome.lead_days_min}–${outcome.lead_days} days observed` : `${outcome.lead_days} ${outcome.lead_days === 1 ? "day" : "days"} observed`}</small>
            {outcome.source_folder && <details className="source-meta"><summary>Email source</summary>
              <small>{outcome.source_mailbox} · {outcome.source_folder} · {outcome.source_subject}</small>
            </details>}
            {outcome.notes && <p>{outcome.notes}</p>}
          </div>
        </div>)}</div> : <p className="empty-inline">No sourcing results recorded for this vendor yet.</p>}
      </section>
      {onFeedback && <button className="primary-button drawer-action" onClick={onFeedback}>Record a result</button>}
    </aside>
  </dialog>;
}

function CategoryMatrix({ vendors, outcomes, onSelect }: { vendors: Vendor[]; outcomes: Outcome[]; onSelect: (vendor: Vendor) => void }) {
  const [query, setQuery] = useState("");
  const [purchases, setPurchases] = useState(false);
  const indexed = useMemo(() => {
    const counts = new Map<string, Map<string, {total: number; supplied: number; bought: number}>>();
    const columns = new Set(CATEGORIES);
    for (const vendor of vendors) {
      counts.set(vendor.id, new Map());
      for (const category of vendor.categories) if (category) columns.add(category);
    }
    for (const outcome of outcomes) {
      const rows = counts.get(outcome.vendor_id);
      if (!rows) continue;
      const category = outcome.category || "Unclassified";
      columns.add(category);
      const cell = rows.get(category) ?? {total:0, supplied:0, bought:0};
      cell.total++;
      if (SUCCESS_RESULTS.includes(outcome.result)) cell.supplied++;
      if (outcome.result === "Bought") cell.bought++;
      rows.set(category, cell);
    }
    const categories = [...columns];
    const summary = categories.map(category => {
      let total = 0, bought = 0, supplied = 0, profiles = 0;
      for (const vendor of vendors) {
        if (vendor.categories.includes(category)) profiles++;
        const cell = counts.get(vendor.id)?.get(category);
        if (!cell) continue;
        total += cell.total; supplied += cell.supplied; bought += cell.bought;
      }
      return {category, total, bought, supplied, profiles};
    });
    return {counts, categories, summary};
  }, [outcomes, vendors]);

  const term = query.trim().toLocaleLowerCase();
  const rows = vendors.filter(vendor => vendor.name.toLocaleLowerCase().includes(term))
    .sort((a,b) => b.orderCount-a.orderCount || a.name.localeCompare(b.name));
  return <section className="panel-section coverage">
    <header>
      <label className="vendor-search"><Icon name="search" />
        <input aria-label="Filter vendors" value={query} placeholder="Find a vendor" onChange={e => setQuery(e.target.value)} />
      </label>
      <div className="metric-switch">
        <button type="button" aria-pressed={!purchases} onClick={() => setPurchases(false)}>Supply rate</button>
        <button type="button" aria-pressed={purchases} onClick={() => setPurchases(true)}>Purchases</button>
      </div>
    </header>
    <div className="matrix-legend">
      <span>{rows.length} {rows.length === 1 ? "vendor" : "vendors"}</span>
      <span><i className="coverage-dot" /> Profile only</span>
      <span>{purchases ? "Bought" : "Positive outcomes / contacts"}</span>
    </div>
    {rows.length ? <div className="matrix-wrap" tabIndex={0} role="region" aria-label="Category comparison">
      <table className="matrix-table">
        <thead><tr><th scope="col">Vendor</th>{indexed.categories.map(category =>
          <th key={category} scope="col">{category}</th>)}<th scope="col">Vendor list POs</th></tr></thead>
        <tbody>{rows.map(vendor => <tr key={vendor.id}>
          <td><button type="button" className="vendor-name-link" onClick={() => onSelect(vendor)}>{vendor.name}</button></td>
          {indexed.categories.map(category => {
            const cell = indexed.counts.get(vendor.id)?.get(category);
            if (!cell) return <td key={category}>{vendor.categories.includes(category)
              ? <span className="coverage-dot" role="img" aria-label="Profile only" />
              : <span className="matrix-empty">—</span>}</td>;
            const rate = cell.supplied / cell.total;
            const tone = purchases ? (cell.bought ? "good" : "") : rate >= .6 ? "good" : rate ? "mixed" : "poor";
            return <td key={category}>
              <span className={"matrix-score " + tone} title={`${cell.bought} bought · ${cell.supplied}/${cell.total} positive`}>
                {purchases ? cell.bought : <>{Math.round(rate*100)}% <small>{cell.supplied}/{cell.total}</small></>}
              </span>
            </td>;
          })}
          <td>{vendor.orderCount}</td>
        </tr>)}</tbody>
      </table>
    </div> : <p className="follow-empty">No matching vendors</p>}
    {!term && <details className="coverage-summary">
      <summary>Category totals</summary>
      <div className="category-summary-grid">{indexed.summary.map(({category, supplied, bought, total, profiles}) =>
        <article key={category}>
          <span>{category}</span>
          <strong>{!total ? "—" : purchases ? bought : Math.round(supplied / total * 100) + "%"}</strong>
          <small>{supplied}/{total} positive · {bought} bought</small>
          <p>{profiles} vendor profiles</p>
        </article>)}</div>
    </details>}
  </section>;
}

function CasesView({ cases, outcomes, vendors, onRepeat }: { cases: SourcingCase[]; outcomes: Outcome[]; vendors: Vendor[]; onRepeat: (item: SourcingCase) => void }) {
  return <section className="panel-section">{cases.length ? <div className="cases-grid">{cases.map((item) => { const related = outcomes.filter((outcome) => outcome.case_id === item.id); const bought = related.find((outcome) => outcome.result === "Bought"); return <article className="case-card" key={item.id}><div className="case-head"><span className="case-category">{item.category}</span><span>{friendlyDate(item.created_at)}</span></div><h3>{item.query || `IMPA ${item.impa_code}`}</h3><p>{item.quantity} {item.unit}{item.due_date ? ` · Needed by ${friendlyDate(item.due_date)}` : " · No deadline"}</p><div className="case-stats"><span><strong>{related.length}</strong> Vendors contacted</span><span><strong>{related.filter((outcome) => SUCCESS_RESULTS.includes(outcome.result)).length}</strong> Could supply</span><span><strong>{bought ? "Yes" : "—"}</strong> Bought</span></div>{bought && <div className="case-winner"><span>Purchased from</span><strong>{vendors.find((vendor) => vendor.id === bought.vendor_id)?.name || bought.vendor_id}</strong><small>{bought.actual_price === null ? "Price Unknown" : money(bought.actual_price, bought.currency)} · {bought.lead_days === null ? "Lead Unknown" : `${bought.lead_days} days`}</small></div>}<button className="secondary-button" onClick={() => onRepeat(item)}>Search again →</button></article>;})}</div> : <div className="empty-state compact"><div className="empty-icon">◷</div><h3>No saved sourcing cases yet</h3></div>}</section>;
}
