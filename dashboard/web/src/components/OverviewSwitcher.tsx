import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ChevronDown } from "lucide-react";
import {
  api,
  errorMessage,
  type ModelCatalogue,
  type ProvidersResult,
} from "../lib/api";
import type { CatalogueModel } from "../lib/modelCatalogue";
import { Badge, Modal, PasswordField } from "./ui";
import { useToast } from "./Toast";

/* Overview v2 hero switcher (mockup 1) + the global TopBar pill.
   There is no favourites/recent data anywhere in the API, so the
   dropdown is provider sections (FREE / NO KEY / PAID / LOCAL) from
   /models/providers, with each provider's catalogue fetched on
   demand from /models/catalogue. Switching uses exactly the Models
   page write path: api.switchModel(provider, model, password),
   which writes the routing file and restarts the proxy. */

type ProviderMeta = ProvidersResult["providers"][number];

const TIERS = [
  ["free", "FREE TIER"],
  ["no_api_key", "NO API KEY REQUIRED"],
  ["paid", "PAID TIER — billed to your account"],
  ["local", "LOCAL MODELS"],
] as const;

const tierOf = (p: ProviderMeta) => p.tier || p.category || "";
const isPaid = (p: ProviderMeta | undefined) => !!p && tierOf(p) === "paid";

/** Global current provider+model pill for the TopBar. Read-only;
    click goes to the Models page. Polls slowly — the routing file
    only changes on an explicit switch. */
export function CurrentModelPill() {
  const [label, setLabel] = useState("");
  const [paid, setPaid] = useState(false);
  useEffect(() => {
    let live = true;
    const load = () =>
      api
        .modelProviders()
        .then((b) => {
          if (!live) return;
          const provider = b.active?.provider || b.resolved?.provider || "";
          const model = b.active?.model || b.resolved?.default_model || "";
          const meta = (b.providers || []).find((p) => p.key === provider);
          setLabel(
            provider || model
              ? `${meta?.label || provider} · ${model || "no model set"}`
              : "",
          );
          setPaid(isPaid(meta));
        })
        .catch(() => {});
    void load();
    const t = setInterval(load, 30000);
    return () => {
      live = false;
      clearInterval(t);
    };
  }, []);
  if (!label) return null;
  return (
    <button
      type="button"
      className="palette-trigger"
      style={{ maxWidth: 320 }}
      title={`Current model: ${label}${paid ? " (PAID — billed)" : ""} — open Models`}
      aria-label={`Current model ${label}${paid ? ", paid tier, billed" : ""}. Open Models page.`}
      onClick={() => {
        location.hash = "#/models";
      }}
    >
      <span
        aria-hidden="true"
        style={{
          width: 7,
          height: 7,
          borderRadius: "50%",
          flex: "none",
          background: paid ? "var(--bad, #e5534b)" : "var(--ok)",
        }}
      />
      <span
        className="mono"
        style={{
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
          fontSize: 11.5,
        }}
      >
        {label}
      </span>
      {paid && <Badge tone="bad">PAID</Badge>}
    </button>
  );
}

export default function OverviewSwitcher({
  provider,
  model,
  providerLabel,
  onSwitched,
}: {
  provider?: string;
  model?: string;
  providerLabel?: string;
  onSwitched: () => void;
}) {
  const toast = useToast();
  const [open, setOpen] = useState(false);
  const [base, setBase] = useState<ProvidersResult | null>(null);
  const [baseErr, setBaseErr] = useState("");
  const [browse, setBrowse] = useState("");
  const [cat, setCat] = useState<ModelCatalogue | null>(null);
  const [catLoading, setCatLoading] = useState(false);
  const [q, setQ] = useState("");
  const [pick, setPick] = useState<{
    provider: string;
    model: CatalogueModel;
    paid: boolean;
  } | null>(null);
  const [pw, setPw] = useState("");
  const [busy, setBusy] = useState(false);
  const [undo, setUndo] = useState<{ provider: string; model: string } | null>(
    null,
  );
  const rootRef = useRef<HTMLDivElement>(null);
  const catSeq = useRef(0);

  const loadBase = useCallback(async () => {
    try {
      const b = await api.modelProviders();
      setBase(b);
      setBaseErr("");
      setBrowse(
        (cur) =>
          cur || b.active?.provider || b.resolved?.provider || provider || "",
      );
    } catch (e: unknown) {
      setBaseErr(errorMessage(e));
    }
  }, [provider]);

  useEffect(() => {
    if (open && !base) void loadBase();
  }, [open, base, loadBase]);

  const browseMeta = (base?.providers || []).find((p) => p.key === browse);

  useEffect(() => {
    if (!open || !browse) return;
    const seq = ++catSeq.current;
    setCatLoading(true);
    setCat(null);
    // Same rule as Models.tsx: paid catalogues are never free-filtered.
    api
      .catalogue(browse, false, !isPaid(browseMeta))
      .then((r) => {
        if (seq === catSeq.current) setCat(r);
      })
      .catch((e: unknown) => {
        if (seq === catSeq.current)
          setCat({ ok: false, error: errorMessage(e), models: [] });
      })
      .finally(() => {
        if (seq === catSeq.current) setCatLoading(false);
      });
    // browseMeta is derived from browse; refetch only when browse changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, browse]);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as globalThis.Node))
        setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const models = useMemo(() => {
    const ms = cat?.models || [];
    const s = q.trim().toLowerCase();
    const filtered = s
      ? ms.filter(
          (m) =>
            (m.id || "").toLowerCase().includes(s) ||
            (m.name || "").toLowerCase().includes(s),
        )
      : ms;
    return filtered.slice(0, 8);
  }, [cat, q]);

  async function doSwitch() {
    if (!pick) return;
    setBusy(true);
    try {
      const prev =
        provider && model && model !== pick.model.id
          ? { provider, model }
          : null;
      await api.switchModel(pick.provider, pick.model.id, pw);
      toast(`Switched to ${pick.model.id} — proxy restarted`);
      setUndo(prev);
      setPick(null);
      setPw("");
      setOpen(false);
      setBase(null); // active provider may have changed; refetch on reopen
      onSwitched();
    } catch (e: unknown) {
      toast(errorMessage(e), "bad");
    } finally {
      setBusy(false);
    }
  }

  const currentPaid = isPaid(
    (base?.providers || []).find((p) => p.key === provider),
  );

  return (
    <div ref={rootRef} style={{ position: "relative", minWidth: 0 }}>
      <div className="row tight" style={{ flexWrap: "wrap" }}>
        <button
          type="button"
          className="btn"
          aria-haspopup="true"
          aria-expanded={open}
          title="Switch provider / model — same write path as the Models page"
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: 8,
            maxWidth: "100%",
            padding: "8px 14px",
            borderRadius: 999,
            fontSize: 13,
          }}
          onClick={() => setOpen((v) => !v)}
        >
          <span
            aria-hidden="true"
            style={{
              width: 8,
              height: 8,
              borderRadius: "50%",
              flex: "none",
              background: currentPaid ? "var(--bad, #e5534b)" : "var(--ok)",
            }}
          />
          <span
            className="mono"
            style={{
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
            }}
          >
            {providerLabel || provider || "no provider"} ·{" "}
            {model || "no model set"}
          </span>
          {currentPaid && <Badge tone="bad">PAID — billed</Badge>}
          <ChevronDown size={14} strokeWidth={1.75} aria-hidden="true" />
        </button>
        {undo && (
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => {
              setPick({
                provider: undo.provider,
                paid: false,
                model: {
                  id: undo.model,
                  name: undo.model,
                  provider: undo.provider,
                  context: "—",
                  tasks: [],
                  prompt_price: 0,
                  completion_price: 0,
                  is_free: undo.model.endsWith(":free"),
                  score_hint: 0,
                },
              });
              setPw("");
            }}
          >
            Undo — back to {undo.model}
          </button>
        )}
      </div>

      {open && (
        <div
          role="menu"
          aria-label="Switch provider and model"
          style={{
            position: "absolute",
            top: "calc(100% + 8px)",
            left: 0,
            zIndex: 40,
            width: "min(560px, calc(100vw - 32px))",
            maxHeight: "70vh",
            overflowY: "auto",
            padding: 12,
            border: "1px solid var(--border)",
            borderRadius: 12,
            background: "var(--surface)",
            boxShadow: "0 12px 32px rgba(0,0,0,0.45)",
          }}
        >
          {baseErr ? (
            <div className="form-error" role="alert">
              {baseErr}{" "}
              <button
                type="button"
                className="btn btn-sm"
                onClick={() => void loadBase()}
              >
                Retry
              </button>
            </div>
          ) : !base ? (
            <div className="skeleton" style={{ height: 120 }} />
          ) : (
            <>
              {TIERS.map(([tier, heading]) => {
                const ps = (base.providers || []).filter(
                  (p) => tierOf(p) === tier,
                );
                if (!ps.length) return null;
                return (
                  <div
                    key={tier}
                    className="row"
                    style={{ marginBottom: 8, alignItems: "center", flexWrap: "wrap" }}
                  >
                    <span
                      className="card-sub"
                      style={{
                        minWidth: 190,
                        fontWeight: 700,
                        color:
                          tier === "paid" ? "var(--bad, #e5534b)" : undefined,
                      }}
                    >
                      {heading}
                    </span>
                    <div
                      className="seg"
                      role="group"
                      aria-label={`${heading} providers (browse only, does not switch)`}
                    >
                      {ps.map((p) => (
                        <button
                          key={p.key}
                          className={browse === p.key ? "on hot" : ""}
                          aria-pressed={browse === p.key}
                          onClick={() => {
                            setBrowse(p.key);
                            setQ("");
                          }}
                        >
                          {p.label}
                          {p.key === provider ? " · active" : ""}
                        </button>
                      ))}
                    </div>
                  </div>
                );
              })}

              {isPaid(browseMeta) && (
                <div
                  className="hint"
                  role="alert"
                  style={{ marginBottom: 10, color: "var(--bad, #e5534b)" }}
                >
                  PAID TIER — switching to a {browseMeta?.label} model bills
                  usage to your {browseMeta?.label} account. No free-tier
                  filtering is applied.
                </div>
              )}
              {browse === "local" && (
                <div className="hint" style={{ marginBottom: 10 }}>
                  Local catalogue from your configured server. Managed
                  installs, load/unload and connect-server live on the
                  Models page.
                </div>
              )}

              <input
                className="input"
                style={{ width: "100%", padding: "6px 10px", marginBottom: 8 }}
                placeholder={`search ${browseMeta?.label || browse} models`}
                aria-label="Search models in this provider's catalogue"
                value={q}
                onChange={(e) => setQ(e.target.value)}
              />

              {catLoading ? (
                <div className="skeleton" style={{ height: 160 }} />
              ) : cat?.ok === false ? (
                <div className="form-error" role="alert">
                  {cat.error}
                </div>
              ) : models.length ? (
                <div>
                  {models.map((m) => {
                    const active = m.id === model && browse === provider;
                    const paidModel = isPaid(browseMeta) || !m.is_free;
                    return (
                      <div
                        key={m.id}
                        className="row"
                        style={{
                          gap: 8,
                          padding: "6px 0",
                          borderTop: "1px solid var(--border-soft)",
                          flexWrap: "wrap",
                        }}
                      >
                        <span style={{ flex: 1, minWidth: 200 }}>
                          <span className="mono" style={{ fontSize: 11.5 }}>
                            {m.id}
                          </span>
                          <span className="card-sub" style={{ display: "block" }}>
                            {m.context} context
                            {m.name && m.name !== m.id ? ` · ${m.name}` : ""}
                          </span>
                        </span>
                        {paidModel ? (
                          <Badge tone="bad">PAID</Badge>
                        ) : (
                          <Badge tone="ok">free</Badge>
                        )}
                        {active ? (
                          <Badge tone="ok">active</Badge>
                        ) : (
                          <button
                            type="button"
                            className="btn btn-sm"
                            onClick={() => {
                              setPick({
                                provider: browse,
                                model: m,
                                paid: paidModel,
                              });
                              setPw("");
                            }}
                          >
                            Switch
                          </button>
                        )}
                      </div>
                    );
                  })}
                  <div className="hint" style={{ marginTop: 8 }}>
                    Showing {models.length} of {cat?.count ?? models.length}{" "}
                    {isPaid(browseMeta) ? "paid " : "free "}models on{" "}
                    {browseMeta?.label || browse}
                    {q.trim() ? ` matching “${q.trim()}”` : ""} — full
                    catalogue, scores and local installs on the Models page.
                  </div>
                </div>
              ) : (
                <div className="hint">
                  No models in this catalogue{q.trim() ? ` matching “${q.trim()}”` : ""}.
                </div>
              )}
            </>
          )}
        </div>
      )}

      {pick && (
        <Modal
          title={`Switch to ${pick.model.id}`}
          onClose={() => setPick(null)}
          actions={
            <>
              <button className="btn" onClick={() => setPick(null)}>
                Cancel
              </button>
              <button
                className="btn btn-primary"
                disabled={busy || !pw}
                onClick={() => void doSwitch()}
              >
                {busy ? "Switching…" : "Switch & restart"}
              </button>
            </>
          }
        >
          {pick.paid && (
            <div
              className="form-error"
              role="alert"
              style={{ marginBottom: 12 }}
            >
              PAID — usage of {pick.model.id} will be billed to your{" "}
              {pick.provider} account.
            </div>
          )}
          <p style={{ fontSize: 12, color: "var(--text-2)", marginBottom: 12 }}>
            Writes the routing file with provider{" "}
            <strong>{pick.provider}</strong> and model{" "}
            <strong>{pick.model.id}</strong>, then restarts the proxy.
            In-flight requests are dropped; every harness uses the new model
            from its next message. You can switch back (Undo) any time.
          </p>
          <PasswordField value={pw} onChange={setPw} />
        </Modal>
      )}
    </div>
  );
}
