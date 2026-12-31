import { useEffect, useState } from "react";
import { api, errorMessage, type SecurityResult } from "../lib/api";
import { Card, PageHead, Badge, Empty, KV, Modal, LoadError, ago } from "../components/ui";
import { absTime, absTimeSec, isoTime } from "../lib/dates";
import { AlertTriangle, Check } from "lucide-react";
import { useToast } from "../components/Toast";
import ApprovalRules from "./ApprovalRules";

export default function Security() {
  const [d, setD] = useState<SecurityResult | null>(null);
  const [err, setErr] = useState("");
  const [modal, setModal] = useState<null | "password" | "revoke" | { revokeOne: string }>(null);
  const [next, setNext] = useState("");
  const [confirm, setConfirm] = useState("");
  const [busy, setBusy] = useState(false);
  const toast = useToast();

  async function load() {
    try {
      setD(await api.security());
      setErr("");
    } catch (e: unknown) {
      setErr(errorMessage(e));
    }
  }
  useEffect(() => {
    load();
  }, []);

  async function submit() {
    setBusy(true);
    try {
      if (modal === "password") {
        const r = await api.changePassword("", next);
        toast(
          `Password changed — ${r.revoked_sessions} other sessions revoked`,
        );
      } else if (modal && typeof modal === "object") {
        // Per-session revoke exists: POST /security/sessions/revoke
        // with the 8-char prefix the list shows; backend refuses the
        // current session, so that row gets no button.
        await api.revokeSessions(modal.revokeOne);
        toast("Session revoked");
      } else {
        const r = await api.revokeSessions();
        toast(`Revoked ${r.revoked} session(s)`);
      }
      setModal(null);
      setNext("");
      await load();
    } catch (e: unknown) {
      toast(errorMessage(e), "bad");
    } finally {
      setBusy(false);
    }
  }

  if (err && !d) return <LoadError message={err} onRetry={load} />;
  if (!d)
    return (
      <div role="status" aria-label="Loading security">
        <div className="hint" style={{ marginBottom: 10 }}>Loading security — checking sessions and the audit chain…</div>
        <div className="skeleton" style={{ height: 420 }} aria-hidden="true" />
      </div>
    );

  const sessions = d.sessions || [];
  const liveSessions = sessions.filter((s) => !s.revoked);
  const endedSessions = sessions.filter((s) => s.revoked);
  const current = d.current;
  const chainOk = d.audit_chain_ok !== false;
  const chainUnconfigured = d.audit_chain_state === "unconfigured";
  const chainAnchorInvalid = d.audit_chain_state === "anchor_invalid";
  // Entries written before the sealing key was configured: recorded
  // but unverifiable. The sealed segment since verifies — that is a
  // plain-English caveat, not a tampering alarm.
  const chainLegacy = d.audit_chain_state === "legacy_unkeyed";
  const chainBroken = !chainOk && !chainUnconfigured && !chainLegacy;

  return (
    <>
      <PageHead
        title="Security"
        sub="password, sessions and the administrative audit trail"
        actions={
          <>
            <button
              className="btn"
              onClick={() => {
                setModal("revoke");
              }}
            >
              Revoke other sessions
            </button>
            <button
              className="btn btn-primary"
              onClick={() => {
                setModal("password");
                          setNext("");
              }}
            >
              Change password
            </button>
          </>
        }
      />

      {/* P0-3: a failed audit seal is a top-of-page alert, not a table
          row below the fold. Unconfigured is not an alarm. */}
      {(chainBroken || chainAnchorInvalid) && (
        <div className="form-error" style={{ marginBottom: 12 }} role="alert">
          <AlertTriangle size={15} strokeWidth={1.75} aria-hidden="true" style={{ verticalAlign: "-2px", marginRight: 6 }} />
          <strong>{chainAnchorInvalid ? "Audit anchor unreadable." : "Audit chain check failed."}</strong>{" "}
          {chainAnchorInvalid
            ? "Atlas cannot prove the newest audit entries were not cut off. See the Audit trail below for what to check."
            : "The audit history no longer seals correctly — treat the trail below as unreliable until you know why. Check for recent restores first; if none, rotate your password."}
        </div>
      )}

      <div className="grid grid-2">
        <Card
          title="Active sessions"
          sub={`${liveSessions.length} live of max 5 concurrent · ${sessions.length} recorded (${endedSessions.length} ended) — signing in beyond 5 ends the oldest live session`}
        >
          {sessions.length ? (
            <table className="table stack-table">
              <thead>
                <tr>
                  <th>Session</th>
                  <th className="col-hide-sm">IP</th>
                  <th>Last seen</th>
                  <th>State</th>
                  <th className="num">Action</th>
                </tr>
              </thead>
              <tbody>
                {liveSessions.map((s) => (
                  <tr key={s.id}>
                    <td style={{ fontSize: 12 }}>
                      {(s.id || "").slice(0, 8) === current ? "This device" : "Other session"}
                      <div className="mono" style={{ fontSize: 11, color: "var(--text-3)" }}>
                        {(s.id || "").slice(0, 8)}
                      </div>
                    </td>
                    <td
                      className="mono col-hide-sm"
                      style={{ fontSize: 11, color: "var(--text-3)" }}
                    >
                      {s.ip || "—"}
                    </td>
                    <td style={{ color: "var(--text-3)" }}>
                      {ago(s.last_seen)}
                    </td>
                    <td>
                      <Badge tone={s.revoked ? "bad" : "ok"}>
                        {s.revoked ? "revoked" : "active"}
                      </Badge>
                    </td>
                    <td className="num">
                      {(s.id || "").slice(0, 8) === current ? (
                        <span className="hint">current</span>
                      ) : (
                        <button className="btn btn-sm btn-danger" disabled={busy}
                          onClick={() => setModal({ revokeOne: (s.id || "").slice(0, 8) })}>
                          Revoke
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : null}
          {sessions.some((s) => s.revoked) && (
            <details style={{ marginTop: 10 }}>
              <summary style={{ cursor: "pointer", color: "var(--text-3)", fontSize: 12.5 }}>
                {endedSessions.length} revoked / ended sessions
              </summary>
              <div className="hint" style={{ marginTop: 6 }}>
                Ended by sign-out, password change, or the 5-session limit
                (oldest ends first when a new sign-in would exceed it).
              </div>
            </details>
          )}
          {!sessions.length && <Empty>No sessions</Empty>}
        </Card>

        <Card title="Account">
          <KV
            rows={[
              ["Role", "administrator (only account)"],
              ["Password storage", "hashed with argon2id — never stored in plain text"],
              ["Session cookie", "not readable by page scripts (HttpOnly, SameSite=Strict)"],
              ["Cross-site protection", "every change needs a token only this dashboard can read"],
              ["Login lockout", "after repeated failures: 5 → 15 min, 10 → 1 hour, 20 → 24 hours"],
              ["Max sessions", "5 signed in at once"],
              ["Password history", "your last 5 passwords cannot be reused"],
              [
                "Audit chain",
                chainUnconfigured
                  ? "not set up (optional)"
                  : chainAnchorInvalid
                    ? "anchor file unreadable"
                    : chainLegacy
                      ? `sealed entries verified; ${d.audit_chain_unkeyed_count ?? "early"} pre-key entr${d.audit_chain_unkeyed_count === 1 ? "y" : "ies"} unverifiable`
                      : chainOk
                        ? "verified"
                        : "check failed — see below",
              ],
              ["Setup", "closed (admin exists)"],
            ]}
          />
          <div className="hint" style={{ marginTop: 12 }}>
            The dashboard has no default credentials. The first password set
            claims the administrator slot and setup closes permanently.
          </div>
        </Card>
      </div>

      <ApprovalRules />

      <Card
        title="Audit trail"
        sub="who did what in this dashboard, newest first"
        style={{ marginTop: 12 }}
      >
        {chainUnconfigured && (
          <div className="hint" style={{ marginBottom: 12 }}>
            The audit log below is recorded normally. Optional extra: set{" "}
            <span className="mono">DASHBOARD_AUDIT_HMAC_KEY</span> in the
            dashboard environment and restart to make it tamper-evident —
            each entry then cryptographically seals the one before it, so
            edited or deleted history is detectable. Nothing is wrong
            until you choose to turn that on.
          </div>
        )}
        {/* Unconfigured chain reports ok=false (fail-closed backend)
            but that is "not set up", never a tampering alarm. */}
        {(chainBroken || chainAnchorInvalid) && (
          <div className="form-error" style={{ marginBottom: 12 }} role="alert">
            <AlertTriangle size={14} strokeWidth={1.75} aria-hidden="true" style={{ verticalAlign: "-2px", marginRight: 6 }} />
            {chainAnchorInvalid
              ? "The audit anchor file cannot be read, so Atlas cannot prove the newest entries were not cut off. This usually means a restore, a moved data folder, or disk trouble — not necessarily an attack. Restore data/audit_anchor.json from backup, or check the dashboard log."
              : "The audit history no longer seals correctly: an entry was edited, deleted, or restored from an older backup. Treat the trail below as unreliable until you know which. Check for recent restores first; if none, assume someone with disk access changed it and rotate your password."}
          </div>
        )}
        {chainLegacy && (
          <div className="hint" style={{ marginBottom: 12 }}>
            Entries written before the audit sealing key was configured
            {d.audit_chain_legacy_until
              ? ` (up to #${d.audit_chain_legacy_until})`
              : ""}{" "}
            cannot be verified — they were recorded unsealed, so Atlas
            cannot prove they were not edited.{" "}
            {d.audit_chain_verified_from
              ? `Entries from #${d.audit_chain_verified_from} onward are sealed and verify correctly, and nothing has been cut off the end.`
              : "No sealed entries yet; new entries seal from now on."}{" "}
            This is expected after turning sealing on for an existing
            install, not evidence of tampering.
          </div>
        )}
        {chainOk && !chainUnconfigured && !chainAnchorInvalid && !chainLegacy && (
          <div className="hint" style={{ marginBottom: 8 }}>
            <Check size={13} strokeWidth={1.75} aria-hidden="true" style={{ verticalAlign: "-2px", marginRight: 4 }} />
            Audit chain verified — history seals correctly, nothing edited or removed.
          </div>
        )}
        {d.audit?.length ? (
          <div className="table-wrap" style={{ maxHeight: 420 }}>
            <table className="table stack-table">
              <thead>
                <tr>
                  <th>Time</th>
                  <th>Event</th>
                  <th>Actor</th>
                  <th>IP</th>
                  <th>Detail</th>
                </tr>
              </thead>
              <tbody>
                {d.audit.map((a, i: number) => (
                  <tr key={i}>
                    <td
                      className="mono"
                      style={{ fontSize: 11, color: "var(--text-3)" }}
                    >
                      <time dateTime={isoTime(a.ts)} title={absTimeSec(a.ts)}>{absTime(a.ts)}</time>
                    </td>
                    <td>
                      <span
                        style={{
                          textTransform: "capitalize",
                          color: a.event.includes("fail")
                            ? "var(--bad)"
                            : undefined,
                        }}
                      >
                        {a.event.replace(/_/g, " ")}
                      </span>
                    </td>
                    <td className="mono" style={{ fontSize: 11 }}>
                      {a.actor || "—"}
                    </td>
                    <td
                      className="mono"
                      style={{ fontSize: 11, color: "var(--text-3)" }}
                    >
                      {a.ip || "—"}
                    </td>
                    <td className="audit-detail" style={{ color: "var(--text-3)", fontSize: 11 }}>
                      {a.detail || ""}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <Empty>No audit events yet</Empty>
        )}
      </Card>

      {modal && (
        <Modal
          title={
            modal === "password" ? "Change password" : typeof modal === "object" ? "Revoke this session" : "Revoke other sessions"
          }
          onClose={() => setModal(null)}
          actions={
            <>
              <button className="btn" onClick={() => setModal(null)}>
                Cancel
              </button>
              <button
                className="btn btn-primary"
                disabled={
                  busy ||
                  (modal === "password" ? next.length < 8 || next !== confirm : false)
                }
                onClick={submit}
              >
                {busy ? "Working…" : modal === "password" ? "Change" : "Revoke"}
              </button>
            </>
          }
        >
          {modal === "password" ? (
            <>
              <div className="field">
                <label htmlFor="sec-new-password">New password</label>
                <input
                  id="sec-new-password"
                  className="input"
                  type="password"
                  value={next}
                  onChange={(e) => setNext(e.target.value)}
                  autoComplete="new-password"
                />
                <div className="hint">
                  At least 8 characters. Cannot reuse last 5 passwords. Other
                  sessions are revoked.
                </div>
                {next && next.length < 8 && <div className="form-error">New password is {next.length}/8 characters minimum.</div>}
              </div>
              <div className="field">
                <label htmlFor="sec-confirm-password">Confirm new password</label>
                <input id="sec-confirm-password" className="input" type="password"
                  value={confirm} onChange={(e) => setConfirm(e.target.value)}
                  autoComplete="new-password" aria-invalid={!!confirm && confirm !== next} />
                {confirm && confirm !== next && <div className="form-error">Passwords don’t match yet.</div>}
              </div>
            </>
          ) : (
            <p style={{ fontSize: 12, color: "var(--text-2)" }}>
              {typeof modal === "object"
                ? <>Session <span className="mono">{modal.revokeOne}</span> is revoked and that device is signed out. You stay signed in here.</>
                : "Every session except the one you are using is revoked. You stay signed in."}
            </p>
          )}
        </Modal>
      )}
    </>
  );
}
