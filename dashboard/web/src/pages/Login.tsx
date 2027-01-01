import { useEffect, useState } from "react";
import { Eye, EyeOff, ShieldCheck } from "lucide-react";
import { api, asApiError, errorMessage } from "../lib/api";
import atlasLogo from "../assets/atlas-logo.jpg";
import atlasLogo360 from "../assets/atlas-logo-360.jpg";
import atlasLogo720 from "../assets/atlas-logo-720.jpg";
import atlasLogo1024 from "../assets/atlas-logo-1024.jpg";
const atlasLogoSrcSet = `${atlasLogo360} 360w, ${atlasLogo720} 720w, ${atlasLogo1024} 1024w`;

function fmtCountdown(s: number): string {
  if (s >= 3600) return `${Math.floor(s / 3600)}h ${Math.ceil((s % 3600) / 60)}m`;
  if (s >= 60) return `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`;
  return `${s}s`;
}

export default function Login({ onDone }: { onDone: () => void }) {
  const [identifier, setIdentifier] = useState("");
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
      await api.login({ identifier: identifier.trim(), password });
      try { sessionStorage.removeItem("atlas.sessionEnded"); } catch { /* ignore */ }
      onDone();
    } catch (e: unknown) {
      const retry = asApiError(e).retryAfter;
      if (retry) {
        setLockedFor(retry);
        setErr("Too many attempts. Sign-in is paused to slow down guessing.");
      } else {
        setErr(errorMessage(e) === "Invalid credentials"
          ? "That email/username and password don't match. Check caps lock, or use Show to see what you typed."
          : errorMessage(e));
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="auth-wrap">
      <div className="auth-stars" aria-hidden="true" />
      <div className="auth-horizon" aria-hidden="true" />
      <div className="auth-main">
        <div className="auth-hero">
          <img className="auth-hero-logo" src={atlasLogo} srcSet={atlasLogoSrcSet} sizes="(max-width: 640px) 68vw, 300px" alt="" />
          <div className="auth-wordmark">ATLAS</div>
          <div className="auth-tagline">
            One proxy. <span>Any</span> coding agent.
          </div>
        </div>
      <form
        className="auth-form"
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <h1 className="auth-title">Welcome back</h1>
        <div className="auth-sub">
          Enter your email or username and password to continue.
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
          <label htmlFor="login-identifier">Email or username</label>
          <input
            id="login-identifier"
            className="input"
            type="text"
            autoComplete="username"
            autoCapitalize="none"
            autoCorrect="off"
            spellCheck={false}
            placeholder="you@example.com or admin"
            value={identifier}
            onChange={(e) => { setIdentifier(e.target.value); if (err && lockedFor <= 0) setErr(""); }}
            autoFocus
          />
        </div>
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
          className="btn auth-signin"
          type="submit"
          disabled={busy || !identifier.trim() || !password || lockedFor > 0}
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
            There is no email reset link. On the
            machine running Atlas, run{" "}
            <span className="mono">atlas dashboard change-password</span>{" "}
            in a terminal, then sign in with the new password. Anyone with
            shell access to that machine can do this, which is why the
            reset lives there and not on this page.
          </div>
        )}
        <div className="auth-note">
          <ShieldCheck size={18} aria-hidden="true" />
          <span>Single-admin dashboard.<br />Sign in with your email or username.</span>
        </div>
      </form>
      </div>
    </div>
  );
}
