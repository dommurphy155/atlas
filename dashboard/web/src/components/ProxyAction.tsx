import { useState } from "react";
import { api, errorMessage } from "../lib/api";
import { Modal, PasswordField } from "./ui";
import { useToast } from "./Toast";

/* Start/Restart proxy, offered where the "proxy unreachable" complaint
   is (Overview, Integrations, API Keys) instead of only buried in
   System Settings. Same password-gated unit action System uses. */
export default function ProxyAction({
  action,
  onDone,
  primary = true,
}: {
  action: "start" | "restart";
  onDone?: () => void;
  primary?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [pw, setPw] = useState("");
  const [busy, setBusy] = useState(false);
  const toast = useToast();
  const label = action === "start" ? "Start proxy" : "Restart proxy";

  async function run() {
    setBusy(true);
    try {
      await api.unitAction("proxy", action, pw);
      toast(action === "start" ? "Proxy starting…" : "Proxy restarting…");
      setOpen(false);
      setPw("");
      onDone?.();
    } catch (e: unknown) {
      toast(errorMessage(e), "bad");
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <button
        className={`btn ${primary ? "btn-primary" : ""}`}
        onClick={() => {
          setPw("");
          setOpen(true);
        }}
      >
        {label}
      </button>
      {open && (
        <Modal
          title={label}
          onClose={() => setOpen(false)}
          actions={
            <>
              <button className="btn" onClick={() => setOpen(false)}>
                Cancel
              </button>
              <button
                className="btn btn-primary"
                disabled={busy || !pw}
                onClick={run}
              >
                {busy ? "Working…" : label}
              </button>
            </>
          }
        >
          <p style={{ fontSize: 12, color: "var(--text-2)", marginBottom: 12 }}>
            {action === "start"
              ? "The proxy starts and harnesses can route through Atlas again. The dashboard stays up."
              : "The proxy restarts. In-flight requests are dropped. The dashboard stays up."}
          </p>
          <PasswordField value={pw} onChange={setPw} />
        </Modal>
      )}
    </>
  );
}
