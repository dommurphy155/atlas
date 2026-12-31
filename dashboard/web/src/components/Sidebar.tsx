import { useEffect, useRef, useState } from "react";
import { rovingIndex } from "../lib/keyboard";
import atlasLogo from "../assets/atlas-logo.png";
import {
  LayoutDashboard,
  KeyRound,
  Boxes,
  Activity,
  BarChart3,
  Settings,
  SlidersHorizontal,
  ScrollText,
  Server,
  ShieldCheck,
  Plug,
  MessageSquare,
  Network,
  GitBranch,
  BookOpen,
  Palette,
  Heart,
  ChevronDown,
  type LucideIcon,
} from "lucide-react";

/* Navigation model: SEVEN top-level destinations, grouped in the sidebar.
   Each destination owns one or more leaf pages (the existing page ids —
   hash routes like #/keypool keep working and land on the right
   destination + section). Grouped destinations are dropdowns: expanding
   one reveals its undertabs indented in the sidebar itself. No page was
   removed. */

export type NavSection = { id: string; label: string; icon: LucideIcon };
export type Destination = {
  id: string;
  label: string;
  icon: LucideIcon;
  group: string;
  primary?: boolean;
  sections: NavSection[];
};

export const DESTINATIONS: Destination[] = [
  {
    id: "overview",
    label: "Overview",
    icon: LayoutDashboard,
    group: "Home",
    sections: [{ id: "overview", label: "Overview", icon: LayoutDashboard }],
  },
  {
    id: "chat",
    label: "Chat",
    icon: MessageSquare,
    group: "Workspace",
    primary: true,
    sections: [{ id: "chat", label: "Chat", icon: MessageSquare }],
  },
  {
    id: "providers",
    label: "Providers",
    icon: Network,
    group: "Providers & models",
    sections: [
      { id: "keypool", label: "API Keys", icon: KeyRound },
      { id: "models", label: "Models", icon: Boxes },
      { id: "harnesses", label: "Agent setup", icon: Plug },
    ],
  },
  {
    id: "settings",
    label: "Settings",
    icon: SlidersHorizontal,
    group: "Settings",
    sections: [
      { id: "config", label: "Proxy settings", icon: Settings },
      { id: "appearance", label: "Appearance", icon: Palette },
      { id: "system", label: "Services", icon: Server },
    ],
  },
  {
    id: "monitoring",
    label: "Monitoring",
    icon: Activity,
    group: "Monitoring",
    sections: [
      { id: "live", label: "Live Requests", icon: Activity },
      { id: "analytics", label: "Analytics", icon: BarChart3 },
      { id: "git", label: "Git", icon: GitBranch },
      { id: "logs", label: "Logs", icon: ScrollText },
    ],
  },
  {
    id: "security",
    label: "Security",
    icon: ShieldCheck,
    group: "Account",
    sections: [
      { id: "security", label: "Security", icon: ShieldCheck },
    ],
  },
  {
    id: "docs",
    label: "Docs",
    icon: BookOpen,
    group: "Help",
    sections: [{ id: "docs", label: "Docs", icon: BookOpen }],
  },
];

/* Flat leaf list (palette, page-id validation). Grouped leaves carry their
   destination as context so search results stay unambiguous. */
export const NAV = DESTINATIONS.flatMap((d) =>
  d.sections.map((s) => ({
    id: s.id,
    label: d.sections.length > 1 ? `${d.label} · ${s.label}` : s.label,
    sectionLabel: s.label,
    destination: d,
    icon: s.icon,
  })),
);

/* Destination ids are valid hash routes too: #/providers lands on its
   first section, #/monitoring on Live Requests, and so on. */
export const DESTINATION_ALIASES: Record<string, string> = Object.fromEntries(
  DESTINATIONS.filter((d) => d.sections[0].id !== d.id).map((d) => [
    d.id,
    d.sections[0].id,
  ]),
);

export function destinationForPage(page: string): Destination {
  return (
    DESTINATIONS.find((d) => d.sections.some((s) => s.id === page)) ??
    DESTINATIONS[0]
  );
}

/* Docs lives on the onboarding site (chat redesign): the sidebar entry
   opens it in a new tab instead of the in-dashboard Docs page. The
   destination/route data above stays, so #/docs and palette search
   keep working for anyone who lands there directly. */
export const DOCS_URL = "https://improving-scuba-silver.ngrok-free.dev/docs";
export const KOFI_URL = "https://ko-fi.com/O5B82DCUO1";

export function sectionForPage(page: string): NavSection {
  const d = destinationForPage(page);
  return d.sections.find((s) => s.id === page) ?? d.sections[0];
}

export default function Sidebar({
  page,
  setPage,
  user,
  open,
  onPrefetch,
}: {
  page: string;
  setPage: (p: string) => void;
  user: string;
  open: boolean;
  /* Hover/focus/touch intent: warm the route chunk + its mount data
     before the click lands (App.prefetchRoute). */
  onPrefetch?: (page: string) => void;
}) {
  const current = destinationForPage(page);
  /* Clicking a grouped destination returns to the section you last used
     there, not always the first undertab. */
  const lastSection = useRef<Record<string, string>>({});
  useEffect(() => {
    lastSection.current[current.id] = page;
  }, [current.id, page]);

  /* Dropdown state per grouped destination, accordion-style: one group
     open at a time so the sidebar stays short. The group holding the
     active page auto-expands whenever navigation lands inside it
     (sidebar click, hash route, palette). */
  const [expanded, setExpanded] = useState<Record<string, boolean>>(() => ({
    [current.id]: true,
  }));
  useEffect(() => {
    if (current.sections.length > 1) {
      setExpanded((prev) =>
        prev[current.id] && Object.keys(prev).length === 1
          ? prev
          : { [current.id]: true },
      );
    }
  }, [current]);

  /* Control-centre section groups (Home / Providers & models / …)
     toggle with a chevron, prototype-style. Persisted; Settings and
     Monitoring start closed. The group holding the active page is
     always shown open, whatever the stored preference says. */
  const [closedGroups, setClosedGroups] = useState<Record<string, boolean>>(() => {
    try {
      const raw = localStorage.getItem("atlas.nav.closedGroups");
      if (raw) return JSON.parse(raw) as Record<string, boolean>;
    } catch { /* fall through to defaults */ }
    return { Settings: true, Monitoring: true };
  });
  const toggleGroup = (group: string) =>
    setClosedGroups((prev) => {
      const next = { ...prev, [group]: !prev[group] };
      try { localStorage.setItem("atlas.nav.closedGroups", JSON.stringify(next)); }
      catch { /* persistence is best-effort */ }
      return next;
    });
  const groupOpen = (group: string) => !closedGroups[group];
  /* Landing on a page inside a closed group opens that group (hash
     route, palette) — closing it again by hand still works. */
  useEffect(() => {
    setClosedGroups((prev) =>
      prev[current.group] ? { ...prev, [current.group]: false } : prev,
    );
  }, [current.group]);

  const onGroupHeader = (d: Destination) => {
    /* Header click ONLY expands/collapses the dropdown — never navigates.
       The user then chooses an undertab (Dominic: clicking a grouped tab
       opened a page first and the dropdown only appeared on return). */
    const isOpen = !!expanded[d.id];
    setExpanded(isOpen ? {} : { [d.id]: true });
  };

  const navRef = useRef<HTMLElement>(null);
  const [navFocus, setNavFocus] = useState("");
  /* Arrow keys walk the nav (critic: grouped sub-items were tabIndex=-1
     with no arrow handling — 9 pages unreachable by keyboard). Up/Down
     move across headers + open sub-items; Right expands a group and
     lands on its first sub-item; Left collapses / returns to header. */
  const onNavKey = (e: React.KeyboardEvent) => {
    const nav = navRef.current;
    if (!nav) return;
    const target = e.target as HTMLElement;
    if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
      const header = target.closest<HTMLElement>("[data-nav-group]");
      const sub = target.closest<HTMLElement>("[data-nav-sub]");
      if (e.key === "ArrowRight" && header) {
        const gid = header.dataset.navGroup!;
        if (!expanded[gid]) {
          e.preventDefault();
          setExpanded({ [gid]: true });
          requestAnimationFrame(() =>
            nav.querySelector<HTMLElement>(`[data-nav-sub="${gid}"]`)?.focus());
        } else {
          e.preventDefault();
          nav.querySelector<HTMLElement>(`[data-nav-sub="${gid}"]`)?.focus();
        }
      } else if (e.key === "ArrowLeft" && sub) {
        e.preventDefault();
        nav.querySelector<HTMLElement>(`[data-nav-group="${sub.dataset.navSub}"]`)?.focus();
      } else if (e.key === "ArrowLeft" && header && expanded[header.dataset.navGroup!]) {
        e.preventDefault();
        setExpanded({});
      }
      return;
    }
    const items = Array.from(
      nav.querySelectorAll<HTMLElement>(
        ".nav-section-toggle, .nav-item, .nav-sub.open .nav-sub-item",
      ),
    );
    const idx = items.indexOf(
      target.closest<HTMLElement>("button, a") as HTMLElement,
    );
    const next = rovingIndex(e.key, idx, items.length, "vertical");
    if (next >= 0) {
      e.preventDefault();
      items[next]?.focus();
    }
  };

  let lastGroup = "";
  return (
    <aside className={`sidebar ${open ? "open" : ""}`}>
      <div className="brand">
        <img className="brand-logo" src={atlasLogo} alt="" aria-hidden="true" />
        <div>
          <div className="brand-name">Atlas</div>
          <div className="brand-sub">Control centre</div>
        </div>
      </div>
      <nav className="nav" aria-label="Primary" ref={navRef} onKeyDown={onNavKey}>
        {DESTINATIONS.map((d) => {
          const showGroup = d.group !== lastGroup;
          lastGroup = d.group;
          const Icon = d.icon;
          const active = current.id === d.id;
          const grouped = d.sections.length > 1;
          const isGroupOpen = groupOpen(d.group);
          const isOpen = grouped && isGroupOpen; /* one dropdown only: group header opens items directly, no nested destination toggle */
          return (
            <div key={d.id}>
              {showGroup && (
                <button
                  type="button"
                  className={`nav-section nav-section-toggle ${isGroupOpen ? "" : "closed"}`}
                  aria-expanded={isGroupOpen}
                  onClick={() => toggleGroup(d.group)}
                >
                  <span>{d.group}</span>
                  <ChevronDown
                    size={13}
                    strokeWidth={1.75}
                    aria-hidden="true"
                    className={`nav-section-chev ${isGroupOpen ? "open" : ""}`}
                  />
                </button>
              )}
              {isGroupOpen && d.id === "docs" ? (
                <a
                  className="nav-item"
                  href={DOCS_URL}
                  target="_blank"
                  rel="noopener noreferrer"
                  tabIndex={(navFocus || current.id) === d.id ? 0 : -1}
                  onFocus={() => setNavFocus(d.id)}
                >
                  <Icon size={16} strokeWidth={1.75} aria-hidden="true" />
                  <span className="nav-label">{d.label}</span>
                  <span className="nav-ext" aria-hidden="true">↗</span>
                </a>
              ) : isGroupOpen ? (
              <>
              {!grouped && (
              <button
                type="button"
                className={`nav-item ${active ? "active" : ""} ${
                  d.primary ? "nav-item-primary" : ""
                }`}
                aria-current={!grouped && active ? "page" : undefined}
                tabIndex={(navFocus || current.id) === d.id ? 0 : -1}
                onFocus={() => {
                  setNavFocus(d.id);
                  onPrefetch?.(lastSection.current[d.id] ?? d.sections[0].id);
                }}
                data-nav-group={grouped ? d.id : undefined}
                aria-expanded={grouped ? isOpen : undefined}
                title={grouped ? `${d.label} — expand to choose a page` : undefined}
                aria-controls={grouped ? `nav-sub-${d.id}` : undefined}
                onMouseEnter={() =>
                  onPrefetch?.(lastSection.current[d.id] ?? d.sections[0].id)}
                onTouchStart={() =>
                  onPrefetch?.(lastSection.current[d.id] ?? d.sections[0].id)}
                onClick={() =>
                  grouped
                    ? onGroupHeader(d)
                    : setPage(lastSection.current[d.id] ?? d.sections[0].id)
                }
              >
                <Icon size={16} strokeWidth={1.75} aria-hidden="true" />
                <span className="nav-label">{d.label}</span>
                {grouped && (
                  <ChevronDown
                    size={14}
                    strokeWidth={1.75}
                    aria-hidden="true"
                    className={`nav-chevron ${isOpen ? "open" : ""}`}
                  />
                )}
              </button>
              )}
              {grouped && (
                <div
                  id={`nav-sub-${d.id}`}
                  className={`nav-sub ${isOpen ? "open" : ""}`}
                  aria-hidden={!isOpen}
                >
                  <div className="nav-sub-inner">
                    {d.sections.map((s) => {
                      const SubIcon = s.icon;
                      const subActive = page === s.id;
                      return (
                        <button
                          key={s.id}
                          type="button"
                          data-nav-sub={d.id}
                          tabIndex={-1}
                          className={`nav-sub-item ${
                            subActive ? "active" : ""
                          }`}
                          aria-current={subActive ? "page" : undefined}
                          onMouseEnter={() => onPrefetch?.(s.id)}
                          onFocus={() => onPrefetch?.(s.id)}
                          onTouchStart={() => onPrefetch?.(s.id)}
                          onClick={() => setPage(s.id)}
                        >
                          <SubIcon
                            size={14}
                            strokeWidth={1.75}
                            aria-hidden="true"
                          />
                          <span className="nav-label">{s.label}</span>
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}
              </>
              ) : null}
            </div>
          );
        })}
      </nav>
      <div className="sidebar-foot">
        <a className="nav-item" href={KOFI_URL} target="_blank" rel="noopener noreferrer" title="Support Atlas on Ko-fi">
          <Heart size={16} strokeWidth={1.75} aria-hidden="true" />
          <span className="nav-label">Support Atlas</span>
          <span className="nav-ext" aria-hidden="true">↗</span>
        </a>
        <div className="user-chip">
          <div className="user-avatar">{user.charAt(0).toUpperCase()}</div>
          <div className="user-meta">
            <div className="user-name">{user}</div>
            <div className="user-role">Administrator</div>
          </div>
        </div>
      </div>
    </aside>
  );
}
