import { useEffect, useRef, useState } from "react";
import { Check, ChevronDown, Copy, Hand, Maximize2, Minimize2 } from "lucide-react";
import { api, errorMessage } from "../../lib/api";
import type { ChatEvent } from "./types";
import { humanApprovalTitle, redactIds } from "./toolLabels";

export type Approval = {
  id: string;
  /** Every server id folded into this card: identical pending asks
   *  (same tool + action) dedupe into one card, and one decision
   *  settles all of them so no twin card pops up afterwards. */
  ids: string[];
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
      const tool = String(meta.tool || ev.name || "tool");
      // Detail is what the user is approving (command/diff/summary):
      // keep it whole, but ids/secrets inside it are redacted.
      const detail = redactIds(String(meta.detail || ""));
      const title = humanApprovalTitle(
        tool, String(meta.title || ev.name || "Approval requested"), detail);
      const reason = String(meta.reason || "");
      // Dedupe identical still-pending asks (same tool + action in
      // this session): fold the new id into the existing card. A
      // repeat ask after a decision is a new card, not a dupe.
      const dupe = order
        .map((k) => byId.get(k) as Approval)
        .find((a) => !a.decision && approvalDedupeKey(a) ===
          approvalDedupeKey({ tool, title, detail, reason }));
      if (dupe) {
        dupe.ids.push(id);
        byId.set(id, dupe);
        continue;
      }
      const approval: Approval = {
        id,
        ids: [id],
        tool,
        title,
        detail,
        reason,
        canAlways: Boolean(meta.can_always),
        scope: String(meta.scope || ""),
        expiresAt: Number(meta.expires_at || 0),
        decision: "",
      };
      byId.set(id, approval);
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

/** Identity of an approval ask for dedupe: same tool + same action. */
export function approvalDedupeKey(a: {
  tool: string; title: string; detail: string; reason?: string;
}): string {
  return [a.tool, a.title, a.detail, a.reason || ""].join("\u0000");
}

/** Cards to show: pending only. Resolved cards vanish immediately —
 *  never linger stacked while the turn continues — and a decision
 *  the user just tapped hides the card before the server frame
 *  lands (locallyResolved), so counts update instantly. */
export function pendingApprovals(
  approvals: Approval[],
  locallyResolved: ReadonlySet<string> = new Set(),
): Approval[] {
  return approvals.filter(
    (a) => !a.decision && !a.ids.some((id) => locallyResolved.has(id)));
}

export const APPROVAL_DECISION_NOTE: Record<string, string> = {
  allow: "Allowed once",
  always: "Allowed — remembered for this exact action",
  remembered: "Allowed by remembered rule",
  deny: "Denied",
  timeout: "Approval expired — denied automatically",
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
  denyLabel = "Deny",
  onResolved,
  onResolveFailed,
}: {
  sessionId: string;
  approval: Approval;
  denyLabel?: string;
  /** Called the instant the user decides (or the card expires):
   *  the parent hides the card + updates counts immediately. */
  onResolved?: (approval: Approval, decision: string) => void;
  /** Decision could not be delivered: parent restores the card. */
  onResolveFailed?: (approval: Approval, error: string) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [now, setNow] = useState(() => Date.now() / 1000);

  const expired =
    !approval.decision && approval.expiresAt > 0 && now >= approval.expiresAt;

  useEffect(() => {
    if (approval.decision || !approval.expiresAt) return;
    const t = setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => clearInterval(t);
  }, [approval.decision, approval.expiresAt]);

  // Expired cards vanish too (auto-deny), not linger as resolved.
  useEffect(() => {
    if (expired) onResolved?.(approval, "timeout");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [expired]);

  async function decide(d: "allow" | "always" | "deny") {
    if (busy) return;
    setBusy(true);
    setError("");
    // Vanish immediately; restored by the parent only if delivery
    // fails outright. Deduped twin ids all get the same decision.
    onResolved?.(approval, d);
    const results = await Promise.allSettled(
      approval.ids.map((id) => api.chatApprovalDecision(sessionId, id, d)));
    setBusy(false);
    if (results.every((r) => r.status === "rejected")) {
      const first = results[0] as PromiseRejectedResult;
      const msg = errorMessage(first.reason);
      setError(msg);
      onResolveFailed?.(approval, msg);
    }
  }

  // Resolved/expired cards render nothing — the brief note the
  // parent shows is the only trace in the transcript.
  if (approval.decision || expired) return null;

  const remaining = Math.max(0, Math.round(approval.expiresAt - now));
  const countdown =
    remaining >= 60
      ? `${Math.floor(remaining / 60)}m ${String(remaining % 60).padStart(2, "0")}s`
      : `${remaining}s`;

  return (
    <div
      className="approval-card"
      role="group"
      aria-live="assertive"
      aria-atomic="true"
      data-approval-pending="true"
      tabIndex={-1}
      aria-label={`Approval requested: ${approval.title}. Press Tab to reach Allow once or ${denyLabel}.`}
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
        {approval.expiresAt > 0 && (
          <span className="approval-countdown" aria-hidden="true" title="Auto-denies when this runs out">
            {countdown}
          </span>
        )}
      </div>
      <ApprovalDetail detail={approval.detail} />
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
            {denyLabel}
          </button>
        </div>
        </>
      {error && <div className="approval-error" role="alert">{error}</div>}
    </div>
  );
}
