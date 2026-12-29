import { useMemo, useState } from "react";
import { Check, RotateCcw } from "lucide-react";
import { Card, PageHead } from "../components/ui";
import {
  DEFAULT_APPEARANCE,
  THEMES,
  applyAppearance,
  loadAppearance,
  saveAppearance,
  type Appearance as AppearanceState,
} from "../lib/appearance";

/* Settings → Appearance. Every control live-applies (apply + save) the
   moment it changes — there is no Save button to forget. The page codes
   against lib/appearance's contract (Appearance / DEFAULT_APPEARANCE /
   load / save / apply / THEMES) and normalises THEMES + field aliases at
   runtime, so it stays correct whichever exact ids/shapes that module
   ships: updates write every alias key already present on the loaded
   object (plus the canonical key when none is), and unknown fields on
   the object are carried through untouched. */

type Loose = Record<string, unknown>;
const loose = (a: AppearanceState): Loose => a as unknown as Loose;

function read(a: AppearanceState, keys: string[]): unknown {
  const o = loose(a);
  for (const k of keys) if (o[k] !== undefined) return o[k];
  return undefined;
}

/** Next state with `value` written to every alias key the loaded object
 *  already carries (so applyAppearance sees the key it reads), falling
 *  back to the canonical first key. */
function write(
  a: AppearanceState,
  keys: string[],
  value: unknown,
): AppearanceState {
  const o: Loose = { ...loose(a) };
  const present = keys.filter((k) => k in o);
  for (const k of present.length ? present : [keys[0]]) o[k] = value;
  return o as unknown as AppearanceState;
}

const KEYS = {
  theme: ["theme", "themeId", "preset"],
  accent: ["accent", "accentColor", "accentColour"],
  font: ["font", "fontFamily", "typeface"],
  textSize: ["textSize", "fontSize", "textScale", "fontScale", "scale"],
  cursor: ["cursor", "cursorStyle"],
  glow: ["glow", "glowIntensity", "animation", "animations", "motion"],
  density: ["density"],
} as const;

type ColourKey =
  | "background" | "surface" | "text" | "border"
  | "diffAdd" | "diffDel" | "diffAddBg" | "diffDelBg"
  | "bubble" | "codeBg" | "success" | "warning" | "error" | "info";

/* Diff presets: [added text, added bg, removed text, removed bg].
   null preset = back to the theme's own +/- colours. */
const DIFF_PRESETS: {
  label: string;
  value: [string, string, string, string] | null;
}[] = [
  { label: "Theme", value: null },
  { label: "Green / red", value: ["#4ade80", "#12291a", "#f87171", "#2d1518"] },
  { label: "Grey", value: ["#d4d4d4", "#262626", "#8a8a8a", "#171717"] },
  { label: "Blue / amber", value: ["#60a5fa", "#12233d", "#fbbf24", "#2e2410"] },
  { label: "Purple / pink", value: ["#c084fc", "#241335", "#f472b6", "#2d1220"] },
  { label: "Teal / orange", value: ["#2dd4bf", "#0c2b28", "#fb923c", "#2e1c0e"] },
  { label: "High contrast", value: ["#00ff88", "#00331a", "#ff3355", "#330011"] },
];

/* ---- Themes ---------------------------------------------------------- */

type ThemeCard = {
  id: string;
  label: string;
  sub: string;
  /** [bg, surface, accent, accent2/text] for the mini preview. */
  swatches: [string, string, string, string];
};

/* Preview palettes per preset, used when THEMES doesn't carry colours
   of its own. Matched on id/label so either naming works. */
const FALLBACK: { match: RegExp; card: ThemeCard }[] = [
  {
    match: /atlas|blue|purple/i,
    card: {
      id: "atlas",
      label: "Atlas Blue/Purple",
      sub: "Blue into violet on near-black",
      swatches: ["#05060f", "#10142b", "#4f7cff", "#a259ff"],
    },
  },
  {
    match: /orange|classic|ember/i,
    card: {
      id: "classic",
      label: "Classic Orange",
      sub: "Warm ember on black",
      swatches: ["#050303", "#14100b", "#c9712e", "#f4ede3"],
    },
  },
  {
    match: /mono|black|grey|gray/i,
    card: {
      id: "mono",
      label: "Mono Black",
      sub: "No colour, just contrast",
      swatches: ["#000000", "#161616", "#e8e8e8", "#8a8a8a"],
    },
  },
  {
    match: /green|terminal|matrix/i,
    card: {
      id: "terminal",
      label: "Green Terminal",
      sub: "Phosphor green, console feel",
      swatches: ["#020a04", "#07170c", "#2ee66b", "#b6ffd0"],
    },
  },
];

function themeCards(): ThemeCard[] {
  const raw: unknown = THEMES;
  const entries: [string, Loose][] = Array.isArray(raw)
    ? raw.map((t) => {
        const o = (t ?? {}) as Loose;
        return [String(o.id ?? o.value ?? o.key ?? ""), o];
      })
    : raw && typeof raw === "object"
      ? Object.entries(raw as Record<string, unknown>).map(([k, v]) => [
          k,
          (v ?? {}) as Loose,
        ])
      : [];
  const cards = entries
    .filter(([id]) => id)
    .map(([id, o]) => {
      const label = String(o.label ?? o.name ?? o.title ?? id);
      const fb = FALLBACK.find((f) => f.match.test(`${id} ${label}`))?.card;
      const colours = [o.bg, o.background, o.surface, o.accent, o.accent2, o.text]
        .filter((c): c is string => typeof c === "string");
      const listed = Array.isArray(o.swatches)
        ? (o.swatches as unknown[]).filter(
            (c): c is string => typeof c === "string",
          )
        : Array.isArray(o.colors)
          ? (o.colors as unknown[]).filter(
              (c): c is string => typeof c === "string",
            )
          : [];
      const pool = listed.length ? listed : colours;
      /* lib/appearance swatches are [background, surface, accent, text]. */
      const swatches = (
        pool.length >= 3
          ? [pool[0], pool[1] ?? pool[0], pool[2], pool[3] ?? pool[2]]
          : (fb?.swatches ?? ["#050505", "#141414", "#888888", "#eeeeee"])
      ) as ThemeCard["swatches"];
      return {
        id,
        /* Fuller card names than the engine's short labels. */
        label: fb?.label ?? label,
        sub: String(o.desc ?? o.sub ?? o.description ?? fb?.sub ?? ""),
        swatches,
      };
    });
  return cards.length ? cards : FALLBACK.map((f) => f.card);
}

/* ---- Option sets ----------------------------------------------------- */

const ACCENTS: { label: string; value: string }[] = [
  { label: "Atlas blue", value: "#4f7cff" },
  { label: "Violet", value: "#a259ff" },
  { label: "Ember orange", value: "#c9712e" },
  { label: "Terminal green", value: "#2ee66b" },
  { label: "Teal", value: "#2dd4bf" },
  { label: "Amber", value: "#e0b45c" },
  { label: "Rose", value: "#f472b6" },
  { label: "Red", value: "#e0775f" },
  { label: "White", value: "#e8e8e8" },
];

const FONTS = [
  { id: "geist", label: "Geist", stack: '"Geist Variable", Geist, sans-serif' },
  { id: "inter", label: "Inter", stack: 'Inter, "Geist Variable", sans-serif' },
  { id: "mono", label: "Mono", stack: '"Geist Mono Variable", ui-monospace, monospace' },
  { id: "system", label: "System", stack: "system-ui, -apple-system, sans-serif" },
  { id: "serif", label: "Serif", stack: '"Newsreader Variable", Georgia, serif' },
];
const CURSORS = [
  { id: "default", label: "Default" },
  { id: "pointer", label: "Pointer" },
  { id: "crosshair", label: "Crosshair" },
  { id: "block", label: "Block" },
  { id: "text", label: "Text" },
  { id: "grab", label: "Grab" },
];
const DENSITIES = [
  { id: "compact", label: "Compact" },
  { id: "comfortable", label: "Comfortable" },
  { id: "spacious", label: "Spacious" },
];
const MOTIONS = [
  { id: "full", label: "Full" },
  { id: "reduced", label: "Reduced" },
  { id: "off", label: "Off" },
];

/* Slider ranges adapt to the unit lib/appearance uses: a 0–1/0.85–1.25
   scale, a px size, or a percentage. Detected from the current value. */
function sliderRange(value: number, kind: "text" | "glow") {
  if (kind === "text") {
    if (value <= 2) return { min: 0.85, max: 1.2, step: 0.01, fmt: (v: number) => `${Math.round(v * 100)}%` };
    if (value <= 30) return { min: 12, max: 18, step: 0.5, fmt: (v: number) => `${v}px` };
    return { min: 85, max: 120, step: 1, fmt: (v: number) => `${Math.round(v)}%` };
  }
  if (value <= 1) return { min: 0, max: 1, step: 0.05, fmt: (v: number) => `${Math.round(v * 100)}%` };
  return { min: 0, max: 100, step: 5, fmt: (v: number) => `${Math.round(v)}%` };
}

/* Arrow-key roving for radio groups (buttons stay Tab-reachable too). */
function rove(e: React.KeyboardEvent) {
  const keys = ["ArrowRight", "ArrowDown", "ArrowLeft", "ArrowUp"];
  if (!keys.includes(e.key)) return;
  const group = (e.currentTarget as HTMLElement).closest('[role="radiogroup"]');
  const items = Array.from(
    group?.querySelectorAll<HTMLElement>('[role="radio"]:not([disabled])') ?? [],
  );
  const idx = items.indexOf(e.currentTarget as HTMLElement);
  if (idx < 0 || !items.length) return;
  e.preventDefault();
  const dir = e.key === "ArrowRight" || e.key === "ArrowDown" ? 1 : -1;
  const next = items[(idx + dir + items.length) % items.length];
  next.focus();
  next.click();
}

export default function Appearance() {
  const [state, setState] = useState<AppearanceState>(() => loadAppearance());
  const themes = useMemo(themeCards, []);

  const update = (next: AppearanceState) => {
    setState(next);
    applyAppearance(next);
    saveAppearance(next);
  };
  const set = (keys: readonly string[], value: unknown) =>
    update(write(state, [...keys], value));

  const themeId = String(read(state, [...KEYS.theme]) ?? themes[0]?.id ?? "");
  const theme = themes.find((t) => t.id === themeId) ?? themes[0];
  const accentRaw = read(state, [...KEYS.accent]);
  const accent =
    typeof accentRaw === "string" && accentRaw ? accentRaw : null;
  const font = String(read(state, [...KEYS.font]) ?? "geist").toLowerCase();
  const cursor = String(read(state, [...KEYS.cursor]) ?? "default").toLowerCase();
  const density = String(
    read(state, [...KEYS.density]) ?? "comfortable",
  ).toLowerCase();
  const textSize = Number(read(state, [...KEYS.textSize]) ?? 1) || 1;
  const glow = Number(read(state, [...KEYS.glow]) ?? 0) || 0;
  const textRange = sliderRange(textSize, "text");
  const glowRange = sliderRange(glow, "glow");
  const isDefault =
    JSON.stringify(state) === JSON.stringify(DEFAULT_APPEARANCE);

  const seg = (
    label: string,
    options: { id: string; label: string; stack?: string }[],
    value: string,
    onPick: (id: string) => void,
  ) => (
    <div className="field">
      <span className="ap-label" id={`ap-${label.replace(/\W+/g, "-")}`}>
        {label}
      </span>
      <div
        className="ap-seg"
        role="radiogroup"
        aria-labelledby={`ap-${label.replace(/\W+/g, "-")}`}
      >
        {options.map((o) => (
          <button
            key={o.id}
            type="button"
            role="radio"
            aria-checked={value === o.id}
            className={`ap-seg-btn ${value === o.id ? "active" : ""}`}
            style={o.stack ? { fontFamily: o.stack } : undefined}
            onKeyDown={rove}
            onClick={() => onPick(o.id)}
          >
            {o.label}
          </button>
        ))}
      </div>
    </div>
  );

  const slider = (
    id: string,
    label: string,
    hint: string,
    value: number,
    range: ReturnType<typeof sliderRange>,
    onChange: (v: number) => void,
  ) => (
    <div className="field">
      <label htmlFor={id}>
        {label} <span className="ap-value">{range.fmt(value)}</span>
      </label>
      <input
        id={id}
        className="ap-range"
        type="range"
        min={range.min}
        max={range.max}
        step={range.step}
        value={value}
        aria-valuetext={range.fmt(value)}
        onChange={(e) => onChange(Number(e.target.value))}
      />
      <div className="hint">{hint}</div>
    </div>
  );

  const pad = density === "compact" ? 6 : density === "spacious" ? 16 : 12;
  const colour = (k: ColourKey): string | null => {
    const v = read(state, [k]);
    return typeof v === "string" && v ? v : null;
  };
  const radius = Number(read(state, ["radius"]) ?? 1);
  const sidebarWidth = Number(read(state, ["sidebarWidth"]) ?? 248) || 248;
  const motion = String(read(state, ["motion"]) ?? "full").toLowerCase();
  const diffPresetActive = (v: [string, string, string, string] | null) =>
    v === null
      ? !colour("diffAdd") && !colour("diffDel") && !colour("diffAddBg") && !colour("diffDelBg")
      : colour("diffAdd") === v[0] && colour("diffDel") === v[2];

  const colourRow = (k: ColourKey, label: string, fallback: string) => {
    const v = colour(k);
    return (
      <div className="ap-colour" key={k}>
        <label className="ap-colour-pick" title={`Pick ${label.toLowerCase()} colour`}>
          <input
            type="color"
            aria-label={`${label} colour`}
            value={v ?? fallback}
            onChange={(e) => set([k], e.target.value)}
          />
          <span
            className="ap-colour-chip"
            style={{ background: v ?? fallback, opacity: v ? 1 : 0.45 }}
            aria-hidden="true"
          />
        </label>
        <span className="ap-colour-label">
          {label}
          <span className="ap-colour-state">{v ? v : "theme"}</span>
        </span>
        <button
          type="button"
          className="btn btn-sm btn-ghost"
          disabled={!v}
          aria-label={`Reset ${label} to theme`}
          onClick={() => set([k], null)}
        >
          Reset
        </button>
      </div>
    );
  };

  return (
    <>
      <style>{`
        .ap-label{display:block;font-size:var(--t-xs);font-weight:600;color:var(--text-2);margin-bottom:4px}
        .ap-value{color:var(--accent);font-family:var(--font-mono);font-weight:600}
        .ap-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:var(--s-3)}
        .ap-theme{text-align:left;border:1px solid var(--border-soft);border-radius:var(--r-2);background:var(--surface-2);padding:var(--s-3);color:var(--text);width:100%}
        .ap-theme:hover{border-color:var(--border)}
        .ap-theme.active{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent)}
        .ap-theme-name{font-weight:600;font-size:var(--t-sm);display:flex;align-items:center;gap:6px}
        .ap-theme-sub{color:var(--text-3);font-size:var(--t-xs);margin-top:2px}
        .ap-mini{display:flex;gap:6px;height:64px;border-radius:var(--r-1);padding:6px;margin-bottom:var(--s-2);overflow:hidden}
        .ap-mini-side{width:26%;border-radius:4px;padding:5px;display:flex;flex-direction:column;gap:4px}
        .ap-mini-main{flex:1;display:flex;flex-direction:column;gap:4px}
        .ap-bar{height:6px;border-radius:3px}
        .ap-swatches{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
        .ap-swatch{width:32px;height:32px;border-radius:50%;border:2px solid var(--border-soft);padding:0}
        .ap-swatch.active{border-color:var(--text);box-shadow:0 0 0 2px var(--accent)}
        .ap-seg{display:inline-flex;flex-wrap:wrap;border:1px solid var(--border);border-radius:var(--r-1);overflow:hidden}
        .ap-seg-btn{padding:7px 14px;font-size:var(--t-sm);color:var(--text-2);background:var(--surface-2);min-height:36px}
        .ap-seg-btn+.ap-seg-btn{border-left:1px solid var(--border-soft)}
        .ap-seg-btn:hover{color:var(--text)}
        .ap-seg-btn.active{background:var(--accent);color:var(--on-accent);font-weight:600}
        .ap-range{width:100%;max-width:420px;accent-color:var(--accent);min-height:32px}
        .ap-cols{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:var(--s-4)}
        @media(max-width:900px){.ap-cols{grid-template-columns:1fr}}
        .ap-preview{border:1px solid var(--border-soft);border-radius:var(--r-2);background:var(--bg);overflow:hidden;display:flex;min-height:280px}
        .ap-pv-side{width:132px;flex:none;background:var(--sidebar,var(--surface));border-right:1px solid var(--border-soft)}
        .ap-pv-item{border-radius:var(--r-1);font-size:var(--t-xs);color:var(--text-2)}
        .ap-pv-item.active{background:var(--accent-wash);color:var(--accent);font-weight:600}
        .ap-pv-main{flex:1;display:flex;flex-direction:column;min-width:0}
        .ap-pv-stat{background:var(--surface);border:1px solid var(--border-soft);border-radius:var(--r-2)}
        .ap-colours{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:6px 18px}
        .ap-colour{display:flex;align-items:center;gap:10px;min-height:44px}
        .ap-colour-pick{position:relative;width:36px;height:36px;flex:none;cursor:pointer}
        .ap-colour-pick input{position:absolute;inset:0;opacity:0;cursor:pointer;width:100%;height:100%}
        .ap-colour-chip{display:block;width:36px;height:36px;border-radius:50%;border:2px solid var(--border)}
        .ap-colour-label{flex:1;font-size:var(--t-sm);color:var(--text);display:flex;flex-direction:column}
        .ap-colour-state{font-size:var(--t-xs);color:var(--text-3);font-family:var(--font-mono)}
        .ap-diff-pv{font-family:var(--font-mono);font-size:var(--t-xs);border:1px solid var(--border-soft);border-radius:var(--r-2);overflow:hidden;margin-top:10px}
        .ap-diff-pv div{padding:5px 10px;white-space:pre;overflow-x:auto}
        .ap-pv-composer{margin-top:auto;display:flex;gap:8px;align-items:center;background:var(--surface);border:1px solid var(--border);border-radius:var(--r-2)}
      `}</style>

      <PageHead
        title="Appearance"
        sub="Theme, colours, diff +/-, type, layout and motion — every change applies instantly. Agent/provider logos are never recoloured."
        actions={
          <button
            type="button"
            className="btn"
            disabled={isDefault}
            onClick={() => update({ ...DEFAULT_APPEARANCE })}
          >
            <RotateCcw size={14} aria-hidden="true" /> Reset all
          </button>
        }
      />

      <div className="ap-cols">
        <div>
          <Card title="Theme" sub="preset palettes for the whole dashboard" style={{ marginBottom: 12 }}>
            <div className="ap-grid" role="radiogroup" aria-label="Theme preset">
              {themes.map((t) => {
                const [bg, surface, acc, acc2] = t.swatches;
                const active = themeId === t.id;
                return (
                  <button
                    key={t.id}
                    type="button"
                    role="radio"
                    aria-checked={active}
                    aria-label={`${t.label} theme`}
                    className={`ap-theme ${active ? "active" : ""}`}
                    onKeyDown={rove}
                    onClick={() => set(KEYS.theme, t.id)}
                  >
                    <span className="ap-mini" style={{ background: bg }} aria-hidden="true">
                      <span className="ap-mini-side" style={{ background: surface }}>
                        <span className="ap-bar" style={{ background: acc, width: "80%" }} />
                        <span className="ap-bar" style={{ background: acc2, opacity: 0.45, width: "65%" }} />
                        <span className="ap-bar" style={{ background: acc2, opacity: 0.3, width: "72%" }} />
                      </span>
                      <span className="ap-mini-main">
                        <span className="ap-bar" style={{ background: acc2, opacity: 0.75, width: "55%" }} />
                        <span className="ap-bar" style={{ background: surface, height: 18 }} />
                        <span className="ap-bar" style={{ background: acc, width: "38%" }} />
                      </span>
                    </span>
                    <span className="ap-theme-name">
                      {t.label}
                      {active && <Check size={14} aria-hidden="true" />}
                    </span>
                    {t.sub && <span className="ap-theme-sub">{t.sub}</span>}
                  </button>
                );
              })}
            </div>
          </Card>

          <Card title="Accent colour" sub="overrides the theme accent; reset returns to the theme's own" style={{ marginBottom: 12 }}>
            <div className="field">
              <span className="ap-label" id="ap-accent-label">Accent</span>
              <div className="ap-swatches" role="radiogroup" aria-labelledby="ap-accent-label">
                {ACCENTS.map((a) => (
                  <button
                    key={a.value}
                    type="button"
                    role="radio"
                    aria-checked={accent?.toLowerCase() === a.value}
                    aria-label={`Accent ${a.label} ${a.value}`}
                    title={`${a.label} ${a.value}`}
                    className={`ap-swatch ${accent?.toLowerCase() === a.value ? "active" : ""}`}
                    style={{ background: a.value }}
                    onKeyDown={rove}
                    onClick={() => set(KEYS.accent, a.value)}
                  />
                ))}
                <label
                  className="btn btn-sm"
                  style={{ cursor: "pointer" }}
                  title="Pick any colour"
                >
                  Custom
                  <input
                    type="color"
                    aria-label="Custom accent colour"
                    value={accent && /^#[0-9a-f]{6}$/i.test(accent) ? accent : (theme?.swatches[2] ?? "#4f7cff")}
                    onChange={(e) => set(KEYS.accent, e.target.value)}
                    style={{ width: 28, height: 22, padding: 0, border: "none", background: "none", cursor: "pointer" }}
                  />
                </label>
                <button
                  type="button"
                  className="btn btn-sm btn-ghost"
                  disabled={!accent}
                  onClick={() => set(KEYS.accent, null)}
                >
                  Reset to theme
                </button>
              </div>
              <div className="hint" role="status">
                {accent
                  ? `Custom accent ${accent} — the theme still sets everything else.`
                  : `Using the ${theme?.label ?? "theme"} accent.`}
              </div>
            </div>
          </Card>

          <Card title="File edits (+ / −)" sub="colours for added and removed lines in diffs and tool calls" style={{ marginBottom: 12 }}>
            <div className="field">
              <span className="ap-label" id="ap-diff-preset">Preset</span>
              <div className="ap-seg" role="radiogroup" aria-labelledby="ap-diff-preset">
                {DIFF_PRESETS.map((preset) => (
                  <button
                    key={preset.label}
                    type="button"
                    role="radio"
                    aria-checked={diffPresetActive(preset.value)}
                    className={`ap-seg-btn ${diffPresetActive(preset.value) ? "active" : ""}`}
                    onKeyDown={rove}
                    onClick={() =>
                      update({
                        ...state,
                        diffAdd: preset.value?.[0] ?? null,
                        diffAddBg: preset.value?.[1] ?? null,
                        diffDel: preset.value?.[2] ?? null,
                        diffDelBg: preset.value?.[3] ?? null,
                      } as AppearanceState)
                    }
                  >
                    {preset.label}
                  </button>
                ))}
              </div>
            </div>
            <div className="ap-colours">
              {colourRow("diffAdd", "Added (+)", "#4ade80")}
              {colourRow("diffAddBg", "Added background", "#12291a")}
              {colourRow("diffDel", "Removed (−)", "#f87171")}
              {colourRow("diffDelBg", "Removed background", "#2d1518")}
            </div>
            <div className="ap-diff-pv" aria-hidden="true">
              <div style={{ background: "var(--diff-add-bg)", color: "var(--diff-add)" }}>+ const atlas = "yours";</div>
              <div style={{ background: "var(--diff-del-bg)", color: "var(--diff-del)" }}>− const atlas = "theirs";</div>
              <div style={{ color: "var(--text-3)" }}>  unchanged context line</div>
            </div>
          </Card>

          <Card title="Custom colours" sub="override any surface — reset hands it back to the theme" style={{ marginBottom: 12 }}>
            <div className="ap-colours">
              {colourRow("background", "Background", "#04060f")}
              {colourRow("surface", "Panels / cards", "#0a0f24")}
              {colourRow("text", "Text", "#eef2ff")}
              {colourRow("border", "Borders", "#2b3565")}
              {colourRow("bubble", "Your chat bubble", "#6d7cff")}
              {colourRow("codeBg", "Code / tool blocks", "#04060f")}
              {colourRow("success", "Success", "#6ee7a0")}
              {colourRow("warning", "Warning", "#f5c86b")}
              {colourRow("error", "Error", "#ff7a7a")}
              {colourRow("info", "Info", "#6cc7ff")}
            </div>
          </Card>

          <Card title="Type, cursor & motion" style={{ marginBottom: 12 }}>
            {seg("Font", FONTS, font, (id) => set(KEYS.font, id))}
            {slider(
              "ap-text-size",
              "Text size",
              "Scales dashboard text. 100% is the designed size.",
              textSize,
              textRange,
              (v) => set(KEYS.textSize, v),
            )}
            {seg("Cursor", CURSORS, cursor, (id) => set(KEYS.cursor, id))}
            {slider(
              "ap-glow",
              "Glow & animation",
              "Accent glow and transition strength. 0% is flat and still.",
              glow,
              glowRange,
              (v) => set(KEYS.glow, v),
            )}
            {seg("Density", DENSITIES, density, (id) => set(KEYS.density, id))}
            {seg("Motion", MOTIONS, motion, (id) => set(["motion"], id))}
            {slider(
              "ap-radius",
              "Corner roundness",
              "0% is square everywhere, 100% is the theme default, 200% is pill-soft.",
              radius,
              { min: 0, max: 2, step: 0.05, fmt: (v: number) => `${Math.round(v * 100)}%` },
              (v) => set(["radius"], v),
            )}
            {slider(
              "ap-sidebar",
              "Sidebar width",
              "Desktop/iPad sidebar. Phones keep their own layout.",
              sidebarWidth,
              { min: 200, max: 340, step: 4, fmt: (v: number) => `${Math.round(v)}px` },
              (v) => set(["sidebarWidth"], v),
            )}
          </Card>
        </div>

        <div>
          <Card title="Live preview" sub="the real variables, at your current settings">
            <div
              className="ap-preview"
              role="img"
              aria-label={`Preview of the ${theme?.label ?? ""} theme with ${density} density`}
              style={{
                fontFamily: FONTS.find((f) => f.id === font)?.stack,
                fontSize:
                  textSize <= 2
                    ? `${Math.round(14 * textSize)}px`
                    : textSize <= 30
                      ? `${textSize}px`
                      : `${Math.round((14 * textSize) / 100)}px`,
                cursor:
                  cursor === "block"
                    ? "cell"
                    : (cursor as React.CSSProperties["cursor"]),
              }}
            >
              <div className="ap-pv-side" style={{ padding: pad }} aria-hidden="true">
                <div style={{ fontWeight: 700, color: "var(--text)", marginBottom: pad }}>
                  Atlas
                </div>
                {["Overview", "Chat", "Providers", "Appearance"].map((n) => (
                  <div
                    key={n}
                    className={`ap-pv-item ${n === "Appearance" ? "active" : ""}`}
                    style={{ padding: `${Math.max(3, pad - 4)}px 8px`, marginBottom: 2 }}
                  >
                    {n}
                  </div>
                ))}
              </div>
              <div className="ap-pv-main" style={{ padding: pad + 4, gap: pad }} aria-hidden="true">
                <div style={{ display: "flex", gap: pad }}>
                  {[
                    ["Requests", "1,248"],
                    ["Tokens", "3.2M"],
                  ].map(([label, value]) => (
                    <div key={label} className="ap-pv-stat" style={{ padding: pad, flex: 1 }}>
                      <div style={{ color: "var(--text-3)", fontSize: "0.78em" }}>{label}</div>
                      <div
                        style={{
                          color: "var(--accent)",
                          fontWeight: 700,
                          fontSize: "1.35em",
                          textShadow:
                            glow > 0
                              ? `0 0 ${Math.round((glow <= 1 ? glow : glow / 100) * 18)}px var(--accent)`
                              : undefined,
                        }}
                      >
                        {value}
                      </div>
                    </div>
                  ))}
                </div>
                <div style={{ color: "var(--text-2)" }}>
                  The quick brown fox routes through your free models.
                </div>
                <div className="ap-diff-pv" style={{ marginTop: 0 }}>
                  <div style={{ background: "var(--diff-add-bg)", color: "var(--diff-add)" }}>+ added line</div>
                  <div style={{ background: "var(--diff-del-bg)", color: "var(--diff-del)" }}>− removed line</div>
                </div>
                <div className="ap-pv-composer" style={{ padding: `${pad - 2}px ${pad}px` }}>
                  <span style={{ color: "var(--text-3)", flex: 1 }}>Message Atlas…</span>
                  <span
                    style={{
                      background: "var(--accent)",
                      color: "var(--on-accent)",
                      borderRadius: "var(--r-1)",
                      padding: "3px 10px",
                      fontWeight: 600,
                      fontSize: "0.85em",
                    }}
                  >
                    Send
                  </span>
                </div>
              </div>
            </div>
            <div className="hint" role="status" style={{ marginTop: 8 }}>
              {theme?.label} · {accent ? `accent ${accent}` : "theme accent"} ·{" "}
              {FONTS.find((f) => f.id === font)?.label ?? font} · text{" "}
              {textRange.fmt(textSize)} · {cursor} cursor · glow{" "}
              {glowRange.fmt(glow)} · {density}
            </div>
          </Card>
        </div>
      </div>
    </>
  );
}
