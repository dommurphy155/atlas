import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { ChevronDown } from "lucide-react";
import {
  api,
  errorMessage,
  type ModelCatalogue,
  type ProvidersResult,
} from "../lib/api";
import type { CatalogueModel } from "../lib/modelCatalogue";
import { Badge, Modal } from "./ui";
import ModelDropdown from "./ModelDropdown";
import { useToast } from "./Toast";

/* Overview v2 hero switcher (mockup 1) + the global TopBar pill.
   There is no favourites/recent data anywhere in the API, so the
   dropdown is provider sections (FREE / NO KEY / PAID / LOCAL) from
   /models/providers, with each provider's catalogue fetched on
   demand from /models/catalogue. Switching uses exactly the Models
   page write path: api.switchModel(provider, model, password),
   which writes the routing file and hot-applies it in the proxy. */

type ProviderMeta = ProvidersResult["providers"][number];

const TIERS = [
  ["free", "FREE TIER"],
  ["no_api_key", "NO API KEY REQUIRED"],
  ["local", "LOCAL MODELS"],
  ["paid", "PAID TIER — billed to your account"],
] as const;

const tierOf = (p: ProviderMeta) => p.tier || p.category || "";
const isPaid = (p: ProviderMeta | undefined) => !!p && tierOf(p) === "paid";

/** Global current provider+model pill for the TopBar. Click opens
    the provider/model dropdown (free first, paid last, 5 models
    visible per provider); picking hot-switches routing. Polls
    slowly — the routing file only changes on an explicit switch. */
export function CurrentModelPill() {
  const toast = useToast();
  const [label, setLabel] = useState("");
  const [paid, setPaid] = useState(false);
  const [provider, setProvider] = useState("");
  const [model, setModel] = useState("");
  const load = useCallback(() =>
    api
      .modelProviders()
      .then((b) => {
        const prov = b.active?.provider || b.resolved?.provider || "";
        const mod = b.active?.model || b.resolved?.default_model || "";
        const meta = (b.providers || []).find((p) => p.key === prov);
        setProvider(prov);
        setModel(mod);
        setLabel(
          prov || mod
            ? `${meta?.label || prov} · ${mod || "no model set"}`
            : "",
        );
        setPaid(isPaid(meta));
      })
      .catch(() => {}), []);
  useEffect(() => {
    void load();
    // Skip hidden tabs: every poll pays tunnel latency + counts
    // against tunnel request volume. 60s is plenty for a badge/pill.
    const t = setInterval(() => { if (!document.hidden) void load(); }, 60000);
    const onSwitched = () => void load();
    window.addEventListener("atlas:model-switched", onSwitched);
    return () => {
      clearInterval(t);
      window.removeEventListener("atlas:model-switched", onSwitched);
    };
  }, [load]);
  if (!label) return null;
  return (
    <ModelDropdown
      triggerClassName="palette-trigger topbar-model-pill"
      ariaLabel={`Current model ${label}${paid ? ", paid tier, billed" : ""}. Choose provider and model`}
      title={`Current model: ${label}${paid ? " (PAID — billed)" : ""} — click to choose`}
      currentProvider={provider}
      currentModel={model}
      note="One model for every harness through the Atlas proxy. Switching hot-applies — no restart, in-flight streams survive."
      trigger={
        <>
          <span
            aria-hidden="true"
            style={{
              width: 7, height: 7, borderRadius: "50%", flex: "none",
              background: paid ? "var(--bad, #e5534b)" : "var(--ok)",
            }}
          />
          <span
            className="mono"
            style={{
              overflow: "hidden", textOverflow: "ellipsis",
              whiteSpace: "nowrap", fontSize: 11.5,
            }}
          >
            {label}
          </span>
          {paid && <Badge tone="bad">PAID</Badge>}
        </>
      }
      onSelect={async (prov, mod) => {
        if (!mod) return "Pick a model.";
        await api.switchModel(prov, mod, "");
        toast(`Switched to ${mod} — hot-applied`);
        window.dispatchEvent(new Event("atlas:model-switched"));
        await load();
        return null;
      }}
    />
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
  const [busy, setBusy] = useState(false);
  const [undo, setUndo] = useState<{ provider: string; model: string } | null>(
    null,
  );
  const rootRef = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  /* The panel is portalled to <body> and fixed-positioned: the Overview
     hero has overflow:hidden (gradient/clip), so an absolutely-positioned
     dropdown inside it was clipped to the hero card instead of overlaying
     the page below it. */
  const [pos, setPos] = useState<{
    left: number;
    width: number;
    maxHeight: number;
    top?: number;
    bottom?: number;
  } | null>(null);
  const catSeq = useRef(0);

  const measure = useCallback(() => {
    const btn = buttonRef.current;
    if (!btn) return;
    const r = btn.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const width = Math.min(560, vw - 32);
    // Right-align to the trigger (it sits on the hero's right side),
    // clamped inside the viewport.
    const left = Math.max(16, Math.min(r.right - width, vw - width - 16));
    const below = vh - r.bottom - 16;
    const above = r.top - 16;
    if (below < 320 && above > below) {
      setPos({ left, width, bottom: vh - r.top + 8, maxHeight: Math.min(vh * 0.7, above) });
    } else {
      setPos({ left, width, top: r.bottom + 8, maxHeight: Math.min(vh * 0.7, below) });
    }
  }, []);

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
    if (!open) {
      setPos(null);
      return;
    }
    measure();
    const onDown = (e: MouseEvent) => {
      const t = e.target as globalThis.Node;
      // Panel lives in a portal, so "inside" means trigger OR panel.
      if (
        rootRef.current && !rootRef.current.contains(t) &&
        panelRef.current && !panelRef.current.contains(t)
      )
        setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    window.addEventListener("resize", measure);
    // Capture: scrolling any ancestor (page or panel) moves the trigger.
    window.addEventListener("scroll", measure, true);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
      window.removeEventListener("resize", measure);
      window.removeEventListener("scroll", measure, true);
    };
  }, [open, measure]);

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
      const res = await api.switchModel(pick.provider, pick.model.id, "");
      toast(`Switched to ${pick.model.id} — ${res.hot_switched ? "hot-applied" : "proxy restarted"}`);
      setUndo(prev);
      setPick(null);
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
          ref={buttonRef}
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
              }}
          >
            Undo — back to {undo.model}
          </button>
        )}
      </div>

      {open && pos && createPortal(
        <div
          ref={panelRef}
          role="menu"
          aria-label="Switch provider and model"
          style={{
            position: "fixed",
            top: pos.top,
            bottom: pos.bottom,
            left: pos.left,
            // Above the hero/page chrome, below the switch-confirm modal.
            zIndex: 45,
            width: pos.width,
            maxHeight: pos.maxHeight,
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
        </div>,
        document.body,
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
                disabled={busy}
                onClick={() => void doSwitch()}
              >
                {busy ? "Switching…" : "Switch model"}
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
            <strong>{pick.model.id}</strong>, then hot-applies it in the proxy.
            In-flight requests keep running; every harness uses the new model
            from its next message. You can switch back (Undo) any time.
          </p>
        </Modal>
      )}
    </div>
  );
}
