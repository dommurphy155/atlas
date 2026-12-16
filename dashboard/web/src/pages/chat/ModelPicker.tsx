import { useCallback, useEffect, useMemo, useState } from "react";
import { ChevronDown } from "lucide-react";
import { api, errorMessage } from "../../lib/api";
import { Modal, PasswordField, Badge } from "../../components/ui";
import { useToast } from "../../components/Toast";
import {
  SCORE_EXPLAIN,
  recommendedId,
  scoreLabel,
  withActivePinned,
  type CatalogueModel,
} from "../../lib/modelCatalogue";

/* In-chat model picker (critic item 5). The model is Atlas routing —
   one provider+model for every harness through the proxy, the same
   file `atlas switch` and the Models page write. It is NOT per-chat:
   the copy says so, and shows what this session last ran when that
   differs. Switching restarts the proxy; undo is offered in-place. */
export default function ModelPicker({
  sessionModel,
}: {
  sessionModel?: string;
}) {
  const toast = useToast();
  const [open, setOpen] = useState(false);
  const [activeId, setActiveId] = useState("");
  const [activeProvider, setActiveProvider] = useState("");
  const [models, setModels] = useState<CatalogueModel[]>([]);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState("");
  const [q, setQ] = useState("");
  const [pick, setPick] = useState<CatalogueModel | null>(null);
  const [pw, setPw] = useState("");
  const [busy, setBusy] = useState(false);
  const [undo, setUndo] = useState<{ provider: string; model: string } | null>(
    null,
  );

  const load = useCallback(async () => {
    setLoading(true);
    setErr("");
    try {
      const base = await api.modelProviders();
      const provider = base.active?.provider || base.resolved?.provider || "openrouter";
      const model = base.active?.model || base.resolved?.default_model || "";
      setActiveProvider(provider);
      setActiveId(model);
      const cat = await api.catalogue(provider, false, true);
      if (cat.ok === false) setErr(cat.error || "Catalogue unavailable");
      setModels(cat.models || []);
    } catch (e) {
      setErr(errorMessage(e));
    } finally {
      setLoading(false);
    }
  }, []);

  // Label the button with the real routing model, not "default model".
  useEffect(() => {
    let live = true;
    api
      .modelProviders()
      .then((b) => {
        if (!live) return;
        setActiveProvider(b.active?.provider || b.resolved?.provider || "");
        setActiveId(b.active?.model || b.resolved?.default_model || "");
      })
      .catch(() => {});
    return () => {
      live = false;
    };
  }, []);

  useEffect(() => {
    if (open) void load();
  }, [open, load]);

  const shown = useMemo(() => {
    const pinned = withActivePinned(models, {
      activeId,
      activeProvider,
      provider: activeProvider,
      query: q,
    });
    const needle = q.trim().toLowerCase();
    const filtered = needle
      ? pinned.filter(
          (m) =>
            m.id.toLowerCase().includes(needle) ||
            m.name.toLowerCase().includes(needle),
        )
      : pinned;
    return filtered.slice(0, 30);
  }, [models, activeId, activeProvider, q]);
  const recommended = recommendedId(models);

  async function doSwitch(target: { provider: string; model: string }) {
    setBusy(true);
    try {
      const prev = { provider: activeProvider, model: activeId };
      await api.switchModel(target.provider, target.model, pw);
      toast(`Switched to ${target.model} — proxy restarted`);
      setUndo(prev.model && prev.model !== target.model ? prev : null);
      setPick(null);
      setPw("");
      await load();
    } catch (e) {
      toast(errorMessage(e), "bad");
    } finally {
      setBusy(false);
    }
  }

  const label = activeId || sessionModel || "choose model";
  return (
    <>
      <button
        type="button"
        className="chat-model-btn mono"
        onClick={() => setOpen(true)}
        aria-haspopup="dialog"
        title={`Atlas routing model${activeProvider ? ` via ${activeProvider}` : ""} — applies to every harness through the proxy. Click to change.`}
        aria-label={`Model ${label}. Change Atlas routing model`}
      >
        <span className="chat-model-id">{label}</span>
        <ChevronDown size={13} strokeWidth={1.75} aria-hidden="true" />
      </button>
      {open && (
        <Modal
          title="Atlas routing model"
          onClose={() => setOpen(false)}
          actions={
            pick ? (
              <>
                <button className="btn" onClick={() => setPick(null)}>
                  Back
                </button>
                <button
                  className="btn btn-primary"
                  disabled={busy || !pw}
                  onClick={() =>
                    void doSwitch({ provider: activeProvider, model: pick.id })
                  }
                >
                  {busy ? "Switching…" : "Switch & restart proxy"}
                </button>
              </>
            ) : (
              <button className="btn" onClick={() => setOpen(false)}>
                Done
              </button>
            )
          }
        >
          <p className="model-picker-note">
            One model for <strong>every harness</strong> through the Atlas
            proxy — same setting as <span className="mono">atlas switch</span>{" "}
            and Models &amp; Routing. Not per-chat.
            {sessionModel && activeId && sessionModel !== activeId && (
              <>
                {" "}
                This session last ran{" "}
                <span className="mono">{sessionModel}</span>.
              </>
            )}
          </p>
          {undo && !pick && (
            <div className="model-picker-undo" role="status">
              <span>
                Switched from <span className="mono">{undo.model}</span>.
              </span>
              <button
                type="button"
                className="btn btn-sm"
                onClick={() =>
                  setPick({
                    id: undo.model,
                    name: undo.model,
                    provider: undo.provider,
                    context: "—",
                    tasks: [],
                    prompt_price: 0,
                    completion_price: 0,
                    is_free: undo.model.endsWith(":free"),
                    score_hint: 0,
                  })
                }
              >
                Undo
              </button>
            </div>
          )}
          {pick ? (
            <>
              <p className="model-picker-note">
                Switch {activeProvider} to{" "}
                <strong className="mono">{pick.id}</strong>? The proxy
                restarts (in-flight requests drop) and every harness uses
                the new model from the next message. You can switch back
                any time.
              </p>
              <PasswordField value={pw} onChange={setPw} />
            </>
          ) : (
            <>
              <input
                className="input model-picker-search"
                placeholder={`Search free ${activeProvider || ""} models…`}
                aria-label="Search models"
                value={q}
                onChange={(e) => setQ(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "ArrowDown") {
                    e.preventDefault();
                    document.querySelector<HTMLElement>(".model-picker-row:not(:disabled)")?.focus();
                  }
                }}
              />
              {err && <div className="form-error">{err}</div>}
              {loading ? (
                <div className="skeleton" style={{ height: 180 }} />
              ) : (
                <div className="model-picker-list" role="listbox" aria-label="Models"
                  onKeyDown={(e) => {
                    const rows = Array.from(e.currentTarget.querySelectorAll<HTMLElement>(".model-picker-row:not(:disabled)"));
                    const i = rows.indexOf(document.activeElement as HTMLElement);
                    if (i < 0) return;
                    const n = e.key === "ArrowDown" ? Math.min(rows.length - 1, i + 1)
                      : e.key === "ArrowUp" ? Math.max(0, i - 1)
                      : e.key === "Home" ? 0 : e.key === "End" ? rows.length - 1 : -1;
                    if (n >= 0) { e.preventDefault(); rows[n]?.focus(); rows[n]?.scrollIntoView({ block: "nearest" }); }
                  }}>
                  {shown.map((m) => {
                    const active = m.id === activeId;
                    return (
                      <button
                        key={m.id}
                        type="button"
                        role="option"
                        aria-selected={active}
                        className={`model-picker-row ${active ? "on" : ""}`}
                        disabled={active}
                        onClick={() => {
                          setPick(m);
                          setPw("");
                        }}
                      >
                        <span className="model-picker-main">
                          <span className="mono model-picker-id">{m.id}</span>
                          <span className="model-picker-sub">
                            {m.pinnedActive
                              ? m.name
                              : `${m.context} context · score ${scoreLabel(m.score_hint)}`}
                          </span>
                        </span>
                        {active ? (
                          <Badge tone="ok">active</Badge>
                        ) : m.id === recommended ? (
                          <Badge tone="info">recommended</Badge>
                        ) : m.is_free ? (
                          <Badge tone="muted">free</Badge>
                        ) : null}
                      </button>
                    );
                  })}
                  {!shown.length && (
                    <div className="chat-empty-sm">No free models match “{q}”.</div>
                  )}
                </div>
              )}
              <p className="model-picker-note" title={SCORE_EXPLAIN}>
                Score: {SCORE_EXPLAIN}
              </p>
            </>
          )}
        </Modal>
      )}
    </>
  );
}
