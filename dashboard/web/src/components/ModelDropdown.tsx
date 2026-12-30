import {
  useCallback, useEffect, useMemo, useRef, useState, type ReactNode,
} from "react";
import { createPortal } from "react-dom";
import { ChevronDown, Search } from "lucide-react";
import { api, errorMessage, type ProvidersResult } from "../lib/api";
import type { CatalogueModel } from "../lib/modelCatalogue";
import { Badge, Modal } from "./ui";
import ProviderLogo from "./ProviderLogo";

/* Shared provider/model dropdown (Dominic, 2026-12-30): the model
   indicator at the top is a dropdown; inside, every provider is its
   own dropdown, free first and paid last. Expanding a provider
   shows only 5 models at a time with internal scroll — never a wall
   of text. Used by the global TopBar pill (switches routing) and
   the Atlas Brain pill (pins the operator brain / back to Auto). */

type ProviderMeta = ProvidersResult["providers"][number];

export const MODEL_TIERS = [
  ["free", "FREE"],
  ["no_api_key", "NO KEY NEEDED"],
  ["local", "LOCAL MODELS"],
  ["paid", "PAID — billed to your account"],
] as const;

const tierOf = (p: ProviderMeta) => p.tier || p.category || "";
export const isPaidProvider = (p: ProviderMeta | undefined) =>
  !!p && tierOf(p) === "paid";

type CatState = {
  loading?: boolean;
  error?: string;
  models?: CatalogueModel[];
  count?: number;
};

export default function ModelDropdown({
  trigger,
  triggerClassName,
  ariaLabel,
  title,
  currentProvider,
  currentModel,
  autoOption = false,
  autoLabel = "Auto — smart routing",
  note,
  onSelect,
}: {
  trigger: ReactNode;
  triggerClassName?: string;
  ariaLabel: string;
  title?: string;
  currentProvider: string;
  currentModel: string;
  autoOption?: boolean;
  autoLabel?: string;
  note?: string;
  /** Return an error message to keep the dropdown open, or null on success. */
  onSelect: (provider: string, model: string | null) => Promise<string | null>;
}) {
  const [open, setOpen] = useState(false);
  const [base, setBase] = useState<ProvidersResult | null>(null);
  const [baseErr, setBaseErr] = useState("");
  const [expanded, setExpanded] = useState<string>("");
  const [cats, setCats] = useState<Record<string, CatState>>({});
  const [q, setQ] = useState("");
  const [busy, setBusy] = useState("");
  const [err, setErr] = useState("");
  const [confirmPaid, setConfirmPaid] = useState<{
    provider: ProviderMeta; model: CatalogueModel;
  } | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const searchRef = useRef<HTMLInputElement>(null);
  const seededRef = useRef(false);
  const [pos, setPos] = useState<{
    left: number; width: number; maxHeight: number;
    top?: number; bottom?: number;
  } | null>(null);

  const measure = useCallback(() => {
    const btn = buttonRef.current;
    if (!btn) return;
    const r = btn.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const width = Math.min(430, vw - 24);
    const left = Math.max(12, Math.min(r.right - width, vw - width - 12));
    const below = vh - r.bottom - 12;
    const above = r.top - 12;
    if (below < 340 && above > below) {
      setPos({ left, width, bottom: vh - r.top + 8, maxHeight: Math.min(vh * 0.78, above) });
    } else {
      setPos({ left, width, top: r.bottom + 8, maxHeight: Math.min(vh * 0.78, below) });
    }
  }, []);

  const loadBase = useCallback(async () => {
    try {
      const b = await api.modelProviders();
      setBase(b);
      setBaseErr("");
    } catch (e) {
      setBaseErr(errorMessage(e));
    }
  }, []);

  useEffect(() => {
    if (open && !base) void loadBase();
  }, [open, base, loadBase]);

  // The initial expansion is seeded before providers load; once they
  // arrive, fetch that provider's catalogue or the open accordion
  // sits empty forever.
  useEffect(() => {
    if (!open || !base) return;
    if (!expanded) {
      if (seededRef.current) return; // user collapsed it on purpose
      seededRef.current = true;
      // Auto brain / no current provider: open the first free
      // provider so models are one glance away, not two taps.
      const first = (base.providers || []).find(
        (p) => tierOf(p) === "free") || (base.providers || [])[0];
      if (first) { setExpanded(first.key); loadCat(first); }
      return;
    }
    seededRef.current = true;
    const meta = (base.providers || []).find((p) => p.key === expanded);
    if (meta && !cats[expanded]) loadCat(meta);
    // cats/loadCat intentionally excluded: loadCat guards duplicates.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, base, expanded]);

  const loadCat = useCallback((p: ProviderMeta) => {
    setCats((c) => {
      if (c[p.key]?.models || c[p.key]?.loading) return c;
      return { ...c, [p.key]: { loading: true } };
    });
    api.catalogue(p.key, false, !isPaidProvider(p))
      .then((r) => setCats((c) => ({
        ...c,
        [p.key]: r.ok === false
          ? { error: r.error || "Catalogue unavailable" }
          : { models: r.models || [], count: r.count },
      })))
      .catch((e) => setCats((c) => ({
        ...c, [p.key]: { error: errorMessage(e) },
      })));
  }, []);

  const toggleProvider = useCallback((p: ProviderMeta) => {
    setExpanded((cur) => {
      const next = cur === p.key ? "" : p.key;
      if (next) loadCat(p);
      return next;
    });
  }, [loadCat]);

  useEffect(() => {
    if (!open) { setPos(null); return; }
    measure();
    setErr("");
    // Open on the current provider so the active model is visible.
    if (currentProvider) {
      setExpanded(currentProvider);
      const meta = (base?.providers || []).find((p) => p.key === currentProvider);
      if (meta) loadCat(meta);
    }
    const t = window.setTimeout(() => searchRef.current?.focus(), 60);
    const onDown = (e: MouseEvent) => {
      const t2 = e.target as globalThis.Node;
      if (rootRef.current && !rootRef.current.contains(t2) &&
          panelRef.current && !panelRef.current.contains(t2))
        setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        // Close only the dropdown — not a surrounding dialog/call.
        e.stopPropagation();
        setOpen(false);
        buttonRef.current?.focus();
      }
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    window.addEventListener("resize", measure);
    window.addEventListener("scroll", measure, true);
    return () => {
      window.clearTimeout(t);
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
      window.removeEventListener("resize", measure);
      window.removeEventListener("scroll", measure, true);
    };
    // base/currentProvider only seed the initial expansion.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, measure]);

  const needle = q.trim().toLowerCase();
  const providersByTier = useMemo(() => {
    const all = base?.providers || [];
    return MODEL_TIERS.map(([tier, heading]) => ({
      tier, heading,
      providers: all.filter((p) => tierOf(p) === tier).filter((p) => {
        if (!needle) return true;
        if (p.label.toLowerCase().includes(needle) ||
            p.key.toLowerCase().includes(needle)) return true;
        return (cats[p.key]?.models || []).some((m) =>
          m.id.toLowerCase().includes(needle) ||
          (m.name || "").toLowerCase().includes(needle));
      }),
    })).filter((g) => g.providers.length);
  }, [base, needle, cats]);

  async function choose(provider: string, model: string | null) {
    setBusy(model || "__auto__");
    setErr("");
    try {
      const problem = await onSelect(provider, model);
      if (problem) { setErr(problem); return; }
      setOpen(false);
      setBase(null);
      buttonRef.current?.focus();
    } catch (e) {
      setErr(errorMessage(e));
    } finally {
      setBusy("");
      setConfirmPaid(null);
    }
  }

  function pickModel(p: ProviderMeta, m: CatalogueModel) {
    if (isPaidProvider(p) || !m.is_free) {
      setConfirmPaid({ provider: p, model: m });
      return;
    }
    void choose(p.key, m.id);
  }

  const onPanelKeys = (e: React.KeyboardEvent) => {
    if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(e.key)) return;
    const items = Array.from(
      panelRef.current?.querySelectorAll<HTMLElement>(
        "button:not(:disabled), input") || []);
    const i = items.indexOf(document.activeElement as HTMLElement);
    if (i < 0) return;
    e.preventDefault();
    const n = e.key === "ArrowDown" ? Math.min(items.length - 1, i + 1)
      : e.key === "ArrowUp" ? Math.max(0, i - 1)
      : e.key === "Home" ? 0 : items.length - 1;
    items[n]?.focus();
    items[n]?.scrollIntoView({ block: "nearest" });
  };

  return (
    <div ref={rootRef} className="model-dropdown-root">
      <button
        ref={buttonRef}
        type="button"
        className={triggerClassName}
        aria-haspopup="true"
        aria-expanded={open}
        aria-label={ariaLabel}
        title={title}
        onClick={() => setOpen((v) => !v)}
      >
        {trigger}
        <ChevronDown size={13} strokeWidth={1.75} aria-hidden="true" />
      </button>

      {open && pos && createPortal(
        <div
          ref={panelRef}
          role="menu"
          aria-label="Choose provider and model"
          className="model-dropdown-panel"
          style={{
            top: pos.top, bottom: pos.bottom, left: pos.left,
            width: pos.width, maxHeight: pos.maxHeight,
          }}
          onKeyDown={onPanelKeys}
        >
          <div className="model-dropdown-search">
            <Search size={14} strokeWidth={1.75} aria-hidden="true" />
            <input
              ref={searchRef}
              value={q}
              onChange={(e) => setQ(e.target.value)}
              placeholder="Search providers and loaded models…"
              aria-label="Search providers and models"
            />
          </div>
          {note && <p className="model-dropdown-note">{note}</p>}
          {err && <div className="form-error" role="alert">{err}</div>}
          {autoOption && (
            <button
              type="button"
              className={`model-dropdown-auto ${!currentModel ? "on" : ""}`}
              aria-pressed={!currentModel}
              disabled={!!busy || !currentModel}
              onClick={() => void choose("", null)}
            >
              <span>{autoLabel}</span>
              {!currentModel
                ? <Badge tone="ok">active</Badge>
                : <Badge tone="muted">recommended</Badge>}
            </button>
          )}
          {baseErr ? (
            <div className="form-error" role="alert">
              {baseErr}{" "}
              <button type="button" className="btn btn-sm"
                onClick={() => void loadBase()}>Retry</button>
            </div>
          ) : !base ? (
            <div className="skeleton" style={{ height: 160 }} />
          ) : (
            <div className="model-dropdown-scroll">
              {providersByTier.map(({ tier, heading, providers }) => (
                <div key={tier} className="model-dropdown-tier">
                  <p className={`model-dropdown-heading ${tier === "paid" ? "paid" : ""}`}>
                    {heading}
                  </p>
                  {providers.map((p) => {
                    const isOpen = expanded === p.key;
                    const cat = cats[p.key];
                    const noKey = !!p.requires_key && p.has_key === false;
                    const models = (cat?.models || []).filter((m) =>
                      !needle ||
                      m.id.toLowerCase().includes(needle) ||
                      (m.name || "").toLowerCase().includes(needle) ||
                      p.label.toLowerCase().includes(needle));
                    return (
                      <div key={p.key} className="model-dropdown-provider">
                        <button
                          type="button"
                          className="model-dropdown-provider-btn"
                          aria-expanded={isOpen}
                          aria-label={`${p.label} models${noKey ? ", no API key configured" : ""}`}
                          onClick={() => toggleProvider(p)}
                        >
                          <ProviderLogo providerKey={p.key} label={p.label} size={15} />
                          <span className="model-dropdown-provider-label">
                            {p.label}
                          </span>
                          {p.key === currentProvider && currentModel && (
                            <Badge tone="ok">active</Badge>
                          )}
                          {noKey && <Badge tone="bad">no key</Badge>}
                          {tier === "paid" && <Badge tone="bad">PAID</Badge>}
                          <ChevronDown
                            size={14} strokeWidth={1.75} aria-hidden="true"
                            className={isOpen ? "model-dropdown-chev open" : "model-dropdown-chev"}
                          />
                        </button>
                        {isOpen && (
                          <div className="model-dropdown-models"
                            role="listbox" aria-label={`${p.label} models`}>
                            {noKey && (
                              <p className="model-dropdown-note">
                                No API key configured for {p.label} — add one
                                in API Keys before these models can run.
                              </p>
                            )}
                            {tier === "paid" && (
                              <p className="model-dropdown-note paid" role="alert">
                                PAID — usage bills to your {p.label} account.
                              </p>
                            )}
                            {cat?.loading ? (
                              <div className="skeleton" style={{ height: 120 }} />
                            ) : cat?.error ? (
                              <div className="form-error" role="alert">{cat.error}</div>
                            ) : models.length ? (
                              <>
                                <div className="model-dropdown-model-scroll">
                                  {models.map((m) => {
                                    const active =
                                      p.key === currentProvider &&
                                      m.id === currentModel;
                                    const paidModel =
                                      isPaidProvider(p) || !m.is_free;
                                    return (
                                      <button
                                        key={m.id}
                                        type="button"
                                        role="option"
                                        aria-selected={active}
                                        className={`model-dropdown-model ${active ? "on" : ""}`}
                                        disabled={active || noKey || !!busy}
                                        title={noKey
                                          ? `Add a ${p.label} API key first`
                                          : m.id}
                                        onClick={() => pickModel(p, m)}
                                      >
                                        <span className="model-dropdown-model-main">
                                          <span className="mono model-dropdown-model-id">
                                            {m.id}
                                          </span>
                                          <span className="model-dropdown-model-sub">
                                            {m.context} context
                                            {m.name && m.name !== m.id
                                              ? ` · ${m.name}` : ""}
                                          </span>
                                        </span>
                                        {busy === m.id
                                          ? <Badge tone="info">switching…</Badge>
                                          : active
                                            ? <Badge tone="ok">active</Badge>
                                            : paidModel
                                              ? <Badge tone="bad">PAID</Badge>
                                              : <Badge tone="muted">free</Badge>}
                                      </button>
                                    );
                                  })}
                                </div>
                                <p className="model-dropdown-count">
                                  {models.length} model{models.length === 1 ? "" : "s"}
                                  {models.length > 5 ? " — scroll for more" : ""}
                                </p>
                              </>
                            ) : (
                              <p className="model-dropdown-note">
                                No models in this catalogue
                                {needle ? ` matching “${q.trim()}”` : ""}.
                              </p>
                            )}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              ))}
              {!providersByTier.length && (
                <p className="model-dropdown-note">
                  No providers match “{q.trim()}”.
                </p>
              )}
            </div>
          )}
        </div>,
        document.body,
      )}

      {confirmPaid && (
        <Modal
          title={`Use ${confirmPaid.model.id}?`}
          onClose={() => setConfirmPaid(null)}
          actions={
            <>
              <button className="btn" onClick={() => setConfirmPaid(null)}>
                Cancel
              </button>
              <button
                className="btn btn-primary"
                disabled={!!busy}
                onClick={() =>
                  void choose(confirmPaid.provider.key, confirmPaid.model.id)}
              >
                {busy ? "Switching…" : "Use paid model"}
              </button>
            </>
          }
        >
          <div className="form-error" role="alert" style={{ marginBottom: 12 }}>
            PAID — usage of {confirmPaid.model.id} will be billed to your{" "}
            {confirmPaid.provider.label} account.
          </div>
          <p style={{ fontSize: 12, color: "var(--text-2)" }}>
            Free models stay first in the list for a reason. You can switch
            back any time.
          </p>
        </Modal>
      )}
    </div>
  );
}
