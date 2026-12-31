"use client";

import { type FormEvent, useState } from "react";
import "./vessel-watch.css";

export type Vessel = {
  id: string; snapshot_id: string; name: string; destination: string;
  schedule_date: string | null; date_kind: string; source_sheet: string; source_row: number | null;
};
type Timing = "green" | "yellow" | "red";
export type Watch = {
  status: "unlinked" | "current" | "changed" | "review" | "stale";
  reason: string; name?: string; version: number; manualDueDate: string;
  confirmed: Vessel | null; proposed: Vessel | null; candidates: Vessel[];
  impacts?: { vendorId: string; name: string; arrival: string; before: Timing; after: Timing }[];
};
type Props = {
  watch: Watch; dueDate: string; disabled: boolean;
  onConfirm: (choice: { vesselId: string; snapshotId: string; expectedVersion: number }) => void;
};

const alerts = { changed: "Schedule changed", review: "Review vessel", stale: "Schedule stale" };
const timing = { green: "Early", yellow: "On cutoff", red: "Late" };

export function WatchBadge({ watch }: { watch?: Watch }) {
  if (!watch || watch.status === "current" || watch.status === "unlinked") return null;
  return <span className="vessel-watch-badge" data-status={watch.status}>{alerts[watch.status]}</span>;
}

function source(row: Vessel) {
  return `${row.name} · ${row.destination || "Port unknown"} · ${row.source_sheet || "Sheet unknown"} · Row ${row.source_row ?? "unknown"}`;
}
function dateKind(row: Vessel) {
  return row.date_kind.toLowerCase() === "eta" ? "Source ETA" : "Planned delivery (DATE / DELIVERY DATE)";
}
function selectable(row: Vessel) {
  return !!(row.id && row.snapshot_id && row.name?.trim() && /^\d{4}-\d{2}-\d{2}$/.test(row.schedule_date ?? ""));
}

function ScheduleRow({ label, row }: { label: string; row: Vessel }) {
  return <div className="watch-row">
    <span>{label} · {dateKind(row)}</span>
    <strong>{row.schedule_date || "Unknown"}</strong>
    <span>{source(row)}</span>
  </div>;
}

function shortDate(day: string) {
  return new Date(day + "T00:00:00Z").toLocaleDateString("en-US", {month:"short", day:"numeric", timeZone:"UTC"});
}

function daysBetween(earlier: string, later: string) {
  return Math.round((Date.parse(later) - Date.parse(earlier)) / 86_400_000);
}

function DateChange({watch, dueDate, disabled, onConfirm}: Props) {
  const previous = watch.confirmed;
  const choice = watch.proposed;
  if (!choice?.schedule_date || !previous?.schedule_date) return <p>Review schedule · Date unknown</p>;
  const next = choice.schedule_date;
  const shift = daysBetween(previous.schedule_date, next);
  const span = Math.abs(shift);
  const cutoff = watch.manualDueDate && watch.manualDueDate < next ? watch.manualDueDate : next;
  const priority = {red:0, yellow:1, green:2};
  const impacts = [...(watch.impacts ?? [])].sort((a,b) => priority[a.after] - priority[b.after] || b.arrival.localeCompare(a.arrival));
  return <section className="date-change" aria-label="Vessel schedule">
    <header>
      <div><h3>{choice.date_kind.toLowerCase() === "eta" ? "ETA" : "Delivery"} moved {span} {span === 1 ? "day" : "days"} {shift < 0 ? "earlier" : "later"}</h3>
        <div className="change-dates"><del>{shortDate(previous.schedule_date)}{next.slice(0,4) !== previous.schedule_date.slice(0,4) && ", " + previous.schedule_date.slice(0,4)}</del>
          <span>→</span><strong>{shortDate(next)}, {next.slice(0,4)}</strong>
        </div>
      </div>
      <button className="primary-button" type="button" disabled={disabled || !selectable(choice)}
        onClick={() => onConfirm({vesselId:choice.id, snapshotId:choice.snapshot_id, expectedVersion:watch.version})}>
        {cutoff === dueDate ? "Confirm schedule" : "Use " + shortDate(cutoff) + " cutoff"}
      </button>
    </header>
    {watch.manualDueDate && (cutoff !== next || dueDate !== previous.schedule_date) &&
      <p>Item cutoff: <strong>{dueDate === cutoff ? shortDate(cutoff) + " · Unchanged" : shortDate(dueDate) + " → " + shortDate(cutoff)}</strong></p>}
    {impacts.length > 0 && <h4>Impact of the proposed cutoff</h4>}
    {impacts.length ? <ul className="impact-table" aria-label="Delivery changes for untried vendors">
      {impacts.map(row => {
        const days = daysBetween(cutoff, row.arrival);
        return <li key={row.vendorId}><strong>{row.name}</strong>
          <time dateTime={row.arrival}>Est. {shortDate(row.arrival)}</time>
          <b data-timing={row.after}>{days === 0 ? "On cutoff" : Math.abs(days) + (Math.abs(days) === 1 ? " day" : " days") + (days > 0 ? " late" : " early")}</b>
        </li>;
      })}
    </ul> : <p>{watch.impacts ? "No known delivery status changes" : "Delivery impact unknown"}</p>}
    <details>
      <summary>Schedule details</summary>
      <div className="watch-comparison"><ScheduleRow label="Saved" row={previous} /><ScheduleRow label="Proposed" row={choice} /></div>
      {impacts.map(row => <p key={row.vendorId}>{row.name}: {timing[row.before]} → {timing[row.after]}</p>)}
    </details>
  </section>;
}

function ScheduleChoice({ watch, dueDate, disabled, onConfirm, rows }: Props & { rows: Vessel[] }) {
  const [selected, setSelected] = useState("");
  const choice = rows.find(row => row.id === selected);
  const canApply = choice && selectable(choice);
  const date = choice?.schedule_date;
  const keepManual = date && watch.manualDueDate && watch.manualDueDate <= date;
  const nextDue = keepManual ? watch.manualDueDate : date;

  return <>
    {rows.length > 0 && <label className="field">
      <span>Schedule</span>
      <select value={selected} onChange={event => setSelected(event.target.value)} disabled={disabled}>
        <option value="">Vessel, port and date</option>
        {rows.map(row => <option key={row.id} value={row.id} disabled={!selectable(row)}>
          {row.schedule_date || "Unknown"} · {source(row)} · {dateKind(row)}
        </option>)}
      </select>
    </label>}
    {(watch.confirmed || choice) && <div className="watch-comparison">
      {watch.confirmed && <ScheduleRow label="Saved" row={watch.confirmed} />}
      {choice && <ScheduleRow label="Selected" row={choice} />}
    </div>}
    {canApply && <p aria-live="polite">
      Item cutoff: <strong>{dueDate || "Not set"} → {nextDue}</strong>
      {keepManual && " · Manual deadline retained"}
    </p>}
    {rows.length > 0 && <div className="watch-actions">
      <button type="button" className="secondary-button" disabled={disabled || !canApply} onClick={() => {
        if (choice && canApply) onConfirm({ vesselId: choice.id, snapshotId: choice.snapshot_id, expectedVersion: watch.version });
      }}>{watch.confirmed ? "Apply to this item" : "Confirm vessel link"}</button>
    </div>}
  </>;
}

function VesselLookup(props: Props) {
  const [query, setQuery] = useState("");
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState("");
  const [rows, setRows] = useState<Vessel[]>([]);

  async function search(event: FormEvent) {
    event.preventDefault();
    if (!query.trim() || loading || props.disabled) return;
    setLoading(true);
    setRows([]);
    setMessage("");
    try {
      const response = await fetch(`/api/v1/vessels?q=${encodeURIComponent(query.trim())}&limit=30`, { cache: "no-store" });
      if (!response.ok) throw new Error();
      const data: { fresh: boolean; vessels: Vessel[]; total: number } = await response.json();
      if (data.fresh !== true) return setMessage("Refresh the vessel schedule before linking.");
      const options = data.vessels.filter(selectable);
      setRows(options);
      if (!options.length) setMessage("No upcoming matches with a known date.");
      else if (data.total > 30) setMessage(`First 30 of ${data.total} matches`);
    } catch {
      setMessage("Could not load the schedule.");
    } finally {
      setLoading(false);
    }
  }

  return <details className="vessel-watch watch-lookup">
    <summary>Link vessel schedule</summary>
    <form onSubmit={search}>
      <label className="field">
        <span>Vessel name or destination</span>
        <input type="search" value={query} maxLength={120} disabled={props.disabled || loading}
          onChange={event => { setQuery(event.target.value); setRows([]); setMessage(""); }} />
      </label>
      <button type="submit" className="secondary-button" disabled={props.disabled || loading || !query.trim()}>
        {loading ? "Searching…" : "Find vessels"}
      </button>
    </form>
    {message && <p role="status">{message}</p>}
    {rows.length > 0 && <ScheduleChoice {...props} rows={rows} />}
  </details>;
}

export function VesselWatch(props: Props) {
  const { watch } = props;
  const { status, confirmed, candidates } = watch;
  if (status === "changed") return <DateChange {...props} />;
  if (status === "unlinked" && !watch.name && !candidates.length) return <VesselLookup {...props} />;
  if (status === "current" && confirmed) return <details className="vessel-watch watch-current">
    <summary>Schedule current · {confirmed.schedule_date}</summary>
    <span>{dateKind(confirmed)} · {source(confirmed)}</span>
  </details>;

  return <section className="vessel-watch" data-status={status} aria-label="Vessel schedule">
    <header>
      {status === "unlinked" ? <strong>Vessel not linked</strong> : <WatchBadge watch={watch} />}
      {(status === "review" || status === "stale" || (status === "unlinked" && !candidates.length)) && <span>{watch.reason}</span>}
    </header>
    {(status === "stale" || status === "review") && <p>Delivery unknown · Schedule unverified</p>}
    {status === "stale" ? confirmed && <ScheduleRow label="Last confirmed" row={confirmed} />
      : <ScheduleChoice {...props} rows={candidates} />}
  </section>;
}
