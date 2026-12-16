import { Check, ChevronsUpDown, Folder, House, Search, SquareTerminal } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { api } from "../../lib/api";
import GlassMenu from "./GlassMenu";

export type FolderInfo = { path: string; name: string; display: string };
type FoldersPayload = {
  username: string;
  home: string;
  default: string;
  recents: FolderInfo[];
};

/* Working-folder picker: terminal icon + "{username} · {folder}" +
   chevrons, opening the black-glass menu with the 5 most recent
   folders and a filesystem search. Username/default/recents are
   server-detected (whoami + persisted recents); picking sets the
   chat's cwd (draft-local until first send, PATCHed for real rows)
   and records the recent server-side either way. */
export default function FolderPicker({
  cwd,
  onChange,
  disabled,
  refuseBroad = false,
}: {
  cwd: string;
  onChange: (path: string) => void;
  disabled?: boolean;
  /** Rooms snapshot their folder: home/root/top-level dirs are refused. */
  refuseBroad?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [info, setInfo] = useState<FoldersPayload | null>(null);
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<FolderInfo[] | null>(null);
  const [searching, setSearching] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const searchSeq = useRef(0);

  const load = () =>
    api.chatFolders().then(setInfo).catch(() => {});

  useEffect(() => {
    void load();
  }, []);

  useEffect(() => {
    if (!open) return;
    void load();
    setQuery("");
    setResults(null);
    // GlassMenu focuses a menu button on open; the search box is the
    // useful focus here (parent effect runs after the child's).
    inputRef.current?.focus();
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const q = query.trim();
    if (!q) {
      setResults(null);
      setSearching(false);
      return;
    }
    const seq = ++searchSeq.current;
    setSearching(true);
    const t = setTimeout(() => {
      api
        .chatFolderSearch(q)
        .then((r) => {
          if (searchSeq.current === seq) setResults(r.results);
        })
        .catch(() => {
          if (searchSeq.current === seq) setResults([]);
        })
        .finally(() => {
          if (searchSeq.current === seq) setSearching(false);
        });
    }, 180);
    return () => clearTimeout(t);
  }, [query, open]);

  const current = cwd && cwd !== "/" ? cwd : info?.default || "";
  const isDefault = !cwd || cwd === "/";
  const label = !current
    ? "folder"
    : current === info?.home
      ? "~"
      : current.replace(/\/+$/, "").split("/").pop() || current;

  const isBroad = (path: string): boolean => {
    if (!refuseBroad) return false;
    const clean = path.replace(/\/+$/, "") || "/";
    if (clean === "/") return true;
    if (info?.home && clean === info.home.replace(/\/+$/, "")) return true;
    return clean.split("/").filter(Boolean).length <= 1;
  };

  const pick = (path: string) => {
    if (isBroad(path)) return;
    setOpen(false);
    if (path !== current) onChange(path);
    // Record the recent even for drafts (no session row yet); the
    // response refreshes recents/default for the next open.
    api.chatPickFolder(path).then(setInfo).catch(() => {});
  };

  const recents = info?.recents ?? [];
  const showHome =
    info && !recents.some((r) => r.path === info.home);
  const rows: FolderInfo[] = results ?? recents;

  const row = (f: FolderInfo, home = false) => (
    <button
      key={f.path}
      type="button"
      role="menuitemradio"
      aria-checked={f.path === current}
      aria-disabled={isBroad(f.path) || undefined}
      disabled={isBroad(f.path)}
      className={`folder-item ${f.path === current ? "on" : ""} ${isBroad(f.path) ? "broad" : ""}`}
      onClick={() => pick(f.path)}
      title={isBroad(f.path)
        ? "Rooms snapshot their folder — pick a project folder, not home or root"
        : f.path}
    >
      <span className="folder-item-ic">
        {home ? (
          <House size={17} strokeWidth={1.75} />
        ) : (
          <Folder size={17} strokeWidth={1.75} />
        )}
      </span>
      <span className="folder-item-text">
        <span className="folder-item-name">{home ? "Home" : f.name}</span>
        <span className="folder-item-path">
          {isBroad(f.path)
            ? "not allowed for rooms — snapshots would copy everything"
            : f.display}
        </span>
      </span>
      {f.path === current && (
        <Check size={17} strokeWidth={2} className="folder-item-check" />
      )}
    </button>
  );

  return (
    <div className="chat-menu-wrap folder-wrap">
      <button
        type="button"
        className="folder-btn"
        onClick={() => setOpen((v) => !v)}
        disabled={disabled}
        aria-haspopup="menu"
        aria-expanded={open}
        title={current ? `${isDefault ? "No folder chosen yet — default" : "Working folder"}: ${current}` : "Working folder"}
        aria-label={`Working folder: ${current || "default"}`}
      >
        <SquareTerminal size={14} strokeWidth={1.75} />
        <span className="folder-btn-label">
          {isDefault ? `default · ${label}` : info?.username ? `${info.username} · ${label}` : label}
        </span>
        <ChevronsUpDown size={12} strokeWidth={1.75} />
      </button>
      <GlassMenu
        open={open}
        onClose={() => setOpen(false)}
        placement="up"
        label="Working folder"
        className="folder-menu"
      >
        <div className="folder-search">
          <Search size={15} strokeWidth={1.75} />
          <input
            ref={inputRef}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && /^[/~]/.test(query.trim())) {
                e.preventDefault();
                const raw = query.trim();
                const path = raw.startsWith("~") && info?.home
                  ? info.home + raw.slice(1) : raw;
                if (!isBroad(path)) pick(path);
                return;
              }
              if (e.key === "Enter" && results?.length) {
                const first = results.find((r) => !isBroad(r.path));
                if (first) {
                  e.preventDefault();
                  pick(first.path);
                }
              }
            }}
            placeholder="Search or type a path (/… or ~/…)…"
            aria-label="Search folders"
          />
        </div>
        {refuseBroad && (
          <div className="folder-note">
            Pick a project folder. Rooms snapshot their folder for review,
            so home and root are refused.
          </div>
        )}
        <div className="folder-list">
          {results === null && recents.length > 0 && (
            <div className="folder-section">Recent</div>
          )}
          {rows.map((f) => row(f))}
          {results === null && showHome && info &&
            row(
              { path: info.home, name: "Home", display: "~" },
              true,
            )}
          {/^[/~]/.test(query.trim()) && (
            <button type="button" className="folder-item" disabled={isBroad(query.trim().startsWith("~") && info?.home ? info.home + query.trim().slice(1) : query.trim())}
              onClick={() => { const raw = query.trim(); pick(raw.startsWith("~") && info?.home ? info.home + raw.slice(1) : raw); }}>
              <span className="folder-item-text">
                <span className="folder-item-name">Use typed path</span>
                <span className="folder-item-path">{query.trim()}</span>
              </span>
            </button>
          )}
          {results !== null && results.length === 0 && !searching && !/^[/~]/.test(query.trim()) && (
            <div className="folder-empty">No folders found</div>
          )}
          {searching && <div className="folder-empty">Searching…</div>}
          {results === null && recents.length === 0 && !showHome && (
            <div className="folder-empty">Search to pick a folder</div>
          )}
        </div>
      </GlassMenu>
    </div>
  );
}
