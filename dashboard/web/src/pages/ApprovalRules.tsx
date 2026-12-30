import { useEffect, useState } from "react";
import { api, errorMessage, type ApprovalRule } from "../lib/api";
import { Card, Empty, absTime, ago } from "../components/ui";
import { useToast } from "../components/Toast";

/* Remembered approvals: every "Don't ask again" rule, explicit scope,
   expiry, last use, revoke. Rules are exact-action + agent + tool +
   folder, 30-day expiry; dangerous commands are never remembered. */
export default function ApprovalRules() {
  const [rules, setRules] = useState<ApprovalRule[] | null>(null);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState("");
  const toast = useToast();

  async function load() {
    try {
      const r = await api.approvalRules();
      setRules(r.rules || []);
      setErr("");
    } catch (e: unknown) {
      setErr(errorMessage(e));
    }
  }
  useEffect(() => {
    void load();
  }, []);

  async function revoke(id: string) {
    setBusy(id);
    try {
      await api.approvalRuleRevoke(id);
      toast("Rule revoked — Atlas will ask again");
      await load();
    } catch (e: unknown) {
      toast(errorMessage(e), "bad");
    } finally {
      setBusy("");
    }
  }

  async function clearAll() {
    setBusy("all");
    try {
      const r = await api.approvalRulesClear();
      toast(`Cleared ${r.cleared} remembered rule(s)`);
      await load();
    } catch (e: unknown) {
      toast(errorMessage(e), "bad");
    } finally {
      setBusy("");
    }
  }

  return (
    <Card
      title="Remembered approvals"
      sub="“Don't ask again” rules — exact action, one agent, one folder, 30-day expiry. Dangerous commands are never remembered."
      style={{ marginBottom: 12 }}
    >
      {err && <div className="form-error" role="alert">{err}</div>}
      {rules === null && !err && <div className="hint" role="status">Loading rules…</div>}
      {rules !== null && rules.length === 0 && (
        <Empty>
          No remembered rules. Tap “Don't ask again” on an approval card
          and it will appear here, ready to revoke.
        </Empty>
      )}
      {rules !== null && rules.length > 0 && (
        <>
          <table className="table stack-table">
            <thead>
              <tr>
                <th>Allows</th>
                <th>Scope</th>
                <th>Expires</th>
                <th>Last used</th>
                <th><span className="sr-only">Actions</span></th>
              </tr>
            </thead>
            <tbody>
              {rules.map((r) => (
                <tr key={r.id}>
                  <td>
                    <div className="mono" style={{ wordBreak: "break-word" }}>
                      {r.detail || r.pattern.join(" ")}
                    </div>
                    <div className="hint">
                      {r.agent} · {r.tool} · exact action only
                    </div>
                  </td>
                  <td className="mono">{r.cwd || "—"}</td>
                  <td>{absTime(r.expires_at)}</td>
                  <td>
                    {r.last_used
                      ? `${ago(r.last_used)} (${r.use_count}×)`
                      : "never"}
                  </td>
                  <td>
                    <button
                      type="button"
                      className="btn"
                      disabled={busy === r.id}
                      aria-label={`Revoke rule allowing ${r.detail || r.pattern.join(" ")} for ${r.agent} in ${r.cwd || "any folder"}`}
                      onClick={() => void revoke(r.id)}
                    >
                      Revoke
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <div style={{ marginTop: 10 }}>
            <button
              type="button"
              className="btn"
              disabled={busy === "all"}
              onClick={() => void clearAll()}
            >
              Clear all rules
            </button>
          </div>
        </>
      )}
    </Card>
  );
}
