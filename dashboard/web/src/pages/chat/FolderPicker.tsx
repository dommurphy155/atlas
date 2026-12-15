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
}: {
  cwd: string;
  onChange: (path: string) => void;
  disabled?: boolean;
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
  const label = !current
    ? "folder"
    : current === info?.home
      ? "~"
      : current.replace(/\/+$/, "").split("/").pop() || current;

  const pick = (path: string) => {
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
      className={`folder-item ${f.path === current ? "on" : ""}`}
      onClick={() => pick(f.path)}
      title={f.path}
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
        <span className="folder-item-path">{f.display}</span>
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
        title={current ? `Working folder: ${current}` : "Working folder"}
        aria-label={`Working folder: ${current || "default"}`}
      >
        <SquareTerminal size={14} strokeWidth={1.75} />
        <span className="folder-btn-label">
          {info?.username ? `${info.username} · ${label}` : label}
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
              if (e.key === "Enter" && results?.length) {
                e.preventDefault();
                pick(results[0].path);
              }
            }}
            placeholder="Search folders…"
            aria-label="Search folders"
          />
        </div>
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
          {results !== null && results.length === 0 && !searching && (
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
