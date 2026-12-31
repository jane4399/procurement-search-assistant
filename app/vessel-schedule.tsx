"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import "./vessel-schedule.css";

export type Vessel = {id: string; snapshot_id: string; name: string; destination: string; schedule_date: string | null; date_kind: string; source_sheet: string; source_row: number; delivery_time: string};
export type ScheduleState = {demo?: boolean; vessels: Vessel[]; total: number; snapshot_total: number; last_success_at: string | null; fresh: boolean; can_sync: boolean; sync: {completed_at: string; status: string; row_count: number; error: string | null} | null};

async function readSnapshot(query: string, signal: AbortSignal): Promise<ScheduleState> {
  const response = await fetch(`/api/v1/vessels?${query}`, {cache: "no-store", signal});
  if (!response.ok) throw new Error("Could not load the vessel schedule. Check the API connection.");
  return response.json();
}

export function VesselSchedule({expanded, onState, selectedId, onSelect, readOnly = false}: {expanded: boolean; readOnly?: boolean; onState: (state: ScheduleState) => void; selectedId: string; onSelect: (vessel: Vessel) => void}) {
  const [state, setState] = useState<ScheduleState | null>(null);
  const [error, setError] = useState("");
  const [syncing, setSyncing] = useState(false);
  const [filter, setFilter] = useState("");
  const [upcoming, setUpcoming] = useState(true);
  const [offset, setOffset] = useState(0);
  const callback = useRef(onState);
  useEffect(() => {callback.current = onState;}, [onState]);
  const shared = useRef<ScheduleState | null>(null);
  const active = useRef<AbortController | null>(null);
  const refresh = useCallback(async (manualOrTimer = true) => {
    if (active.current) return;
    const controller = new AbortController();
    const {signal} = controller;
    active.current = controller;
    setSyncing(true); setError("");
    async function load() {
      // The search selector is independent of the table's filter and pagination.
      const [table, selector] = await Promise.all([
        readSnapshot(`q=${encodeURIComponent(filter)}&upcoming=${upcoming}&limit=100&offset=${offset}`, signal),
        readSnapshot("upcoming=true&limit=500", signal),
      ]);
      if (signal.aborted) return;
      shared.current = selector;
      setState(table);
      callback.current(selector);
    }
    try {
      // Only a positive permission from the server allows a workbook refresh.
      // Viewers and older servers always reload the shared SQL snapshot instead.
      if (readOnly || !manualOrTimer || !shared.current?.can_sync) await load();
      if (readOnly || signal.aborted || !shared.current?.can_sync || (!manualOrTimer && shared.current.fresh)) return;
      const response = await fetch("/api/v1/schedule/sync", {method: "POST", signal});
      const data = await response.json() as {detail?: string};
      if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Sync failed. The last successful snapshot has been retained.");
      await load();
    } catch (err) {
      if (signal.aborted) return;
      setError(err instanceof Error ? err.message : "Sync failed.");
      setState(previous => previous && {...previous, fresh: false});
      if (shared.current) {
        shared.current = {...shared.current, fresh: false};
        callback.current(shared.current);
      }
    } finally {
      if (!signal.aborted) {active.current = null; setSyncing(false);}
    }
  }, [filter, upcoming, offset, readOnly]);

  useEffect(() => {
    const timer = setTimeout(() => void refresh(false), 180);
    const interval = setInterval(() => {if (document.visibilityState === "visible") void refresh();}, 300_000);
    return () => {
      clearTimeout(timer); clearInterval(interval);
      active.current?.abort(); active.current = null;
    };
  }, [refresh]);

  const syncError = error || (state?.sync?.status === "failed" && state.sync.error);
  const alert = syncError ? <div className="notice warning-notice schedule-alert" role="alert">Schedule: {syncError}</div> : null;
  if (!expanded) return alert;

  return <section className="panel-section vessel-panel">
    <div className="schedule-toolbar">
      <div className="schedule-status" role="status">
        {state ? <>
          <strong>{state.demo ? "Sample schedule" : "PLANNING.xlsx"}</strong>
          <span className={state.fresh ? "schedule-fresh" : "schedule-stale"}>
            {state.fresh ? "Up to date" : "Stale"}
          </span>
          {state.last_success_at
            ? <time dateTime={state.last_success_at}>Updated {new Date(state.last_success_at).toLocaleString("en-US", {
                month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit",
              })}</time>
            : <span>Not synced</span>}
        </> : !error && "Loading schedule…"}
      </div>
      <button className="secondary-button" aria-label="Refresh schedule" disabled={syncing}
        title={!readOnly && state?.can_sync ? "Refresh from SharePoint" : "Reload shared schedule"}
        onClick={() => void refresh()}>
        {syncing ? "Refreshing…" : "Refresh"}
      </button>
    </div>
    {alert}
    {!syncError && state?.sync?.error && <p className="data-quality-note">{state.sync.error}</p>}

    <div className="schedule-list">
      <div className="schedule-controls">
        <input type="search" aria-label="Filter vessels" placeholder="Vessel or destination" maxLength={120}
          value={filter} onChange={e => {setFilter(e.target.value); setOffset(0);}} />
        <label>
          <input type="checkbox" checked={!upcoming} onChange={e => {setUpcoming(!e.target.checked); setOffset(0);}} />
          Include past dates
        </label>
        {state && <span role="status">
          {state.total !== state.snapshot_total && `${state.total} of `}
          {state.snapshot_total} {state.snapshot_total === 1 ? "row" : "rows"}
        </span>}
      </div>
      {state && (state.vessels.length ? <table className="schedule-table" aria-label="Vessel schedule">
        <thead><tr>
          <th scope="col">Vessel</th>
          <th scope="col">Destination</th>
          <th scope="col">Date</th>
          <th scope="col">Delivery time</th>
          <th scope="col">Source</th>
          <th scope="col" aria-label="Actions" />
        </tr></thead>
        <tbody>{state.vessels.map(v => <tr key={v.id} className={selectedId === v.id ? "selected-vessel" : ""}>
          <th scope="row">{v.name}</th>
          <td data-label="Destination">{v.destination || "Unknown"}</td>
          <td data-label="Date">
            <strong>{v.schedule_date ?? "Unknown"}</strong>
            <span title={v.date_kind === "eta" ? "ETA" : "DATE / DELIVERY DATE"}>
              {v.date_kind === "eta" ? "ETA" : "Planned delivery"}
            </span>
          </td>
          <td data-label="Delivery time">{v.delivery_time || "Unknown"}</td>
          <td data-label="Source">{v.source_sheet} · Row {v.source_row}</td>
          <td>
            <button className="secondary-button" disabled={!v.schedule_date} aria-label={`Find vendors for ${v.name}`}
              onClick={() => onSelect(v)}>Find vendors</button>
          </td>
        </tr>)}</tbody>
      </table> : <p className="schedule-empty">No matching vessels</p>)}
    </div>
    {state && (offset > 0 || state.total > 100) && <div className="pagination">
      <button className="secondary-button" disabled={!offset} onClick={() => setOffset(Math.max(0, offset - 100))}>Previous</button>
      {!!state.vessels.length && <span>{offset + 1}–{offset + state.vessels.length} of {state.total}</span>}
      <button className="secondary-button" disabled={offset + 100 >= state.total} onClick={() => setOffset(offset + 100)}>Next</button>
    </div>}
  </section>;
}
