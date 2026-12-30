import { useEffect, useRef, useState } from "react";
import { Check, ChevronDown, Copy, Hand, Maximize2, Minimize2 } from "lucide-react";
import { api, errorMessage } from "../../lib/api";
import type { ChatEvent } from "./types";

export type Approval = {
  id: string;
  tool: string;
  title: string;
  detail: string;
  reason: string;
  canAlways: boolean;
  scope: string;
  expiresAt: number; // epoch seconds, 0 = unknown
  decision: string; // "" pending | allow | always | deny | timeout
};

/* Fold approval_request / approval_decision events (live frames and
   persisted transcript alike) into the current approval list, oldest
   first. A request with no decision is still pending server-side
   until its expiry, so a reload mid-approval re-shows the card. */
export function approvalsFromEvents(events: ChatEvent[]): Approval[] {
  const byId = new Map<string, Approval>();
  const order: string[] = [];
  for (const ev of events) {
    if (ev.kind === "approval_request") {
      let meta: Record<string, unknown> = {};
      try {
        meta = JSON.parse(ev.meta || "{}") as Record<string, unknown>;
      } catch {
        /* frame fields below still carry the essentials */
      }
      const id = String(meta.approval_id || ev.text || ev.id || "");
      if (!id || byId.has(id)) continue;
      byId.set(id, {
        id,
        tool: String(meta.tool || ev.name || "tool"),
        title: String(meta.title || ev.name || "Approval requested"),
        detail: String(meta.detail || ""),
        reason: String(meta.reason || ""),
        canAlways: Boolean(meta.can_always),
        scope: String(meta.scope || ""),
        expiresAt: Number(meta.expires_at || 0),
        decision: "",
      });
      order.push(id);
    } else if (ev.kind === "approval_decision") {
      let meta: Record<string, unknown> = {};
      try {
        meta = JSON.parse(ev.meta || "{}") as Record<string, unknown>;
      } catch {
        /* fall through to event fields */
      }
      const id = String(meta.approval_id || ev.text || "");
      const existing = byId.get(id);
      if (existing) {
        existing.decision = String(meta.decision || ev.status || "deny");
      }
    }
  }
  return order.map((id) => byId.get(id) as Approval);
}

const DECISION_LABEL: Record<string, string> = {
  allow: "Allowed once",
  always: "Allowed — remembered for this exact action (Security → Remembered approvals)",
  remembered: "Allowed by remembered rule",
  deny: "Denied",
  timeout: "Expired — denied automatically",
};


/* Long commands (60-line heredocs) must never become a wall of text
   that pushes the composer away: capped scrollable box, explicit
   scroll hint with line count, expand to a larger still-capped box,
   copy-full. Shared by solo + Multi-Chat cards. */
export function ApprovalDetail({ detail }: { detail: string }) {
  const ref = useRef<HTMLPreElement>(null);
  const [overflows, setOverflows] = useState(false);
  const [atBottom, setAtBottom] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [copied, setCopied] = useState(false);
  const lines = detail ? detail.split("\n").length : 0;

  function measure() {
    const el = ref.current;
    if (!el) return;
    setOverflows(el.scrollHeight > el.clientHeight + 4);
    setAtBottom(el.scrollTop + el.clientHeight >= el.scrollHeight - 4);
  }
  useEffect(() => {
    measure();
    const t = setTimeout(measure, 60);
    window.addEventListener("resize", measure);
    return () => {
      clearTimeout(t);
      window.removeEventListener("resize", measure);
    };
  }, [detail, expanded]);

  if (!detail) return null;
  return (
    <div className="approval-detail-wrap">
      <pre
        ref={ref}
        className={`approval-detail ${expanded ? "expanded" : ""}`}
        onScroll={measure}
        tabIndex={0}
        aria-label={`Full command, ${lines} lines`}
      >
        {detail}
      </pre>
      <div className="approval-detail-bar">
        {overflows && !atBottom ? (
          <span className="approval-detail-hint">
            <ChevronDown size={12} strokeWidth={2} aria-hidden="true" />
            Scroll to see full command · {lines} lines
          </span>
        ) : (
          <span className="approval-detail-hint muted">
            {lines > 1 ? `${lines} lines` : ""}
          </span>
        )}
        <span className="approval-detail-tools">
          <button
            type="button"
            className="approval-detail-btn"
            title="Copy full command"
            aria-label="Copy full command"
            onClick={() => {
              void navigator.clipboard?.writeText(detail).then(() => {
                setCopied(true);
                setTimeout(() => setCopied(false), 1600);
              });
            }}
          >
            {copied ? <Check size={13} /> : <Copy size={13} />}
            {copied ? "Copied" : "Copy"}
          </button>
          {overflows && (
            <button
              type="button"
              className="approval-detail-btn"
              aria-expanded={expanded}
              onClick={() => setExpanded((v) => !v)}
            >
              {expanded ? <Minimize2 size={13} /> : <Maximize2 size={13} />}
              {expanded ? "Shrink" : "Expand"}
            </button>
          )}
        </span>
      </div>
    </div>
  );
}

export default function ApprovalCard({
  sessionId,
  approval,
}: {
  sessionId: string;
  approval: Approval;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [localDecision, setLocalDecision] = useState("");
  const [now, setNow] = useState(() => Date.now() / 1000);

  const decision = approval.decision || localDecision;
  const expired =
    !decision && approval.expiresAt > 0 && now >= approval.expiresAt;
  const shownDecision = decision || (expired ? "timeout" : "");

  useEffect(() => {
    if (shownDecision || !approval.expiresAt) return;
    const t = setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => clearInterval(t);
  }, [shownDecision, approval.expiresAt]);

  async function decide(d: "allow" | "always" | "deny") {
    setBusy(true);
    setError("");
    try {
      await api.chatApprovalDecision(sessionId, approval.id, d);
      setLocalDecision(d);
    } catch (e) {
      // 404 = already resolved/expired server-side; the decision frame
      // (or transcript reload) will settle the card.
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  const remaining = Math.max(0, Math.round(approval.expiresAt - now));
  const countdown =
    remaining >= 60
      ? `${Math.floor(remaining / 60)}m ${String(remaining % 60).padStart(2, "0")}s`
      : `${remaining}s`;

  return (
    <div
      className={`approval-card ${shownDecision ? "resolved" : ""}`}
      role="group"
      aria-live={shownDecision ? "polite" : "assertive"}
      aria-atomic="true"
      data-approval-pending={shownDecision ? undefined : "true"}
      tabIndex={-1}
      aria-label={`Approval requested: ${approval.title}. Press Tab to reach Allow once or Deny.`}
    >
      <div className="approval-head">
        <span className="approval-ic">
          <Hand size={16} strokeWidth={1.75} />
        </span>
        <div className="approval-titlewrap">
          <div className="approval-title">{approval.title}</div>
          {approval.reason && (
            <div className="approval-reason">{approval.reason}</div>
          )}
        </div>
        {!shownDecision && approval.expiresAt > 0 && (
          <span className="approval-countdown" aria-hidden="true" title="Auto-denies when this runs out">
            {countdown}
          </span>
        )}
      </div>
      <ApprovalDetail detail={approval.detail} />
      {shownDecision ? (
        <div className="approval-decision">
          {DECISION_LABEL[shownDecision] || shownDecision}
        </div>
      ) : (
        <>
        {approval.canAlways && approval.scope && (
          <div className="approval-scope">{approval.scope}</div>
        )}
        <div className="approval-actions">
          <button
            type="button"
            className="approval-btn primary"
            disabled={busy}
            onClick={() => decide("allow")}
          >
            Allow once
          </button>
          {approval.canAlways && (
            <button
              type="button"
              className="approval-btn"
              disabled={busy}
              onClick={() => decide("always")}
            >
              Don't ask again
            </button>
          )}
          <button
            type="button"
            className="approval-btn danger"
            disabled={busy}
            onClick={() => decide("deny")}
          >
            Deny
          </button>
        </div>
        </>
      )}
      {error && <div className="approval-error" role="alert">{error}</div>}
    </div>
  );
}
