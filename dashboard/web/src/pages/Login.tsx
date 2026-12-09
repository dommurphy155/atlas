import { useState } from "react";
import { api, errorMessage, asApiError } from "../lib/api";

export default function Login({ onDone }: { onDone: () => void }) {
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [needs2fa, setNeeds2fa] = useState(false);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit() {
    setErr("");
    setBusy(true);
    try {
      await api.login(needs2fa ? { password, code } : { password });
      onDone();
    } catch (e: unknown) {
      // 428 = password accepted, second factor required. Branch on the HTTP
      // status (api.ts attaches it), not on message text.
      const apiErr = asApiError(e);
      if (apiErr.status === 428 || /second factor/i.test(apiErr.message)) {
        setNeeds2fa(true);
        setErr("");
      } else {
        setErr(errorMessage(e));
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="auth-wrap">
      <form
        className="auth-card"
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <div className="auth-logo">
          <div className="brand-mark">A</div>
          <div className="auth-title">Atlas</div>
        </div>
        <div className="auth-sub">
          {needs2fa
            ? "Enter the 6-digit code from your authenticator."
            : "Enter your password to access the control centre."}
        </div>
        {err && (
          <div className="form-error" role="alert">
            {err}
          </div>
        )}
        <div className="field">
          <label htmlFor="login-password">Password</label>
          <input
            id="login-password"
            className="input"
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && submit()}
            autoFocus={!needs2fa}
            disabled={needs2fa}
          />
        </div>
        {needs2fa && (
          <div className="field">
            <label htmlFor="login-code">Authentication code</label>
            <input
              id="login-code"
              className="input"
              inputMode="numeric"
              autoComplete="one-time-code"
              value={code}
              onChange={(e) => setCode(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && submit()}
              autoFocus
            />
          </div>
        )}
        <button
          className="btn btn-primary btn-block"
          type="submit"
          disabled={busy || !password || (needs2fa && !code)}
        >
          {busy ? "Signing in…" : "Sign in"}
        </button>
      </form>
    </div>
  );
}
