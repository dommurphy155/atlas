import { useCallback, useEffect, useRef, useState } from "react";
import { api, errorMessage, type LogLine } from "../lib/api";
import { usePolling } from "../lib/usePolling";
import { useLiveSocket } from "../lib/useLiveSocket";
import { Card, PageHead, Empty } from "../components/ui";
import { absTimeSec, clockTime, relTime, shortDate } from "../lib/dates";
import { onDrill } from "../lib/drilldown";
import { useToast } from "../components/Toast";

const TONE: Record<string, string> = {
  ERROR: "err",
  WARNING: "warn",
  SUCCESS: "ok",
};

export default function Logs({ go: _go }: { go: (p: string) => void }) {
  const [lines, setLines] = useState<LogLine[]>([]);
  const [level, setLevel] = useState("");
  const [q, setQ] = useState("");
  const [live, setLive] = useState(true);
  const [err, setErr] = useState("");
  const box = useRef<HTMLDivElement>(null);
  const toast = useToast();

  // Drill-down in: Live request modal lands here searching its id.
  useEffect(() => onDrill("logs", (intent) => {
    // Full reset to the intent: a stale level/q from the last visit
    // must not filter the drilled-to request out of existence.
    setQ(intent.q ?? "");
    setLevel(intent.level ?? "");
    setLive(false);
  }), []);

  // Generation guard (Models.tsx catSeq pattern): an older, slower search
  // response must not overwrite a newer one.
  const loadSeq = useRef(0);
  const load = useCallback(async () => {
    const seq = ++loadSeq.current;
    try {
      const r = await api.logs(level, q, 250);
      if (seq !== loadSeq.current) return;
      setLines(r.lines || []);
      setErr("");
    } catch (e: unknown) {
      if (seq === loadSeq.current) setErr(errorMessage(e));
    }
  }, [level, q]);
  // Latest load via ref: the effects below must NOT depend on `load`
  // itself, because its identity changes with every keystroke (q) and
  // that refired the level effect immediately, on top of the debounce —
  // two fetches per keystroke. Declared first so it commits before the
  // level effect reads it in the same pass.
  const loadRef = useRef(load);
  useEffect(() => { loadRef.current = load; }, [load]);
  // Fetch on level/live change immediately; q is deliberately excluded.
  useEffect(() => {
    void loadRef.current();
  }, [live, level]);
  // The debounce is the ONLY search fetch. prevQ skips the mount run
  // (the level effect / poll already cover first paint).
  const prevQ = useRef(q);
  useEffect(() => {
    if (prevQ.current === q) return;
    prevQ.current = q;
    const t = window.setTimeout(() => void loadRef.current(), 350);
    return () => window.clearTimeout(t);
  }, [q]);

  // WS-primary tail (Stage 4.7) while "live" is on; REST poll is the
  // safety net + the level/search-filtered authority.
  useLiveSocket((topic, data) => {
    if (topic === "logs" && live && !level && !q) {
      setLines((data as import("../lib/useLiveSocket").LogsTopicPayload).lines || []);
      setErr("");
    }
  });
  usePolling(load, live ? 30000 : 0);

  useEffect(() => {
    if (live && box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [lines, live]);

  return (
    <>
      <PageHead
        title="Logs"
        sub="latest 250 proxy log lines — search covers this tail only, not the whole log file. Secrets are redacted."
        actions={
          <>
            <input
              className="input"
              style={{ width: 200, padding: "3px 8px", fontSize: 12 }}
              placeholder="search latest 250 lines"
              aria-label="Search log text"
              value={q}
              onChange={(e) => setQ(e.target.value)}
            />
            <select
              aria-label="Log level"
              className="select"
              style={{ width: 130, padding: "3px 8px", fontSize: 12 }}
              value={level}
              onChange={(e) => setLevel(e.target.value)}
            >
              <option value="">all levels</option>
              <option value="ERROR">errors only</option>
              <option value="WARNING">warnings only</option>
              {["DEBUG", "INFO", "SUCCESS"].map((l) => (
                <option key={l} value={l}>
                  {l}
                </option>
              ))}
            </select>
            <button
              type="button"
              aria-pressed={live}
              className={`btn ${live ? "btn-primary" : ""}`}
              onClick={() => setLive((v) => !v)}
            >
              {live ? "Live" : "Paused"}
            </button>
          </>
        }
      />

      <Card
        title="Stream"
        sub={`${lines.length} ${lines.length === 1 ? "line" : "lines"}${q || level ? " matching" : ""} · repeated lines collapsed ×count${lines.length ? ` · last written ${absTimeSec(Math.max(...lines.map((l) => l.ts)))} (${relTime(Math.max(...lines.map((l) => l.ts)))})` : ""}`}
        link={
          <button
            type="button"
            className="card-link btn-ghost"
            onClick={async () => {
              const txt = lines
                .map((l) => `${absTimeSec(l.ts)} ${l.level} ${l.msg}${l.count && l.count > 1 ? ` (×${l.count})` : ""}`)
                .join("\n");
              try {
                await navigator.clipboard.writeText(txt);
                toast("Log lines copied");
              } catch {
                toast("Copy failed — clipboard unavailable", "bad");
              }
            }}
          >
            copy
          </button>
        }
      >
        {err && !lines.length ? (
          <Empty>
            <span role="alert">{err}</span>
          </Empty>
        ) : lines.length ? (
          <div className="logview" ref={box}>
            {lines.map((l, i) => (
              <div
                className={`logrow ${TONE[l.level] || ""}`}
                key={`${l.ts}-${i}`}
              >
                <span className="lt" title={`${absTimeSec(l.ts)} · ${relTime(l.ts)}`}>
                  {shortDate(l.ts)}
                </span>
                <span className="ll">{l.level}</span>
                <span>
                  {l.msg}
                  {l.count && l.count > 1 && (
                    <span className="log-count" title={l.first_ts && l.first_ts !== l.ts ? `Repeated ${l.count} times in this window, first ${absTimeSec(l.first_ts)}` : "Repeated lines collapsed"}>
                      {" "}×{l.count}{l.first_ts && l.first_ts !== l.ts ? ` · ${clockTime(l.first_ts)}–${clockTime(l.ts)}` : ""}
                    </span>
                  )}
                </span>
              </div>
            ))}
          </div>
        ) : (
          <Empty>
            No log lines match in the latest 250.{" "}
            {(q || level) && (
              <button type="button" className="row-link"
                onClick={() => { setQ(""); setLevel(""); }}>
                Clear search and level
              </button>
            )}
          </Empty>
        )}
      </Card>
    </>
  );
}
