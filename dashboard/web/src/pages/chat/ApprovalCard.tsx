import { useEffect, useState } from "react";
import { Hand } from "lucide-react";
import { api, errorMessage } from "../../lib/api";
import type { ChatEvent } from "./types";

export type Approval = {
  id: string;
  tool: string;
  title: string;
  detail: string;
  reason: string;
  canAlways: boolean;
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
  always: "Allowed — won't ask again for this",
  deny: "Denied",
  timeout: "Expired — denied automatically",
};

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
      role="alertdialog"
      aria-label={`Approval requested: ${approval.title}`}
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
          <span className="approval-countdown" title="Auto-denies when this runs out">
            {countdown}
          </span>
        )}
      </div>
      {approval.detail && (
        <pre className="approval-detail">{approval.detail}</pre>
      )}
      {shownDecision ? (
        <div className="approval-decision">
          {DECISION_LABEL[shownDecision] || shownDecision}
        </div>
      ) : (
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
      )}
      {error && <div className="approval-error">{error}</div>}
    </div>
  );
}
