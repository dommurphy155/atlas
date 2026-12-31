import { useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  BrainCircuit,
  KanbanSquare,
  OctagonX,
  Pin,
  PinOff,
  RefreshCw,
  Settings2,
  Trash2,
  Undo2,
  X,
} from "lucide-react";
import { api, errorMessage, isUnavailable } from "../../../lib/api";
import AgentIcon from "../AgentIcon";
import type { Session } from "../types";
import BrainPill, { useBrain } from "./BrainPill";
import {
  BOARD_COLUMNS,
  DEFAULT_SETTINGS,
  EDGE_VOICE_OPTIONS,
  EDGE_VOICE_PRESETS,
  WAKE_LIMITS,
  boardColumn,
  capsError,
  parseMemory,
  parseSettings,
  parseTask,
  str,
  type DelegationTask,
  type EdgeVoicePreset,
  type MemoryItem,
  type OperatorSettings,
} from "./operator";

export type OperatorView = "board" | "memory" | "settings";

const SETTINGS_KEY = "atlas.operator.settings.v1";
export { WAKE_KEY, wakeEnabled, setWakeEnabled } from "./wake";
import { WAKE_KEY, wakeEnabled } from "./wake";
const KNOWN_AGENTS = ["atlas", "claude", "codex", "hermes", "opencode", "pi"];

export function loadLocalSettings(): OperatorSettings {
  try {
    const raw = localStorage.getItem(SETTINGS_KEY);
    const s = raw ? parseSettings(JSON.parse(raw)) : { ...DEFAULT_SETTINGS };
    /* Wake is default-ON and the wake key is authoritative: an old
       saved settings blob (written when wake defaulted off, or saved
       for an unrelated change) must not silently keep it off. Only
       an explicit toggle-off (stored "0") disables it. */
    s.wake_foreground = wakeEnabled();
    return s;
  } catch {
    return { ...DEFAULT_SETTINGS, wake_foreground: wakeEnabled() };
  }
}

function saveLocalSettings(s: OperatorSettings): void {
  try {
    localStorage.setItem(SETTINGS_KEY, JSON.stringify(s));
    localStorage.setItem(WAKE_KEY, s.wake_foreground ? "1" : "0");
  } catch { /* best-effort */ }
  window.dispatchEvent(
    new window.CustomEvent<boolean>("atlas:wake-changed", {
      detail: s.wake_foreground,
    }),
  );
}

/* ------------------------------------------------------------------ */
/* Delegation board                                                    */
/* ------------------------------------------------------------------ */

function Board({
  onSelectSession,
  onClose,
}: {
  onSelectSession?: (s: Session) => void;
  onClose: () => void;
}) {
  const [tasks, setTasks] = useState<DelegationTask[]>([]);
  const [source, setSource] = useState<"delegations" | "sessions" | "">("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const sessionsById = useRef(new Map<string, Session>());

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const r = await api.atlasDelegations();
      const raw = (r.tasks || r.delegations || r.items || []) as unknown[];
      setTasks(raw.map(parseTask).filter(Boolean) as DelegationTask[]);
      setSource("delegations");
      setError("");
    } catch (e) {
      if (!isUnavailable(e)) {
        setError(errorMessage(e));
        setLoading(false);
        return;
      }
      // Backend board not landed: derive honestly from live sessions.
      try {
        const lists = await Promise.all(
          KNOWN_AGENTS.map((a) =>
            api.chatSessions(a, 12, 0).catch(() => ({ sessions: [] })),
          ),
        );
        const all = lists.flatMap(
          (l) => (l.sessions || []) as Session[],
        );
        sessionsById.current = new Map(all.map((s) => [s.id, s]));
        setTasks(
          all
            .filter((s) => s.agent !== "atlas")
            .map((s) => ({
              id: s.id,
              title: s.title || "Chat",
              agent: s.agent,
              status: s.status,
              cwd: s.cwd,
              session_id: s.id,
              updated_at: s.activity_at || s.updated_at,
            })),
        );
        setSource("sessions");
        setError("");
      } catch (e2) {
        setError(errorMessage(e2));
      }
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
    const t = window.setInterval(() => { if (!document.hidden) void load(); }, 60_000);
    return () => window.clearInterval(t);
  }, [load]);

  const openTask = (task: DelegationTask) => {
    const sid = task.session_id || task.id;
    const sess = sessionsById.current.get(sid);
    if (sess && onSelectSession) {
      onClose();
      onSelectSession(sess);
    }
  };

  return (
    <div className="atlas-board-wrap">
      <div className="atlas-panel-note" role="status">
        {source === "sessions"
          ? "Delegation endpoint isn't available yet — showing live agent sessions instead. Atlas assigns and watches work here once it lands."
          : "Atlas assigns work, watches progress, and only interrupts you for approvals or real blockers."}
        <button
          type="button"
          className="chat-link atlas-refresh"
          onClick={() => void load()}
        >
          <RefreshCw size={12} strokeWidth={1.75} aria-hidden="true" /> Refresh
        </button>
      </div>
      {error && <div className="atlas-panel-error" role="alert">{error}</div>}
      {loading && !tasks.length && (
        <div className="skeleton" style={{ height: 180 }} aria-busy="true" />
      )}
      <div className="atlas-board">
        {BOARD_COLUMNS.map((col) => {
          const colTasks = tasks.filter((t) => boardColumn(t.status) === col.id);
          return (
            <section key={col.id} className="atlas-board-col" aria-label={col.label}>
              <h3>
                {col.label}
                <span className="atlas-board-count">{colTasks.length}</span>
              </h3>
              {colTasks.length === 0 && (
                <p className="atlas-board-empty">Nothing here.</p>
              )}
              {colTasks.map((task) => {
                const clickable = Boolean(
                  onSelectSession &&
                    sessionsById.current.has(task.session_id || task.id),
                );
                return (
                  <article
                    key={task.id}
                    className={`atlas-task ${col.id === "needs_you" ? "needs" : ""}`}
                  >
                    <div className="atlas-task-head">
                      <AgentIcon agent={task.agent} size={15} />
                      <span>{task.agent}</span>
                      <span className="atlas-task-status">{task.status}</span>
                    </div>
                    <h4>{task.title}</h4>
                    {task.detail && <p>{task.detail}</p>}
                    {typeof task.progress === "number" && (
                      <div
                        className="atlas-progress"
                        role="progressbar"
                        aria-valuenow={Math.round(task.progress)}
                        aria-valuemin={0}
                        aria-valuemax={100}
                        aria-label={`${task.title} progress`}
                      >
                        <i style={{ width: `${task.progress}%` }} />
                      </div>
                    )}
                    <div className="atlas-task-foot">
                      {task.cwd && <span className="mono">{task.cwd}</span>}
                      {clickable && (
                        <button
                          type="button"
                          className="chat-link"
                          onClick={() => openTask(task)}
                        >
                          Open chat
                        </button>
                      )}
                    </div>
                  </article>
                );
              })}
            </section>
          );
        })}
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* Memory                                                              */
/* ------------------------------------------------------------------ */

const MEMORY_KINDS = ["fact", "preference", "rule", "decision", "project"];
const MEMORY_SCOPES = ["global", "project", "session"];

function Memory() {
  const [items, setItems] = useState<MemoryItem[]>([]);
  const [query, setQuery] = useState("");
  const [unavailable, setUnavailable] = useState(false);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [draft, setDraft] = useState("");
  const [kind, setKind] = useState("preference");
  const [scope, setScope] = useState("global");
  const [editing, setEditing] = useState<string>("");
  const [editText, setEditText] = useState("");
  const [forgetting, setForgetting] = useState<string>("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(async (q = "") => {
    setLoading(true);
    try {
      const r = await api.atlasMemory(q);
      const raw = (r.memories || r.items || r.memory || []) as unknown[];
      setItems(raw.map(parseMemory).filter(Boolean) as MemoryItem[]);
      setUnavailable(false);
      setError("");
    } catch (e) {
      if (isUnavailable(e)) setUnavailable(true);
      else setError(errorMessage(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    const t = window.setTimeout(() => void load(query.trim()), 250);
    return () => window.clearTimeout(t);
  }, [query, load]);

  const act = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError("");
    try {
      await fn();
      await load(query.trim());
    } catch (e) {
      if (isUnavailable(e)) setUnavailable(true);
      else setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };

  if (unavailable)
    return (
      <div className="atlas-panel-empty" role="status">
        <BrainCircuit size={26} strokeWidth={1.5} aria-hidden="true" />
        <p>
          <strong>Operator memory isn't available yet.</strong> The memory
          endpoint returned 404/501, so nothing is being stored behind your
          back. When it lands, everything Atlas remembers is listed, editable
          and forgettable here — and saying “remember…” / “forget that” in
          chat writes to the same built-in Atlas store. No vault, notes app
          or extra setup is required; memory is Atlas's own.
        </p>
        <button type="button" className="btn" onClick={() => void load()}>
          Check again
        </button>
      </div>
    );

  return (
    <div className="atlas-memory">
      <div className="atlas-panel-note">
        Everything Atlas remembers, in the open — Atlas's own built-in
        store, no vault or notes app required. Edit it, pin it, or forget
        it; contradictions supersede, secrets are never stored.
      </div>
      {error && <div className="atlas-panel-error" role="alert">{error}</div>}
      <form
        className="atlas-memory-add"
        onSubmit={(e) => {
          e.preventDefault();
          if (!draft.trim()) return;
          void act(async () => {
            await api.atlasMemoryAdd({ text: draft.trim(), kind, scope });
            setDraft("");
          });
        }}
      >
        <label className="sr-only" htmlFor="atlas-memory-text">
          Remember this
        </label>
        <input
          id="atlas-memory-text"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          placeholder="Remember… e.g. Always run web tests before saying done"
        />
        <select
          aria-label="Memory kind"
          value={kind}
          onChange={(e) => setKind(e.target.value)}
        >
          {MEMORY_KINDS.map((k) => (
            <option key={k} value={k}>{k}</option>
          ))}
        </select>
        <select
          aria-label="Memory scope"
          value={scope}
          onChange={(e) => setScope(e.target.value)}
        >
          {MEMORY_SCOPES.map((s) => (
            <option key={s} value={s}>{s}</option>
          ))}
        </select>
        <button type="submit" className="btn btn-primary" disabled={busy || !draft.trim()}>
          Remember
        </button>
      </form>
      <input
        className="atlas-memory-search"
        type="search"
        aria-label="Search memory"
        placeholder="Search memory"
        value={query}
        onChange={(e) => setQuery(e.target.value)}
      />
      {loading && !items.length && (
        <div className="skeleton" style={{ height: 120 }} aria-busy="true" />
      )}
      {!loading && !items.length && (
        <p className="atlas-board-empty">
          {query.trim() ? "No memories match." : "Nothing remembered yet."}
        </p>
      )}
      <ul className="atlas-memory-list">
        {items.map((m) => (
          <li key={m.id} className="atlas-memory-item">
            <div className="atlas-memory-main">
              {editing === m.id ? (
                <form
                  onSubmit={(e) => {
                    e.preventDefault();
                    void act(async () => {
                      await api.atlasMemoryPatch(m.id, { text: editText.trim() });
                      setEditing("");
                    });
                  }}
                >
                  <label className="sr-only" htmlFor={`mem-${m.id}`}>Edit memory</label>
                  <input
                    id={`mem-${m.id}`}
                    value={editText}
                    onChange={(e) => setEditText(e.target.value)}
                    autoFocus
                  />
                  <button type="submit" className="btn btn-primary" disabled={busy || !editText.trim()}>
                    Save
                  </button>
                  <button type="button" className="btn" onClick={() => setEditing("")}>
                    Cancel
                  </button>
                </form>
              ) : (
                <>
                  <p>{m.text}</p>
                  <div className="atlas-memory-meta">
                    <span className="atlas-chip">{m.kind}</span>
                    <span className="atlas-chip">{m.scope}</span>
                    {m.pinned && <span className="atlas-chip on">pinned</span>}
                    {m.local_only && <span className="atlas-chip">local only</span>}
                    {m.source && <span>{m.source}</span>}
                    {typeof m.confidence === "number" && (
                      <span>{Math.round(m.confidence * 100)}% sure</span>
                    )}
                  </div>
                </>
              )}
            </div>
            {editing !== m.id && (
              <div className="atlas-memory-actions">
                <button
                  type="button"
                  className="chat-hbtn chat-hbtn-ic"
                  aria-label={m.pinned ? `Unpin: ${m.text}` : `Pin: ${m.text}`}
                  title={m.pinned ? "Unpin" : "Pin (always in context)"}
                  disabled={busy}
                  onClick={() =>
                    void act(() => api.atlasMemoryPatch(m.id, { pinned: !m.pinned }))
                  }
                >
                  {m.pinned
                    ? <PinOff size={14} strokeWidth={1.75} aria-hidden="true" />
                    : <Pin size={14} strokeWidth={1.75} aria-hidden="true" />}
                </button>
                <button
                  type="button"
                  className="chat-hbtn"
                  disabled={busy}
                  onClick={() => { setEditing(m.id); setEditText(m.text); }}
                >
                  Edit
                </button>
                {forgetting === m.id ? (
                  <>
                    <button
                      type="button"
                      className="chat-hbtn atlas-danger"
                      disabled={busy}
                      onClick={() =>
                        void act(async () => {
                          await api.atlasMemoryForget(m.id);
                          setForgetting("");
                        })
                      }
                    >
                      Forget it
                    </button>
                    <button
                      type="button"
                      className="chat-hbtn"
                      onClick={() => setForgetting("")}
                    >
                      Keep
                    </button>
                  </>
                ) : (
                  <button
                    type="button"
                    className="chat-hbtn chat-hbtn-ic atlas-danger"
                    aria-label={`Forget: ${m.text}`}
                    title="Forget this memory"
                    disabled={busy}
                    onClick={() => setForgetting(m.id)}
                  >
                    <Trash2 size={14} strokeWidth={1.75} aria-hidden="true" />
                  </button>
                )}
              </div>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* Settings: Auto-Best caps, wake, kill switch, undo                   */
/* ------------------------------------------------------------------ */

function Settings() {
  const { brain, unavailable: brainUnavailable } = useBrain("voice");
  const [settings, setSettings] = useState<OperatorSettings>(loadLocalSettings);
  const [synced, setSynced] = useState<boolean | null>(null);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState("");
  const [busy, setBusy] = useState(false);
  const [confirmKill, setConfirmKill] = useState(false);
  const [undoLabel, setUndoLabel] = useState("");
  const [undoAvailable, setUndoAvailable] = useState<boolean | null>(null);
  const [previewing, setPreviewing] = useState(false);
  const previewAudio = useRef<HTMLAudioElement | null>(null);
  const edgeVoiceSaveSeq = useRef(0);

  const previewVoice = async (
    provider = settings.voice_provider,
    preset?: EdgeVoicePreset,
  ) => {
    setPreviewing(true);
    setError("");
    try {
      const { blob } = await api.atlasTts(
        "Hello Dominic, this is Atlas. Checking Claude now.",
        {
          atlas_voice_provider: provider,
          atlas_edge_voice: preset?.edge_voice ?? settings.edge_voice,
          atlas_kokoro_voice: settings.kokoro_voice,
          atlas_kokoro_blend_voice: settings.kokoro_blend_voice,
          atlas_kokoro_blend_weight: String(Math.round(settings.kokoro_blend_weight)),
          atlas_voice_speed: String(preset?.voice_speed ?? settings.voice_speed),
          atlas_voice_pitch_hz: String(
            preset?.voice_pitch_hz ?? settings.voice_pitch_hz),
          atlas_nvidia_voice: settings.nvidia_voice,
        });
      const url = URL.createObjectURL(blob);
      previewAudio.current?.pause();
      const audio = new Audio(url);
      previewAudio.current = audio;
      /* Preview says "this is Atlas" — hold the wake guard while it
         plays so Atlas cannot wake itself. Source-tagged, and
         idle is broadcast on EVERY exit (ended/pause/error/play
         rejection): a preview that failed after "speaking" used
         to wedge wake paused with no idle ever coming. */
      const phase = (ph: string) =>
        window.dispatchEvent(new window.CustomEvent(
          "atlas:voice-phase",
          { detail: { phase: ph, source: "voice-preview" } }));
      audio.onended = () => { URL.revokeObjectURL(url); phase("idle"); };
      audio.onpause = () => phase("idle");
      audio.onerror = () => phase("idle");
      phase("speaking");
      try {
        await audio.play();
      } catch (e) {
        phase("idle");
        throw e;
      }
    } catch (e) {
      window.dispatchEvent(new window.CustomEvent(
        "atlas:voice-phase",
        { detail: { phase: "idle", source: "voice-preview" } }));
      setError(`Voice preview failed: ${errorMessage(e)}`);
    } finally {
      setPreviewing(false);
    }
  };

  useEffect(() => {
    let live = true;
    api.atlasSettings()
      .then((r) => {
        if (!live) return;
        /* Server payload has no wake/voice-replies fields; parsing it
           wholesale reset wake to the default and lost an explicit
           off. Local-only fields stay local. */
        setSettings((local) => ({
          ...parseSettings(r),
          wake_foreground: local.wake_foreground,
          voice_replies: local.voice_replies,
        }));
        setSynced(true);
      })
      .catch((e) => {
        if (!live) return;
        setSynced(isUnavailable(e) ? false : null);
        if (!isUnavailable(e)) setError(errorMessage(e));
      });
    api.atlasUndoState()
      .then((r) => {
        if (!live) return;
        setUndoAvailable(Boolean(r.available ?? r.undo_id ?? r.label));
        setUndoLabel(str(r.label) || str(r.description));
      })
      .catch((e) => {
        if (live && isUnavailable(e)) setUndoAvailable(false);
      });
    return () => { live = false; };
  }, []);

  const patch = (p: Partial<OperatorSettings>) =>
    setSettings((s) => ({ ...s, ...p }));

  const selectEdgeVoice = async (edge_voice: string) => {
    const seq = ++edgeVoiceSaveSeq.current;
    setSettings((s) => ({ ...s, edge_voice }));
    saveLocalSettings({ ...loadLocalSettings(), edge_voice });
    setError("");
    setSaved("");
    try {
      await api.atlasSaveSettings({ atlas_edge_voice: edge_voice });
      if (seq !== edgeVoiceSaveSeq.current) return;
      setSynced(true);
      setSaved("Edge voice saved.");
    } catch (e) {
      if (seq !== edgeVoiceSaveSeq.current) return;
      if (isUnavailable(e)) {
        setSynced(false);
        setSaved("Edge voice saved on this device only — the settings endpoint isn't available yet.");
      } else {
        setError(errorMessage(e));
      }
    }
  };

  const applyEdgePreset = async (preset: EdgeVoicePreset) => {
    const seq = ++edgeVoiceSaveSeq.current;
    const next = {
      ...settings,
      voice_provider: "auto",
      edge_voice: preset.edge_voice,
      voice_speed: preset.voice_speed,
      voice_pitch_hz: preset.voice_pitch_hz,
    };
    setSettings(next);
    saveLocalSettings({
      ...loadLocalSettings(),
      voice_provider: "auto",
      edge_voice: preset.edge_voice,
      voice_speed: preset.voice_speed,
      voice_pitch_hz: preset.voice_pitch_hz,
    });
    setError("");
    setSaved("");
    try {
      await api.atlasSaveSettings({
        atlas_voice_provider: "auto",
        atlas_edge_voice: preset.edge_voice,
        atlas_voice_speed: String(preset.voice_speed),
        atlas_voice_pitch_hz: String(preset.voice_pitch_hz),
      });
      if (seq === edgeVoiceSaveSeq.current) {
        setSynced(true);
        setSaved(`${preset.label} saved.`);
      }
    } catch (e) {
      if (seq === edgeVoiceSaveSeq.current) {
        if (isUnavailable(e)) {
          setSynced(false);
          setSaved(`${preset.label} saved on this device only — the settings endpoint isn't available yet.`);
        } else {
          setError(errorMessage(e));
        }
      }
    }
    await previewVoice("edge", preset);
  };

  const save = async () => {
    const problem = capsError(settings);
    if (problem) {
      setError(problem);
      return;
    }
    setBusy(true);
    setError("");
    setSaved("");
    saveLocalSettings(settings);
    try {
      const r = await api.atlasSaveSettings({
        atlas_brain_policy: settings.policy,
        atlas_paid_per_turn_cap_usd: settings.per_turn_cap_usd === null
          ? "0.5" : String(settings.per_turn_cap_usd),
        atlas_paid_daily_cap_usd: settings.per_day_cap_usd === null
          ? "2" : String(settings.per_day_cap_usd),
        atlas_paid_allowlist: settings.paid_providers.join(","),
        atlas_voice_provider: settings.voice_provider,
        atlas_edge_voice: settings.edge_voice,
        atlas_kokoro_voice: settings.kokoro_voice,
        atlas_kokoro_blend_voice: settings.kokoro_blend_voice,
        atlas_kokoro_blend_weight: String(Math.round(settings.kokoro_blend_weight)),
        atlas_voice_speed: String(settings.voice_speed),
        atlas_voice_pitch_hz: String(settings.voice_pitch_hz),
        atlas_stt_provider: settings.stt_provider,
        atlas_voice_filler: String(settings.voice_filler),
        atlas_nvidia_voice: settings.nvidia_voice,
      });
      setSettings((local) => ({
        ...parseSettings(r),
        wake_foreground: local.wake_foreground,
        voice_replies: local.voice_replies,
      }));
      setSynced(true);
      setSaved("Saved.");
    } catch (e) {
      if (isUnavailable(e)) {
        setSynced(false);
        setSaved("Saved on this device only — the settings endpoint isn't available yet, so the server brain policy is unchanged.");
      } else {
        setError(errorMessage(e));
      }
    } finally {
      setBusy(false);
    }
  };

  const toggleKill = async () => {
    const next = !settings.kill_switch;
    if (next && !confirmKill) {
      setConfirmKill(true);
      return;
    }
    setConfirmKill(false);
    setBusy(true);
    setError("");
    try {
      await api.atlasKillSwitch(next);
      patch({ kill_switch: next });
      saveLocalSettings({ ...settings, kill_switch: next });
      setSaved(next
        ? "Kill switch engaged — Atlas operator actions are stopped."
        : "Kill switch released.");
    } catch (e) {
      if (isUnavailable(e)) {
        setError("Kill switch endpoint isn't available yet — nothing was stopped server-side. Use Stop on the running turn.");
      } else setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };

  const undo = async () => {
    setBusy(true);
    setError("");
    try {
      const r = await api.atlasUndo();
      setSaved(str(r.detail) || str(r.label) || "Undone.");
      setUndoAvailable(false);
      setUndoLabel("");
    } catch (e) {
      if (isUnavailable(e)) {
        setUndoAvailable(false);
        setError("Undo isn't available yet — the undo endpoint returned 404/501.");
      } else setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };

  const capValue = (v: number | null) => (v === null ? "" : String(v));
  const capParse = (v: string) => {
    const n = Number(v);
    return v.trim() === "" || !Number.isFinite(n) ? null : n;
  };

  return (
    <div className="atlas-settings">
      <div className="atlas-settings-row">
        <div>
          <strong>Current brain</strong>
          <p>Voice lane, chosen per turn. Paid is never used silently.</p>
        </div>
        <BrainPill brain={brain} unavailable={brainUnavailable} />
      </div>
      {error && <div className="atlas-panel-error" role="alert">{error}</div>}
      {saved && <div className="atlas-panel-note" role="status">{saved}</div>}
      {synced === false && (
        <div className="atlas-panel-note" role="status">
          Settings endpoint unavailable (404/501): choices below save on this
          device only until the backend lane lands.
        </div>
      )}

      <fieldset className="atlas-fieldset">
        <legend>Brain policy</legend>
        <label className="atlas-radio">
          <input
            type="radio"
            name="atlas-policy"
            checked={settings.policy === "auto_free"}
            onChange={() => patch({ policy: "auto_free" })}
          />
          <span>
            <strong>Auto-Free</strong> (default) — free, keyless and local
            brains only, even if paid keys exist. A key's presence is not
            consent to spend.
          </span>
        </label>
        <label className="atlas-radio">
          <input
            type="radio"
            name="atlas-policy"
            checked={settings.policy === "auto_best"}
            onChange={() => patch({ policy: "auto_best" })}
          />
          <span>
            <strong>Auto-Best</strong> — paid brains allowed inside the caps
            below. First paid use is carded; unknown price always asks.
          </span>
        </label>
        <div className="atlas-caps">
          <label>
            Per-turn cap (USD)
            <input
              type="number"
              min="0"
              step="0.01"
              inputMode="decimal"
              placeholder="No cap"
              disabled={settings.policy !== "auto_best"}
              value={capValue(settings.per_turn_cap_usd)}
              onChange={(e) => patch({ per_turn_cap_usd: capParse(e.target.value) })}
            />
          </label>
          <label>
            Per-day cap (USD)
            <input
              type="number"
              min="0"
              step="0.01"
              inputMode="decimal"
              placeholder="No cap"
              disabled={settings.policy !== "auto_best"}
              value={capValue(settings.per_day_cap_usd)}
              onChange={(e) => patch({ per_day_cap_usd: capParse(e.target.value) })}
            />
          </label>
          <label className="atlas-caps-wide">
            Paid providers allowed (comma-separated, blank = any with a key)
            <input
              type="text"
              placeholder="e.g. openai, anthropic"
              disabled={settings.policy !== "auto_best"}
              value={settings.paid_providers.join(", ")}
              onChange={(e) =>
                patch({
                  paid_providers: e.target.value
                    .split(",").map((s) => s.trim()).filter(Boolean),
                })
              }
            />
          </label>
        </div>
      </fieldset>

      <fieldset className="atlas-fieldset">
        <legend>Voice</legend>
        <label className="atlas-check">
          <input
            type="checkbox"
            checked={settings.voice_replies}
            onChange={(e) => patch({ voice_replies: e.target.checked })}
          />
          <span>Speak replies to voice messages (tap stop any time).</span>
        </label>
        <label className="atlas-check">
          <input
            type="checkbox"
            checked={settings.wake_foreground}
            onChange={(e) => patch({ wake_foreground: e.target.checked })}
          />
          <span>
            Wake word (on by default) — say “Atlas” then your command anywhere in the dashboard; the logo pulses and Atlas answers in place, no menu. Click the logo for the menu. Starts after your first tap; toggle it here or in the floating panel.
          </span>
        </label>
        <p className="atlas-limits">{WAKE_LIMITS}</p>
        <div className="atlas-caps">
          <label>
            Voice provider
            <select
              aria-label="Voice provider"
              value={settings.voice_provider}
              onChange={(e) => patch({ voice_provider: e.target.value })}
            >
              <option value="auto">Auto — Edge, then Piper (free, no key)</option>
              <option value="edge">Edge neural (fast, Microsoft)</option>
              <option value="piper">Piper (local, offline)</option>
              <option value="browser">Browser voice</option>
            </select>
          </label>
          <label>
            Speech recognition
            <select
              aria-label="Speech recognition provider"
              value={settings.stt_provider}
              onChange={(e) => patch({ stt_provider: e.target.value })}
            >
              <option value="auto">Auto — Moonshine, then Whisper (free, no key)</option>
              <option value="moonshine">Moonshine tiny (local, fastest)</option>
              <option value="whisper">Local Whisper (offline)</option>
              <option value="browser">Browser dictation</option>
            </select>
          </label>
          <label className="atlas-check">
            <input
              type="checkbox"
              checked={settings.voice_filler}
              onChange={(e) => patch({ voice_filler: e.target.checked })}
            />
            Say “One moment” while Atlas thinks
          </label>
          <div className="atlas-caps-field">
            <label htmlFor="atlas-edge-voice">Edge voice</label>
            <div className="atlas-voice-picker">
              <select
                id="atlas-edge-voice"
                aria-label="Edge voice"
                value={settings.edge_voice}
                onChange={(e) => void selectEdgeVoice(e.target.value)}
              >
                {!EDGE_VOICE_OPTIONS.some((v) => v.id === settings.edge_voice) && (
                  <option value={settings.edge_voice}>
                    {settings.edge_voice.replace("Neural", "")} · current
                  </option>
                )}
                <optgroup label="British English">
                  {EDGE_VOICE_OPTIONS.filter((v) => v.locale === "en-GB").map((v) => (
                    <option key={v.id} value={v.id}>
                      {v.label} · {v.gender} · {v.style}
                    </option>
                  ))}
                </optgroup>
                <optgroup label="American English">
                  {EDGE_VOICE_OPTIONS.filter((v) => v.locale === "en-US").map((v) => (
                    <option key={v.id} value={v.id}>
                      {v.label} · {v.gender} · {v.style}
                    </option>
                  ))}
                </optgroup>
              </select>
              <button
                type="button" className="btn" disabled={previewing}
                onClick={() => void previewVoice("edge")}
              >
                {previewing ? "Synthesising…" : "Preview"}
              </button>
            </div>
          </div>
          <label>
            Speaking speed: {settings.voice_speed.toFixed(2)}×
            <input
              type="range" min="0.5" max="1.5" step="0.01"
              aria-label="Speaking speed"
              value={settings.voice_speed}
              onChange={(e) => patch({ voice_speed: Number(e.target.value) })}
            />
          </label>
          <label>
            Edge pitch: {settings.voice_pitch_hz > 0 ? "+" : ""}
            {settings.voice_pitch_hz}Hz
            <input
              type="range" min="-50" max="50" step="1"
              aria-label="Edge pitch offset in hertz"
              value={settings.voice_pitch_hz}
              onChange={(e) => patch({ voice_pitch_hz: Number(e.target.value) })}
            />
          </label>
          <div className="atlas-caps-field atlas-caps-wide">
            <span>British male presets</span>
            <div className="atlas-voice-presets">
              {EDGE_VOICE_PRESETS.map((preset) => {
                const active =
                  settings.edge_voice === preset.edge_voice &&
                  settings.voice_speed === preset.voice_speed &&
                  settings.voice_pitch_hz === preset.voice_pitch_hz;
                return (
                  <button
                    key={preset.id}
                    type="button"
                    className={active ? "btn atlas-preset-active" : "btn"}
                    aria-pressed={active}
                    disabled={previewing}
                    onClick={() => void applyEdgePreset(preset)}
                  >
                    <span>{preset.label}</span>
                    <small>{preset.detail}</small>
                  </button>
                );
              })}
            </div>
          </div>
        </div>
        <div>
          <button
            type="button" className="btn" disabled={previewing}
            onClick={() => void previewVoice()}
          >
            {previewing ? "Synthesising preview…" : "Preview voice"}
          </button>
        </div>
        <p className="atlas-limits">
          Voice in/out is free with no keys: local Moonshine
          recognition and Edge speech (Piper fallback; reply text
          goes to Microsoft when Edge is used).
        </p>
      </fieldset>

      <div className="atlas-settings-actions">
        <button type="button" className="btn btn-primary" disabled={busy} onClick={() => void save()}>
          Save settings
        </button>
        <button
          type="button"
          className="btn"
          disabled={busy || undoAvailable === false}
          title={undoAvailable === false
            ? "Undo endpoint isn't available yet"
            : undoLabel || "Undo the last operator action"}
          onClick={() => void undo()}
        >
          <Undo2 size={14} strokeWidth={1.75} aria-hidden="true" />
          {undoLabel ? `Undo: ${undoLabel}` : "Undo last action"}
        </button>
      </div>

      <fieldset className="atlas-fieldset atlas-kill">
        <legend>Kill switch</legend>
        <p>
          Stops Atlas operator actions immediately. The model can never
          disable this — only you, here or by saying “stop”.
          {settings.kill_switch && <strong> Currently engaged.</strong>}
        </p>
        <button
          type="button"
          className={`btn ${settings.kill_switch ? "" : "atlas-kill-btn"}`}
          disabled={busy}
          aria-pressed={settings.kill_switch}
          onClick={() => void toggleKill()}
        >
          <OctagonX size={15} strokeWidth={1.75} aria-hidden="true" />
          {settings.kill_switch
            ? "Release kill switch"
            : confirmKill
              ? "Tap again to engage"
              : "Engage kill switch"}
        </button>
        {confirmKill && !settings.kill_switch && (
          <button type="button" className="btn" onClick={() => setConfirmKill(false)}>
            Cancel
          </button>
        )}
      </fieldset>
    </div>
  );
}

/* ------------------------------------------------------------------ */

const TABS: { id: OperatorView; label: string; icon: typeof KanbanSquare }[] = [
  { id: "board", label: "Delegation board", icon: KanbanSquare },
  { id: "memory", label: "Memory", icon: BrainCircuit },
  { id: "settings", label: "Settings", icon: Settings2 },
];

export default function OperatorPanel({
  view,
  onView,
  onClose,
  onSelectSession,
}: {
  view: OperatorView;
  onView: (v: OperatorView) => void;
  onClose: () => void;
  onSelectSession?: (s: Session) => void;
}) {
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const prevFocus = document.activeElement as HTMLElement | null;
    const prevOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    box.current
      ?.querySelector<HTMLElement>("[data-atlas-tab][aria-selected='true']")
      ?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => {
      document.body.style.overflow = prevOverflow;
      window.removeEventListener("keydown", onKey);
      prevFocus?.focus?.();
    };
  }, [onClose]);

  return createPortal(
    <div className="atlas-panel-scrim" onMouseDown={(e) => {
      if (e.target === e.currentTarget) onClose();
    }}>
      <div
        ref={box}
        className="atlas-panel"
        role="dialog"
        aria-modal="true"
        aria-label="Atlas Operator"
      >
        <header className="atlas-panel-head">
          <AgentIcon agent="atlas" size={24} />
          <div>
            <h2>Atlas Operator</h2>
            <p>Delegation, memory and brain policy</p>
          </div>
          <button
            type="button"
            className="chat-hbtn chat-hbtn-ic atlas-panel-close"
            aria-label="Close Atlas Operator"
            onClick={onClose}
          >
            <X size={17} strokeWidth={1.75} aria-hidden="true" />
          </button>
        </header>
        <div className="atlas-panel-tabs" role="tablist" aria-label="Operator sections">
          {TABS.map((t) => (
            <button
              key={t.id}
              type="button"
              role="tab"
              data-atlas-tab
              aria-selected={view === t.id}
              className={`atlas-panel-tab ${view === t.id ? "on" : ""}`}
              onClick={() => onView(t.id)}
            >
              <t.icon size={14} strokeWidth={1.75} aria-hidden="true" />
              {t.label}
            </button>
          ))}
        </div>
        <div className="atlas-panel-body">
          {view === "board" && (
            <Board onSelectSession={onSelectSession} onClose={onClose} />
          )}
          {view === "memory" && <Memory />}
          {view === "settings" && <Settings />}
        </div>
      </div>
    </div>,
    document.body,
  );
}
