import { useEffect, useState } from "react";
import { api, errorMessage } from "../lib/api";
import atlasLogo from "../assets/atlas-logo.png";
import atlasLogo360 from "../assets/atlas-logo-360.png";
import atlasLogo512 from "../assets/atlas-logo-512.png";
import atlasLogo720 from "../assets/atlas-logo-720.png";
const atlasLogoSrcSet = `${atlasLogo360} 360w, ${atlasLogo512} 512w, ${atlasLogo720} 720w`;

/**
 * Unconfigured-state screen. First-admin creation happens ONLY in the
 * setup wizard on the local console (wizard -> dashboard_setup.
 * ensure_admin) before the dashboard is started/exposed — there is
 * deliberately no HTTP path that accepts a first password, and no
 * setup-token dance. This screen just polls status and proceeds to
 * login once the wizard has configured the admin.
 */
export default function Setup({ onDone }: { onDone: () => void }) {
  const [pollError, setPollError] = useState("");
  useEffect(() => {
    let cancelled = false;
    const check = () => {
      // Typed client (BASE-aware: works under the /atlas/ subpath too,
      // where the old hardcoded "/api/..." 404'd and setup never completed).
      api.status()
        .then((s) => {
          if (!cancelled && s?.configured) onDone();
        })
        .catch((e) => {
          // Surface unreachable-API distinctly from merely-unconfigured.
          if (!cancelled) setPollError(errorMessage(e));
        });
    };
    check(); // immediate first check (don't sit on a skeleton for 3s)
    const timer = setInterval(check, 3000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [onDone]);

  return (
    <div className="auth-wrap">
      <div className="auth-card">
        <div className="auth-logo">
          <img className="brand-logo" src={atlasLogo} srcSet={atlasLogoSrcSet} sizes="42px" alt="" aria-hidden="true" />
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
        {pollError ? (
          <div className="hint" role="alert" style={{ marginBottom: 12 }}>
            Could not reach the dashboard API yet ({pollError}). If the
            wizard has already run, reload this page.
          </div>
        ) : null}
        <div role="status" aria-live="polite">
          <div className="hint" style={{ marginBottom: 8 }}>
            Waiting for setup to complete — checking every 3 seconds, this page continues automatically.
          </div>
          <div className="skeleton" style={{ height: 18 }} aria-hidden="true" />
        </div>
      </div>
    </div>
  );
}
