import { useEffect, useState } from "react";
import { api, errorMessage, type ConfigResult, type EnvResult, type EnvPreview } from "../lib/api";
import {
  Card,
  PageHead,
  Modal,
  PasswordField,
  LoadError,
} from "../components/ui";
import { useToast } from "../components/Toast";

/* Plain-English labels: the env key stays visible (it is what lands in
   .env) but nobody should need to decode FORCE_DEFAULT_MODEL cold. */
const LABELS: Record<string, { label: string; help: string }> = {
  LISTEN_HOST: { label: "Listen address", help: "Interface the proxy binds. 127.0.0.1 = this machine only." },
  LISTEN_PORT: { label: "Proxy port", help: "Port coding agents connect to." },
  ATLAS_OPENROUTER_MODEL: { label: "OpenRouter default model", help: "Used when OpenRouter is the provider and no model was picked in Models." },
  ATLAS_NV_MODEL: { label: "NVIDIA default model", help: "Used when NVIDIA is the provider and no model was picked in Models." },
  ATLAS_DAHL_MODEL: { label: "Dahl default model", help: "Used when Dahl is the provider and no model was picked in Models." },
  ATLAS_INFERAFT_MODEL: { label: "Inferaft default model", help: "Used when Inferaft is the provider and no model was picked in Models." },
  FORCE_DEFAULT_MODEL: { label: "Always use the default model", help: "On: ignore the model each agent asks for and route everything to the default. Off: honour agent requests. Takes effect on proxy restart — the running proxy may still use the old value." },
  MAX_RETRIES: { label: "Retries per request", help: "How many keys to try before giving up on a request." },
  MAX_CONCURRENT_PER_KEY: { label: "Concurrent requests per key", help: "In-flight cap for each API key before rotating to the next." },
  COOLDOWN_BASE_SECONDS: { label: "Key cooldown (seconds)", help: "Base wait before a rate-limited key is tried again; grows with repeated failures." },
  SUSPEND_SECONDS: { label: "Key suspension (seconds)", help: "How long a repeatedly failing key is benched." },
  MODEL_CONTEXT_WINDOW: { label: "Context window (tokens)", help: "Advertised to agents so they budget prompts correctly." },
  MAX_INPUT_TOKENS: { label: "Max input (tokens)", help: "Requests larger than this are trimmed or refused upstream." },
  LOG_LEVEL: { label: "Log detail", help: "DEBUG is verbose; INFO is normal; WARNING/ERROR are quiet." },
  LOG_JSON: { label: "JSON logs", help: "On: machine-readable log lines. Off: human-readable." },
};
const RESOLVED_LABELS: Record<string, string> = {
  provider: "Provider (live)",
  default_model: "Default model (live)",
  listen: "Listening on",
  key_file: "Key file",
  requires_key: "Needs API keys",
  runtime_provider_file: "Provider selection file",
  context_window: "Context window",
  force_default_model: "Always use default model (running proxy)",
  max_input_tokens: "Max input tokens",
  max_retries: "Retries per request",
  max_concurrent_per_key: "Concurrent requests per key",
  cooldown_base_seconds: "Key cooldown (seconds)",
  suspend_seconds: "Key suspension (seconds)",
};

export default function Config() {
  const [d, setD] = useState<ConfigResult | null>(null);
  const [env, setEnv] = useState<EnvResult | null>(null);
  const [values, setValues] = useState<Record<string, string>>({});
  const [pw, setPw] = useState("");
  const [err, setErr] = useState("");
  const [preview, setPreview] = useState<EnvPreview | null>(null);
  const [busy, setBusy] = useState(false);
  const toast = useToast();

  async function load() {
    try {
      const [c, e] = await Promise.all([api.config(), api.env()]);
      setD(c);
      setEnv(e);
      const v: Record<string, string> = {};
      for (const it of e.items || []) v[it.key] = it.value ?? "";
      setValues(v);
      setErr("");
    } catch (e: unknown) {
      setErr(errorMessage(e));
    }
  }
  useEffect(() => {
    load();
  }, []);

  async function doPreview() {
    const bad = Object.entries(values).find(([k, v]) =>
      v.trim() !== "" && /PORT|RETRIES|CONCURRENT|SECONDS|TOKENS|WINDOW/.test(k) &&
      (!Number.isFinite(Number(v)) || Number(v) < 0 || (k === "LISTEN_PORT" && Number(v) > 65535)));
    if (bad) { toast(`${bad[0]}: fix the highlighted value first`, "bad"); return; }
    setBusy(true);
    try {
      const p = await api.previewEnv(values);
      if (!p.errors?.length && !p.count) {
        // Nothing would change: say so inline instead of an empty dialog.
        setPreview(null);
        toast("No changes to apply — values match the current .env");
        return;
      }
      setPreview(p);
    } catch (e: unknown) {
      toast(errorMessage(e), "bad");
    } finally {
      setBusy(false);
    }
  }

  async function apply() {
    setBusy(true);
    try {
      const r = await api.writeEnv(values, pw);
      toast(r.backup ? "Config saved (backup written)" : "Config saved");
      setPreview(null);
      setPw("");
      await load();
    } catch (e: unknown) {
      toast(errorMessage(e), "bad");
    } finally {
      setBusy(false);
    }
  }

  if (err && (!d || !env)) return <LoadError message={err} onRetry={load} />;
  if (!d || !env) return <div className="skeleton" style={{ height: 420 }} />;


  return (
    <>
      <PageHead
        title="Proxy settings"
        sub={`Settings file ${env.file}${env.exists ? "" : " (not created yet)"} · changes apply on next proxy restart`}
        actions={
          <>
            <button
              className="btn btn-primary"
              disabled={busy}
              onClick={doPreview}
              title="Review changes first — password is only needed to apply"
            >
              Preview changes
            </button>
          </>
        }
      />

      <Card
        title="Settings"
        sub="written to the settings file — applied on next proxy restart"
        style={{ marginBottom: 12 }}
      >
        <div className="config-grid">
          {(env.items || []).map((it) => {
            const meta = LABELS[it.key] || { label: it.key, help: "" };
            const value = values[it.key] ?? "";
            const usingDefault = value.trim() === "";
            const numErr = !usingDefault && (it.kind === "int" || it.kind === "float")
              ? !Number.isFinite(Number(value)) ? "Must be a number."
                : it.key === "LISTEN_PORT" && (Number(value) < 1 || Number(value) > 65535) ? "Port must be 1–65535."
                : Number(value) < 0 ? "Must not be negative." : ""
              : "";
            return (
            <div className="field config-field" key={it.key}>
              <label htmlFor={`cfg-${it.key}`}>
                {meta.label}
                <span className="config-key mono">{it.key}</span>
                {it.overridden
                  ? <span className="config-flag">set in file</span>
                  : <span className="config-flag muted">default</span>}
              </label>
              {it.kind === "bool" ? (
                <select
                  id={`cfg-${it.key}`}
                  className="select"
                  value={usingDefault ? it.default : value}
                  onChange={(e) => {
                    setValues((v) => ({ ...v, [it.key]: e.target.value }));
                    setPreview(null);
                  }}
                >
                  <option value="0">Off</option>
                  <option value="1">On</option>
                </select>
              ) : it.key === "LOG_LEVEL" ? (
                <select
                  id={`cfg-${it.key}`}
                  className="select"
                  value={usingDefault ? it.default : value}
                  onChange={(e) => {
                    setValues((v) => ({ ...v, [it.key]: e.target.value }));
                    setPreview(null);
                  }}
                >
                  {["DEBUG", "INFO", "WARNING", "ERROR"].map((l) => (
                    <option key={l} value={l}>{l}</option>
                  ))}
                </select>
              ) : (
                <input
                  id={`cfg-${it.key}`}
                  className="input mono"
                  inputMode={it.kind === "int" || it.kind === "float" ? "decimal" : undefined}
                  value={value}
                  aria-invalid={!!numErr}
                  placeholder={it.default ? `Default: ${it.default}` : "Not set"}
                  onChange={(e) => {
                    setValues((v) => ({ ...v, [it.key]: e.target.value }));
                    setPreview(null);
                  }}
                />
              )}
              {numErr && <div className="form-error" role="alert">{numErr}</div>}
              <div className="hint">
                {meta.help}
                {usingDefault && it.default
                  ? ` Currently using the default (${it.default}).`
                  : ""}
              </div>
            </div>
            );
          })}
        </div>
        <div style={{ marginTop: 8 }}>
          <PasswordField value={pw} onChange={setPw} label="Password — only needed to apply, not to preview" />
          <div className="hint" role="status">
            Preview is free to look at. Applying writes the settings file
            (with a backup first), so that step asks for your password.
          </div>
        </div>
      </Card>

      <Card
        title={d.proxy?.reachable ? "What the proxy is actually using" : "What the proxy will use when it starts"}
        sub={d.proxy?.reachable
          ? "live values — file edits above land here after a proxy restart"
          : "proxy is stopped — these are the saved/resolved values it will load, not live traffic"}
      >
        <div className="table-wrap">
        <table className="table kv-table">
          <tbody>
            {Object.entries(d.resolved || {}).map(([k, v]) => (
              <tr key={k}>
                <td style={{ color: "var(--text-3)", width: 280 }}>
                  {d.proxy?.reachable
                    ? (RESOLVED_LABELS[k] || k.replace(/_/g, " "))
                    : (RESOLVED_LABELS[k] || k.replace(/_/g, " "))
                        .replace(" (live)", "").replace(" (running proxy)", "")
                        .replace("Listening on", "Will listen on")}
                </td>
                <td className="mono" style={{ fontSize: 12 }}>
                  {typeof v === "boolean" ? (v ? "yes" : "no") : String(v)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        </div>
      </Card>

      <Card
        title="Onboarding"
        sub="the first-launch welcome flow — agents, providers and docs"
        style={{ marginTop: 12 }}
      >
        <button
          className="btn"
          onClick={() =>
            window.dispatchEvent(new Event("atlas:rerun-onboarding"))
          }
        >
          Re-run onboarding
        </button>
      </Card>

      {preview && (
        <Modal
          title={
            preview.errors.length
              ? "Cannot apply — validation failed"
              : `Apply ${preview.count} change${preview.count === 1 ? "" : "s"}?`
          }
          onClose={() => setPreview(null)}
          actions={
            <>
              <button className="btn" onClick={() => setPreview(null)}>
                Cancel
              </button>
              <button
                className="btn btn-primary"
                disabled={busy || !pw || !!preview.errors.length || !preview.count}
                title={pw ? undefined : "Enter your password on the page to apply"}
                onClick={apply}
              >
                {busy ? "Applying…" : "Apply & back up"}
              </button>
            </>
          }
        >
          {(preview.errors || []).length > 0 && (
            <div className="form-error">
              {preview.errors.map((e: string) => (
                <div key={e}>{e}</div>
              ))}
            </div>
          )}
          {(preview.changes || []).some((c) => c.key === "LISTEN_HOST" && ["0.0.0.0", "::", "*"].includes(c.to.trim())) && (
            <div className="form-error" role="alert" style={{ marginBottom: 10 }}>
              ⚠ Listening on {values.LISTEN_HOST} exposes the proxy — and
              traffic using your API keys — to every device on this
              network, not just this machine. Only do this on a network
              you trust, behind a firewall.
            </div>
          )}
          {(preview.changes || []).length > 0 && (
            <table className="table">
              <thead>
                <tr>
                  <th>Key</th>
                  <th>From</th>
                  <th>To</th>
                </tr>
              </thead>
              <tbody>
                {preview.changes.map((c) => (
                  <tr key={c.key}>
                    <td className="mono" style={{ fontSize: 11 }}>
                      {LABELS[c.key]?.label || c.key}
                      <div style={{ color: "var(--text-3)" }}>{c.key}</div>
                    </td>
                    <td className="mono" style={{ color: "var(--text-3)", fontSize: 11 }}>
                      {c.from || "—"}
                    </td>
                    <td className="mono" style={{ color: "var(--accent)", fontSize: 11 }}>
                      {c.to || "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {!preview.errors.length && preview.count > 0 && (
            <div style={{ marginTop: 10 }}>
              <PasswordField value={pw} onChange={setPw} label="Password to apply" />
            </div>
          )}
          <div className="hint" style={{ marginTop: 10 }}>
            A backup of the settings and key files is written first.
            {d.proxy?.reachable
              ? " The running proxy keeps its current values until you restart it — if a value above disagrees with “What the proxy is actually using”, that restart is why."
              : " The proxy is stopped, so these values load next time it starts."}
            {!pw && " Enter your password on the page to enable Apply."}
          </div>
        </Modal>
      )}
    </>
  );
}
