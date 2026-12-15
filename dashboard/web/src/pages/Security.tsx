import { useEffect, useState } from "react";
import { api, errorMessage, type SecurityResult } from "../lib/api";
import { Card, PageHead, Badge, Empty, KV, Modal, LoadError, ago } from "../components/ui";
import { absTime, absTimeSec, isoTime } from "../lib/dates";
import { AlertTriangle, Check } from "lucide-react";
import { useToast } from "../components/Toast";

export default function Security() {
  const [d, setD] = useState<SecurityResult | null>(null);
  const [err, setErr] = useState("");
  const [modal, setModal] = useState<null | "password" | "revoke">(null);
  const [cur, setCur] = useState("");
  const [next, setNext] = useState("");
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
        const r = await api.changePassword(cur, next);
        toast(
          `Password changed — ${r.revoked_sessions} other sessions revoked`,
        );
      } else {
        const r = await api.revokeSessions();
        toast(`Revoked ${r.revoked} session(s)`);
      }
      setModal(null);
      setCur("");
      setNext("");
      await load();
    } catch (e: unknown) {
      toast(errorMessage(e), "bad");
    } finally {
      setBusy(false);
    }
  }

  if (err && !d) return <LoadError message={err} onRetry={load} />;
  if (!d) return <div className="skeleton" style={{ height: 420 }} />;

  const sessions = d.sessions || [];
  const current = d.current;
  const chainOk = d.audit_chain_ok !== false;
  const chainUnconfigured = d.audit_chain_state === "unconfigured";
  const chainAnchorInvalid = d.audit_chain_state === "anchor_invalid";

  return (
    <>
      <PageHead
        title="Security & Account"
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
                setCur("");
                setNext("");
              }}
            >
              Change password
            </button>
          </>
        }
      />

      <div className="grid grid-2">
        <Card
          title="Active sessions"
          sub={`${sessions.filter((s) => !s.revoked).length} live`}
        >
          {sessions.length ? (
            <table className="table">
              <thead>
                <tr>
                  <th>Session</th>
                  <th className="col-hide-sm">IP</th>
                  <th>Last seen</th>
                  <th>State</th>
                </tr>
              </thead>
              <tbody>
                {sessions.map((s) => (
                  <tr key={s.id}>
                    <td className="mono" style={{ fontSize: 11 }}>
                      {(s.id || "").slice(0, 8)}
                      {(s.id || "").slice(0, 8) === current && (
                        <span style={{ color: "var(--accent)", marginLeft: 6 }}>
                          this one
                        </span>
                      )}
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
                  </tr>
                ))}
              </tbody>
            </table>
          ) : (
            <Empty>No sessions</Empty>
          )}
        </Card>

        <Card title="Account">
          <KV
            rows={[
              ["Role", "administrator"],
              ["Password hashing", "argon2id"],
              ["Session cookie", "HttpOnly · SameSite=Strict"],
              ["CSRF", "double-submit token"],
              ["Login throttle", "exponential (5→15m, 10→1h, 20→24h)"],
              ["Max sessions", "5 concurrent"],
              ["Password history", "last 5 rejected"],
              [
                "Audit chain",
                chainUnconfigured
                  ? "UNCONFIGURED"
                  : chainAnchorInvalid
                    ? "ANCHOR INVALID"
                    : chainOk
                      ? "verified"
                      : "BROKEN",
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

      <Card
        title="Audit trail"
        sub="administrative events · HMAC-chained"
        style={{ marginTop: 12 }}
      >
        {(!chainOk || chainUnconfigured) && (
          <div className="form-error" style={{ marginBottom: 12 }} role="alert">
            <AlertTriangle size={14} strokeWidth={1.75} aria-hidden="true" style={{ verticalAlign: "-2px", marginRight: 6 }} />
            {chainAnchorInvalid
              ? "Audit anchor is unreadable — tail truncation cannot be ruled out. Restore data/audit_anchor.json from backup."
              : !chainOk
                ? "Audit chain integrity check failed — possible tampering detected."
                : "Audit chain is not configured — set DASHBOARD_AUDIT_HMAC_KEY to make the log tamper-evident."}
          </div>
        )}
        {chainOk && !chainUnconfigured && (
          <div className="hint" style={{ marginBottom: 8 }}>
            <Check size={13} strokeWidth={1.75} aria-hidden="true" style={{ verticalAlign: "-2px", marginRight: 4 }} />
            Audit chain verified
          </div>
        )}
        {d.audit?.length ? (
          <div className="table-wrap" style={{ maxHeight: 420 }}>
            <table className="table">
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
            modal === "password" ? "Change password" : "Revoke other sessions"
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
                  (modal === "password" ? !cur || !next : false)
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
                <label htmlFor="sec-current-password">Current password</label>
                <input
                  id="sec-current-password"
                  className="input"
                  type="password"
                  value={cur}
                  onChange={(e) => setCur(e.target.value)}
                  autoComplete="current-password"
                />
              </div>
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
              </div>
            </>
          ) : (
            <p style={{ fontSize: 12, color: "var(--text-2)" }}>
              Every session except the one you are using is revoked. You stay
              signed in.
            </p>
          )}
        </Modal>
      )}
    </>
  );
}
