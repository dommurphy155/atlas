import { useEffect } from "react";

/**
 * Unconfigured-state screen. First-admin creation happens ONLY in the
 * setup wizard on the local console (wizard -> dashboard_setup.
 * ensure_admin) before the dashboard is started/exposed — there is
 * deliberately no HTTP path that accepts a first password, and no
 * setup-token dance. This screen just polls status and proceeds to
 * login once the wizard has configured the admin.
 */
export default function Setup({ onDone }: { onDone: () => void }) {
  useEffect(() => {
    const timer = setInterval(() => {
      fetch("/api/auth/status", { credentials: "include" })
        .then((r) => (r.ok ? r.json() : null))
        .then((s) => {
          if (s?.configured) onDone();
        })
        .catch(() => {});
    }, 3000);
    return () => clearInterval(timer);
  }, [onDone]);

  return (
    <div className="auth-wrap">
      <div className="auth-card">
        <div className="auth-logo">
          <div className="brand-mark">A</div>
          <div className="auth-title">Welcome to Atlas</div>
        </div>
        <div className="auth-sub">
          Atlas is not configured yet. Run the setup wizard on this machine
          to create your administrator password — it happens before the
          dashboard is exposed anywhere, so there is nothing to enter here.
        </div>
        <div className="hint" style={{ marginBottom: 12 }}>
          On the server run <span className="mono">atlas install</span> (npm){" "}
          or <span className="mono">./install.sh</span> (GitHub) and choose{" "}
          <strong>Configure the dashboard now</strong>. This page continues
          automatically once setup completes.
        </div>
        <div className="skeleton" style={{ height: 18 }} aria-busy="true" />
      </div>
    </div>
  );
}
