import { useCallback, useEffect, useMemo, useState } from "react";
import { ChevronDown } from "lucide-react";
import { api, errorMessage } from "../../lib/api";
import { Modal, Badge } from "../../components/ui";
import { useToast } from "../../components/Toast";
import {
  SCORE_EXPLAIN,
  recommendedId,
  scoreLabel,
  withActivePinned,
  type CatalogueModel,
} from "../../lib/modelCatalogue";

/* In-chat model picker. Two lanes:
   - Agent-native free models (OpenCode only): the agent's
     own free tier, used inside that agent, per-session. Picking one
     never touches Atlas routing or restarts the proxy.
   - Atlas routing: one provider+model for every harness through the
     proxy, the same file `atlas switch` and the Models page write.
     Switching hot-applies in the proxy; undo is offered in-place. */
type NativeModel = {
  id: string; lane: string; name: string; note: string;
  badges: string[]; context: string;
};
type NativeLane = {
  lane: string; source: string; connected: boolean;
  connect_hint: string; models: NativeModel[];
};

export default function ModelPicker({
  agent,
  sessionModel,
  onModelChange,
}: {
  agent: string;
  sessionModel?: string;
  onModelChange: (model: string) => void;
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
  const [busy, setBusy] = useState(false);
  const [undo, setUndo] = useState<{ provider: string; model: string } | null>(
    null,
  );
  const [native, setNative] = useState<NativeLane | null>(null);
  const nativeActive = (sessionModel || "").startsWith("native:")
    ? sessionModel || ""
    : "";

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

  useEffect(() => {
    if (!open) return;
    let live = true;
    api.chatNativeModels(agent)
      .then((n) => { if (live) setNative(n.models.length ? n : null); })
      .catch(() => { if (live) setNative(null); });
    return () => { live = false; };
  }, [open, agent]);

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
      const res = await api.switchModel(target.provider, target.model, "");
      if (nativeActive) onModelChange("");
      toast(`Switched to ${target.model} — ${res.hot_switched ? "hot-applied" : "proxy restarted"}`);
      setUndo(prev.model && prev.model !== target.model ? prev : null);
      setPick(null);
      await load();
    } catch (e) {
      toast(errorMessage(e), "bad");
    } finally {
      setBusy(false);
    }
  }

  const nativeName = nativeActive
    ? native?.models.find((m) => m.lane === nativeActive)?.name
      || nativeActive.replace(/^native:[^/]+\//, "")
    : "";
  const label = nativeName || activeId || sessionModel || "choose model";
  return (
    <>
      <button
        type="button"
        className="chat-model-btn mono"
        onClick={() => setOpen(true)}
        aria-haspopup="dialog"
        title={nativeActive
          ? `${label} — native free model, this chat only. Click to change.`
          : `Atlas routing model${activeProvider ? ` via ${activeProvider}` : ""} — applies to every harness through the proxy. Click to change.`}
        aria-label={`Model ${label}. Change model`}
      >
        <span className="chat-model-id">{label}</span>
        <ChevronDown size={13} strokeWidth={1.75} aria-hidden="true" />
      </button>
      {open && (
        <Modal
          title="Model"
          onClose={() => setOpen(false)}
          actions={
            pick ? (
              <>
                <button className="btn" onClick={() => setPick(null)}>
                  Back
                </button>
                <button
                  className="btn btn-primary"
                  disabled={busy}
                  onClick={() =>
                    void doSwitch({ provider: activeProvider, model: pick.id })
                  }
                >
                  {busy ? "Switching…" : "Switch model"}
                </button>
              </>
            ) : (
              <button className="btn" onClick={() => setOpen(false)}>
                Done
              </button>
            )
          }
        >
          {native && !pick && (
            <>
              <p className="model-picker-section">{native.lane}</p>
              <p className="model-picker-note">
                Free inside this agent only — bypasses Atlas routing,
                applies to <strong>this chat</strong>, and does not
                change other agents.
                {native.source === "seed" &&
                  " List may be stale; the roster rotates."}
              </p>
              {!native.connected && native.connect_hint && (
                <p className="model-picker-note model-picker-connect">
                  Not signed in yet. {native.connect_hint}
                </p>
              )}
              <div className="model-picker-list" role="listbox"
                   aria-label="Native free models">
                {native.models.map((m) => {
                  const active = m.lane === nativeActive;
                  return (
                    <button
                      key={m.lane}
                      type="button"
                      role="option"
                      aria-selected={active}
                      className={`model-picker-row ${active ? "on" : ""}`}
                      disabled={active}
                      onClick={() => {
                        onModelChange(m.lane);
                        toast(`${m.name} — native free, this chat only`);
                        setOpen(false);
                      }}
                    >
                      <span className="model-picker-main">
                        <span className="model-picker-id">{m.name}</span>
                        <span className="model-picker-sub">
                          {[m.context && `${m.context} context`, m.note]
                            .filter(Boolean).join(" · ")}
                        </span>
                      </span>
                      {active
                        ? <Badge tone="ok">active</Badge>
                        : m.badges.includes("trains on data")
                          ? <Badge tone="bad">trains on data</Badge>
                          : <Badge tone="muted">native free</Badge>}
                    </button>
                  );
                })}
              </div>
              <p className="model-picker-section">
                Atlas routing — every harness
              </p>
            </>
          )}
          <p className="model-picker-note">
            One model for <strong>every harness</strong> through the Atlas
            proxy — same setting as <span className="mono">atlas switch</span>{" "}
            and Models &amp; Routing. Not per-chat.
            {nativeActive
              ? " Picking one switches this chat back to Atlas routing."
              : sessionModel && activeId && sessionModel !== activeId && (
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
                hot-applies (in-flight requests keep running) and every harness uses
                the new model from the next message. You can switch back
                any time.
              </p>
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
                    const active = m.id === activeId && !nativeActive;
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
