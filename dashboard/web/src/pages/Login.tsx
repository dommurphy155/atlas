import { useEffect, useState } from "react";
import { Eye, EyeOff } from "lucide-react";
import { api, asApiError, errorMessage } from "../lib/api";

function fmtCountdown(s: number): string {
  if (s >= 3600) return `${Math.floor(s / 3600)}h ${Math.ceil((s % 3600) / 60)}m`;
  if (s >= 60) return `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`;
  return `${s}s`;
}

export default function Login({ onDone }: { onDone: () => void }) {
  const [password, setPassword] = useState("");
  const [show, setShow] = useState(false);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const [lockedFor, setLockedFor] = useState(0);
  const [forgotOpen, setForgotOpen] = useState(false);
  const [sessionEnded] = useState(() => {
    try { return sessionStorage.getItem("atlas.sessionEnded") === "1"; } catch { return false; }
  });

  // Restore lockout countdown on load/reload from the server —
  // a clean form during an active lockout just bounces (swarm4).
  useEffect(() => {
    api.status()
      .then((st) => {
        if (st.login_retry_after && st.login_retry_after > 0) {
          setLockedFor(st.login_retry_after);
          setErr("Too many attempts. Sign-in is paused to slow down guessing.");
        }
      })
      .catch(() => {});
  }, []);

  useEffect(() => {
    if (lockedFor <= 0) return;
    const t = setInterval(() => setLockedFor((v) => {
      if (v <= 1) {
        // Don't trust the local clock alone: re-ask the server.
        api.status()
          .then((st) => {
            if (st.login_retry_after && st.login_retry_after > 0)
              setLockedFor(st.login_retry_after);
            else setErr("");
          })
          .catch(() => setErr(""));
        return 0;
      }
      return v - 1;
    }), 1000);
    return () => clearInterval(t);
  }, [lockedFor > 0]);

  async function submit() {
    if (lockedFor > 0) return;
    setErr("");
    setBusy(true);
    try {
      await api.login({ password });
      try { sessionStorage.removeItem("atlas.sessionEnded"); } catch { /* ignore */ }
      onDone();
    } catch (e: unknown) {
      const retry = asApiError(e).retryAfter;
      if (retry) {
        setLockedFor(retry);
        setErr("Too many attempts. Sign-in is paused to slow down guessing.");
      } else {
        setErr(errorMessage(e) === "Invalid credentials"
          ? "That password doesn't match. Check caps lock, or use Show to see what you typed."
          : errorMessage(e));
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
          Enter the dashboard password you set during setup. There is no
          username — this is a single-admin dashboard.
        </div>
        {sessionEnded && !err && (
          <div className="form-error" role="status">
            Your session ended — you may have signed in elsewhere or hit the
            concurrent-session limit. Sign in again to continue where you were.
          </div>
        )}
        {err && (
          <div className="form-error" role="alert">
            {err}
            {lockedFor > 0 && (
              <> Try again in <strong>{fmtCountdown(lockedFor)}</strong>.</>
            )}
          </div>
        )}
        <div className="field">
          <label htmlFor="login-password">Password</label>
          <div className="password-row">
            <input
              id="login-password"
              className="input"
              type={show ? "text" : "password"}
              autoComplete="current-password"
              value={password}
              onChange={(e) => { setPassword(e.target.value); if (err && lockedFor <= 0) setErr(""); }}
              autoFocus
            />
            <button
              type="button"
              className="btn btn-ghost password-show"
              aria-pressed={show}
              aria-label={show ? "Hide password" : "Show password"}
              onClick={() => setShow((v) => !v)}
            >
              {show ? <EyeOff size={16} /> : <Eye size={16} />}
              {show ? "Hide" : "Show"}
            </button>
          </div>
        </div>
        <button
          className="btn btn-primary btn-block"
          type="submit"
          disabled={busy || !password || lockedFor > 0}
        >
          {busy
            ? "Signing in…"
            : lockedFor > 0
              ? `Wait ${fmtCountdown(lockedFor)}`
              : "Sign in"}
        </button>
        <button
          type="button"
          className="auth-forgot"
          aria-expanded={forgotOpen}
          onClick={() => setForgotOpen((v) => !v)}
        >
          Forgot your password?
        </button>
        {forgotOpen && (
          <div className="hint auth-forgot-body">
            There is no email reset — Atlas never had your email. On the
            machine running Atlas, run{" "}
            <span className="mono">atlas dashboard change-password</span>{" "}
            in a terminal, then sign in with the new password. Anyone with
            shell access to that machine can do this, which is why the
            reset lives there and not on this page.
          </div>
        )}
      </form>
    </div>
  );
}
