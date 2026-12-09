import { useEffect, useState } from "react";
import { api } from "../lib/api";

export default function Setup({ onDone }: { onDone: () => void }) {
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [token, setToken] = useState("");
  const [needsToken, setNeedsToken] = useState(false);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);

  // The endpoint requires a setup token minted on the console. Ask for it up
  // front when none is waiting, rather than letting the submit 403.
  useEffect(() => {
    api
      .status()
      .then((s) => setNeedsToken(!s.setup_token_pending))
      .catch(() => setNeedsToken(true));
  }, []);

  async function complete() {
    setErr("");
    if (password !== confirm) return setErr("Passwords do not match");
    setBusy(true);
    try {
      await api.setupComplete({ password, token });
      setTimeout(onDone, 700);
    } catch (e: any) {
      setErr(e.message);
    } finally {
      setBusy(false);
    }
  }

  const ready = password && confirm && (!needsToken || token);

  return (
    <div className="auth-wrap">
      <form
        className="auth-card"
        onSubmit={(e) => {
          e.preventDefault();
          if (ready) void complete();
        }}
      >
        <div className="auth-logo">
          <div className="brand-mark">A</div>
          <div className="auth-title">Welcome to Atlas</div>
        </div>
        <div className="auth-sub">
          Set your administrator password. You'll use this to sign in.
        </div>
        {err && (
          <div className="form-error" role="alert">
            {err}
          </div>
        )}
        {needsToken && (
          <>
            <div className="hint" style={{ marginBottom: 12 }}>
              First run needs a one-time token. On the server run{" "}
              <span className="mono">atlas dashboard setup-token</span> and paste
              it below — it is valid for 15 minutes and single use.
            </div>
            <div className="field">
              <label htmlFor="setup-token">Setup token</label>
              <input
                id="setup-token"
                className="input mono"
                autoComplete="off"
                value={token}
                onChange={(e) => setToken(e.target.value)}
                placeholder="Paste the token from the server"
                autoFocus
              />
            </div>
          </>
        )}
        <div className="field">
          <label htmlFor="setup-password">Password</label>
          <input
            id="setup-password"
            className="input"
            type="password"
            autoComplete="new-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            placeholder="Choose a password"
            autoFocus={!needsToken}
          />
        </div>
        <div className="field">
          <label htmlFor="setup-confirm">Confirm password</label>
          <input
            id="setup-confirm"
            className="input"
            type="password"
            autoComplete="new-password"
            value={confirm}
            onChange={(e) => setConfirm(e.target.value)}
          />
        </div>
        <button
          className="btn btn-primary btn-block"
          type="submit"
          disabled={busy || !ready}
        >
          {busy ? "Creating…" : "Create password"}
        </button>
      </form>
    </div>
  );
}