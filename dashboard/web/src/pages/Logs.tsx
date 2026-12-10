import { useCallback, useEffect, useRef, useState } from "react";
import { api, errorMessage, type LogLine } from "../lib/api";
import { usePolling } from "../lib/usePolling";
import { useLiveSocket } from "../lib/useLiveSocket";
import { Card, PageHead, Empty, clock } from "../components/ui";
import { useToast } from "../components/Toast";

const TONE: Record<string, string> = {
  ERROR: "err",
  WARNING: "warn",
  SUCCESS: "ok",
};

export default function Logs() {
  const [lines, setLines] = useState<LogLine[]>([]);
  const [level, setLevel] = useState("");
  const [q, setQ] = useState("");
  const [live, setLive] = useState(true);
  const [err, setErr] = useState("");
  const box = useRef<HTMLDivElement>(null);
  const toast = useToast();

  const load = useCallback(async () => {
    try {
      const r = await api.logs(level, q, 250);
      setLines(r.lines || []);
      setErr("");
    } catch (e: unknown) {
      setErr(errorMessage(e));
    }
  }, [level, q]);
  // Fetch on level change immediately; q is debounced so typing doesn't
    // fire an effect fetch AND a poll fetch per keystroke.
    useEffect(() => {
      void load();
    }, [live, level, load]);
    useEffect(() => {
      const t = window.setTimeout(() => void load(), 350);
      return () => window.clearTimeout(t);
    }, [q, load]);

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
        title="Logs & Diagnostics"
        sub="proxy log tail — secrets are redacted before they reach this page"
        actions={
          <>
            <input
              className="input"
              style={{ width: 200, padding: "3px 8px", fontSize: 12 }}
              placeholder="search text"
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
              {["DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR"].map((l) => (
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
        sub={`${lines.length} ${lines.length === 1 ? "line" : "lines"}`}
        link={
          <button
            type="button"
            className="card-link btn-ghost"
            onClick={async () => {
              const txt = lines
                .map((l) => `${clock(l.ts)} ${l.level} ${l.msg}`)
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
                <span className="lt">{clock(l.ts)}</span>
                <span className="ll">{l.level}</span>
                <span>{l.msg}</span>
              </div>
            ))}
          </div>
        ) : (
          <Empty>No log lines match</Empty>
        )}
      </Card>
    </>
  );
}
