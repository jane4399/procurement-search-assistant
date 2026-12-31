"use client";

import { useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { WorkspaceAccount } from "./auth-gate";
import "./workspace.css";

const labels = {
  search: "Product search",
  "follow-ups": "Today’s follow-ups",
  tracking: "Tracking",
  vessels: "Vessel schedule",
  vendors: "Vendor profiles",
  matrix: "Category coverage",
  cases: "Sourcing cases",
  "email-sync": "Email evidence",
};
export type Tab = keyof typeof labels;

export function initialTab(): Tab {
  if (typeof window === "undefined") return "search";
  const key = window.location.hash.slice(1).split("/")[0];
  return Object.hasOwn(labels, key) ? key as Tab : "search";
}

const paths = {
  search: "M16 16l5 5 M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0Z",
  "follow-ups": "M8 2v4 M16 2v4 M4 10h16 M5 4h14q2 0 2 2v13q0 2-2 2H5q-2 0-2-2V6q0-2 2-2Z M9 15l2 2 4-4",
  tracking: "M9 5H5a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2h-4 M9 3h6v4H9z M8 14l3 3 5-6",
  vessels: "M3 16l-1-4 10-4 10 4-1 4 M6 10V5h12v5 M12 5V2 M12 8v8 M2 20q2-3 5 0t5 0q2-3 5 0t5 0",
  vendors: "M5 21V4a1 1 0 0 1 1-1h10v18M16 9h4v12M2 21h20 M9 7h3 M9 11h3 M9 21v-5h3v5",
  matrix: "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
  cases: "M3 7V5a1 1 0 0 1 1-1h5l2 3h9a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z M3 10h18",
  "email-sync": "M4 5h16q2 0 2 2v10q0 2-2 2H4q-2 0-2-2V7q0-2 2-2z M3 7l9 6 9-6",
  right: "M9 6l6 6-6 6",
  restore: "M4 9a8.5 8.5 0 1 1 .5 7 M4 3v6h6",
  refresh: "M4 9a8.5 8.5 0 0 1 16-1 M20 3v6h-6 M20 15a8.5 8.5 0 0 1-16 1 M4 21v-6h6",
  clock: "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z M12 7v5l3 2",
  panel: "M4 4h16q1 0 1 1v14q0 1-1 1H4q-1 0-1-1V5q0-1 1-1z M9 4v16",
  menu: "M3 6h18 M3 12h18 M3 18h18",
  close: "M6 6l12 12M6 18L18 6",
  down: "M7 10l5 5 5-5",
  person: "M16 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0ZM4 21a8 7 0 0 1 16 0",
};

export function Icon({name}: {name: keyof typeof paths}) {
  return <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={paths[name]} /></svg>;
}

function preference(key: string) {
  try { return localStorage.getItem(key); } catch { return null; }
}

function remember(key: string, value: string) {
  try { localStorage.setItem(key, value); } catch { /* Private browsing: keep the current state in memory. */ }
}

function initials(value: string) {
  const words = value.trim().split(/\s+/u);
  return (words.length > 1 ? [Array.from(words[0])[0], Array.from(words.at(-1)!)[0]] :
    Array.from(words[0]).slice(0, 2)).join("").toLocaleUpperCase().slice(0, 4);
}

type Props = {
  tab: Tab; navigate: (tab: Tab) => void; openCases: number; demo: boolean;
  loading: boolean; scheduleFresh?: boolean; children: ReactNode;
};

export function Workspace({tab, navigate, openCases, demo, loading, scheduleFresh, children}: Props) {
  const account = useContext(WorkspaceAccount);
  const name = account?.user.display_name || account?.user.username || (demo ? "Demo buyer" : "Local user");
  const key = "workspace:" + (account?.user.id ?? "local");
  const [hidden, setHidden] = useState(() => preference(key + ":sidebar") === "hidden");
  const [color, setColor] = useState(() => preference(key + ":avatar") ?? "blue");
  const mobile = useRef<HTMLDialogElement>(null);
  const profile = useRef<HTMLDialogElement>(null);
  const toggle = useRef<HTMLButtonElement>(null);
  const [menuOpen, setMenuOpen] = useState(false);

  useEffect(() => {
    const wide = window.matchMedia("(min-width: 901px)");
    const close = () => { if (wide.matches) mobile.current?.close(); };
    wide.addEventListener("change", close);
    return () => wide.removeEventListener("change", close);
  }, []);

  function setSidebar(hide: boolean) {
    setHidden(hide);
    remember(key + ":sidebar", hide ? "hidden" : "visible");
  }

  const avatar = <span className="user-avatar" data-color={color} aria-hidden="true">
    {account ? initials(name) : <Icon name="person" />}
  </span>;
  function userButton(compact = false) {
    return <button type="button" className={compact ? "account-trigger compact" : "account-trigger"}
      aria-label={"My profile · " + name} aria-haspopup="dialog" onClick={() => {
        mobile.current?.close();
        profile.current?.showModal();
      }}>
      {avatar}{!compact && <><strong>{name}</strong><Icon name="down" /></>}
    </button>;
  }
  const nav = <nav aria-label="Primary navigation">
    {(Object.keys(labels) as Tab[]).map(value => <button type="button" key={value}
      aria-current={value === tab ? "page" : undefined}
      onClick={() => { mobile.current?.close(); navigate(value); }}>
      <Icon name={value} />{labels[value]}
      {value === "cases" && openCases > 0 && <span className="nav-count" aria-label={openCases + " open cases"}>{openCases}</span>}
    </button>)}
  </nav>;

  return <div className={hidden ? "app-shell is-hidden" : "app-shell"}>
    <aside id="desk-nav" className="side-panel" hidden={hidden}>
      <div className="side-user">{userButton()}</div>
      {nav}
    </aside>
    <main className="workspace">
      <header className="workspace-bar">
        <div className="bar-tools">
          <span className="small-screen"><button className="shell-icon" aria-label="Open navigation"
            aria-haspopup="dialog" aria-expanded={menuOpen} onClick={() => {
              mobile.current?.showModal(); setMenuOpen(true);
            }}><Icon name="menu" /></button></span>
          <button type="button" ref={toggle} className="shell-icon desk-toggle" aria-controls="desk-nav"
            aria-expanded={!hidden} aria-label={hidden ? "Show sidebar" : "Hide sidebar"}
            title={hidden ? "Show sidebar" : "Hide sidebar"} onClick={() => setSidebar(!hidden)}>
            <Icon name="panel" />
          </button>
          <span className={hidden ? "compact-user" : "compact-user small-screen"}>{userButton(true)}</span>
        </div>
        <h1>{labels[tab]}</h1>
        <div className="bar-end">
          {account?.user.role === "viewer" && <span className="mode-tag">Read-only</span>}
          {demo && <span className="mode-tag" title="Sample data only">Demo</span>}
          {loading && <span role="status">Loading…</span>}
          {tab !== "vessels" && scheduleFresh !== undefined &&
            <button type="button" onClick={() => navigate("vessels")} className="schedule-link"
              aria-label={scheduleFresh ? "Vessel schedule · Up to date" : "Vessel schedule · Refresh needed"}>
              <span className={scheduleFresh ? "signal" : "signal stale"} />
              <span>{scheduleFresh ? "Schedule" : "Schedule stale"}</span>
            </button>}
        </div>
      </header>
      <div className="workspace-content">{children}</div>
    </main>

    <dialog className="mobile-menu side-panel" ref={mobile} aria-label="Navigation" onClose={() => setMenuOpen(false)}
      onClick={event => { if (event.target === mobile.current) mobile.current.close(); }}>
      <div className="side-user">{userButton()}<button className="shell-icon" aria-label="Close navigation"
        onClick={() => mobile.current?.close()}><Icon name="close" /></button></div>
      {nav}
    </dialog>
    <dialog className="profile-dialog" ref={profile} aria-labelledby="profile-title" onClose={() => account?.closeTeam()}
      onClick={event => { if (event.target === profile.current) profile.current.close(); }}>
      <div className="profile-inside">
        <header><h2 id="profile-title">My profile</h2><button type="button" className="shell-icon"
          aria-label="Close profile" onClick={() => profile.current?.close()}><Icon name="close" /></button></header>
        <div className="identity">{avatar}<div><strong>{name}</strong>
          <span>{account ? "@" + account.user.username : demo ? "Demo · Sample data" : "This browser"}</span></div>
          {account && <span className="mode-tag">{account.role}</span>}
        </div>
        <fieldset className="color-picker"><legend>Avatar color</legend>
          {["blue","sage","plum","rust","slate"].map(tone =>
            <button type="button" key={tone} data-color={tone} aria-label={tone}
              aria-pressed={tone === color} onClick={() => { setColor(tone); remember(key + ":avatar", tone); }}>
              {tone === color ? "✓" : ""}
            </button>)}
        </fieldset>
        <label className="sidebar-pref"><input type="checkbox" checked={!hidden}
          onChange={event => setSidebar(event.target.checked)} />Show sidebar on desktop</label>
        {account && <div className="profile-actions">{account.controls}</div>}
        {account?.team}
      </div>
    </dialog>
  </div>;
}
