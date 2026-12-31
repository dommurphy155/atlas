// Appearance engine: theme / accent / font / text size / cursor / glow /
// density. Local-first (localStorage "atlas-appearance", applied before
// first paint from main.tsx), mirrored best-effort to the backend
// (GET/POST /api/appearance) so the choice follows the user across
// browsers. The backend is an enhancement, never a dependency: every
// failure path falls back to the local copy silently.
//
// Applying is pure DOM state on <html>: data-theme / data-font /
// data-cursor / data-density (+ data-accent) attributes and the
// --accent-override / --text-scale / --glow custom properties. All
// visual meaning lives in styles/tokens.css.

import { BASE, csrfToken, refreshCsrf } from "./api";

export type ThemeId = "atlas" | "classic" | "mono" | "terminal";

export interface Appearance {
  theme: ThemeId;
  /** Hex colour ("#rrggbb") overriding the theme accent, or null. */
  accent: string | null;
  font: "geist" | "inter" | "mono" | "system" | "serif";
  /** Multiplier on the type scale, clamped 0.85–1.2 (matches backend validation). */
  textSize: number;
  cursor: "default" | "pointer" | "crosshair" | "block" | "text" | "grab";
  /** Glow intensity 0–1 (0 = none; some themes cap it, e.g. mono). */
  glow: number;
  density: "compact" | "comfortable" | "spacious";
  /** Custom colour overrides ("#rrggbb"), null = theme's own. Logos are
      never recoloured by any of these. */
  background: string | null;
  surface: string | null;
  text: string | null;
  border: string | null;
  /** File-edit diff: +/- sign+text colour and line background. */
  diffAdd: string | null;
  diffDel: string | null;
  diffAddBg: string | null;
  diffDelBg: string | null;
  /** Your chat bubble tint; code/tool block background. */
  bubble: string | null;
  codeBg: string | null;
  success: string | null;
  warning: string | null;
  error: string | null;
  info: string | null;
  /** Corner-radius multiplier 0–2 (0 = square, 1 = theme default). */
  radius: number;
  /** Sidebar width px, clamped 200–340. */
  sidebarWidth: number;
  motion: "full" | "reduced" | "off";
}

export const DEFAULT_APPEARANCE: Appearance = {
  theme: "atlas",
  accent: null,
  font: "geist",
  textSize: 1,
  cursor: "default",
  glow: 0.6,
  density: "comfortable",
  background: null,
  surface: null,
  text: null,
  border: null,
  diffAdd: null,
  diffDel: null,
  diffAddBg: null,
  diffDelBg: null,
  bubble: null,
  codeBg: null,
  success: null,
  warning: null,
  error: null,
  info: null,
  radius: 1,
  sidebarWidth: 248,
  motion: "full",
};

export const COLOUR_FIELDS = [
  "background", "surface", "text", "border",
  "diffAdd", "diffDel", "diffAddBg", "diffDelBg",
  "bubble", "codeBg", "success", "warning", "error", "info",
] as const;
export type ColourField = (typeof COLOUR_FIELDS)[number];

export interface ThemeMeta {
  id: ThemeId;
  label: string;
  desc: string;
  /** [background, surface, accent, text] — for picker previews. */
  swatches: [string, string, string, string];
}

export const THEMES: ThemeMeta[] = [
  {
    id: "atlas",
    label: "Atlas",
    desc: "Deep navy, blue-violet accent, soft glow.",
    swatches: ["#04060f", "#0a0f24", "#6d7cff", "#eef2ff"],
  },
  {
    id: "classic",
    label: "Classic",
    desc: "The original near-black with ember orange.",
    swatches: ["#050303", "#0d0a07", "#c9712e", "#f4ede3"],
  },
  {
    id: "mono",
    label: "Mono",
    desc: "Black, white and grey. No colour, no glow.",
    swatches: ["#000000", "#0a0a0a", "#f5f5f5", "#f5f5f5"],
  },
  {
    id: "terminal",
    label: "Terminal",
    desc: "Black and phosphor green, monospace throughout.",
    swatches: ["#000000", "#041004", "#2bff62", "#a7f3b8"],
  },
];

const STORAGE_KEY = "atlas-appearance";
const THEME_IDS: ThemeId[] = ["atlas", "classic", "mono", "terminal"];
const FONTS: Appearance["font"][] = ["geist", "inter", "mono", "system", "serif"];
const CURSORS: Appearance["cursor"][] = [
  "default",
  "pointer",
  "crosshair",
  "block",
  "text",
  "grab",
];
const DENSITIES: Appearance["density"][] = ["compact", "comfortable", "spacious"];
const MOTIONS: Appearance["motion"][] = ["full", "reduced", "off"];

export const TEXT_SIZE_MIN = 0.85;
export const TEXT_SIZE_MAX = 1.2;

function clamp(n: number, lo: number, hi: number): number {
  return Math.min(hi, Math.max(lo, n));
}

function oneOf<T extends string>(v: unknown, allowed: T[], fallback: T): T {
  return typeof v === "string" && (allowed as string[]).includes(v)
    ? (v as T)
    : fallback;
}

/** "#rgb" / "#rrggbb" (any case) -> normalised "#rrggbb", else null. */
function normaliseAccent(v: unknown): string | null {
  if (typeof v !== "string") return null;
  const m = v.trim().toLowerCase().match(/^#([0-9a-f]{3}|[0-9a-f]{6})$/);
  if (!m) return null;
  const hex = m[1];
  return hex.length === 3
    ? `#${hex[0]}${hex[0]}${hex[1]}${hex[1]}${hex[2]}${hex[2]}`
    : `#${hex}`;
}

function finiteNumber(v: unknown, fallback: number): number {
  return typeof v === "number" && Number.isFinite(v) ? v : fallback;
}

/**
 * Coerce anything (stored JSON, backend payload, partial UI state) into
 * a valid Appearance. Unknown/invalid fields fall back to defaults;
 * numbers are clamped. Never throws.
 */
export function normalizeAppearance(input: unknown): Appearance {
  const raw =
    input && typeof input === "object"
      ? (input as Record<string, unknown>)
      : {};
  return {
    theme: oneOf(raw.theme, THEME_IDS, DEFAULT_APPEARANCE.theme),
    accent: normaliseAccent(raw.accent),
    font: oneOf(raw.font, FONTS, DEFAULT_APPEARANCE.font),
    textSize: clamp(
      finiteNumber(raw.textSize, DEFAULT_APPEARANCE.textSize),
      TEXT_SIZE_MIN,
      TEXT_SIZE_MAX,
    ),
    cursor: oneOf(raw.cursor, CURSORS, DEFAULT_APPEARANCE.cursor),
    glow: clamp(finiteNumber(raw.glow, DEFAULT_APPEARANCE.glow), 0, 1),
    density: oneOf(raw.density, DENSITIES, DEFAULT_APPEARANCE.density),
    background: normaliseAccent(raw.background),
    surface: normaliseAccent(raw.surface),
    text: normaliseAccent(raw.text),
    border: normaliseAccent(raw.border),
    diffAdd: normaliseAccent(raw.diffAdd),
    diffDel: normaliseAccent(raw.diffDel),
    diffAddBg: normaliseAccent(raw.diffAddBg),
    diffDelBg: normaliseAccent(raw.diffDelBg),
    bubble: normaliseAccent(raw.bubble),
    codeBg: normaliseAccent(raw.codeBg),
    success: normaliseAccent(raw.success),
    warning: normaliseAccent(raw.warning),
    error: normaliseAccent(raw.error),
    info: normaliseAccent(raw.info),
    radius: clamp(finiteNumber(raw.radius, 1), 0, 2),
    sidebarWidth: Math.round(clamp(finiteNumber(raw.sidebarWidth, 248), 200, 340)),
    motion: oneOf(raw.motion, MOTIONS, DEFAULT_APPEARANCE.motion),
  };
}

/** True when a payload actually carries appearance fields (vs `{}`). */
function hasAppearanceFields(input: unknown): boolean {
  if (!input || typeof input !== "object") return false;
  const raw = input as Record<string, unknown>;
  return (
    "theme" in raw ||
    "accent" in raw ||
    "font" in raw ||
    "textSize" in raw ||
    "cursor" in raw ||
    "glow" in raw ||
    "density" in raw ||
    COLOUR_FIELDS.some((f) => f in raw) ||
    "radius" in raw ||
    "sidebarWidth" in raw ||
    "motion" in raw
  );
}

/** Local copy, or defaults. Never throws (private mode, bad JSON, …). */
export function loadAppearance(): Appearance {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return { ...DEFAULT_APPEARANCE };
    return normalizeAppearance(JSON.parse(raw));
  } catch {
    return { ...DEFAULT_APPEARANCE };
  }
}

function storeLocal(a: Appearance): void {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(a));
  } catch {
    /* storage unavailable — appearance just won't persist locally */
  }
}

/** Block-cursor glyph tinted with the effective accent. */
function blockCursorVar(accent: string): string {
  const svg =
    `<svg xmlns='http://www.w3.org/2000/svg' width='14' height='20'>` +
    `<rect x='1' y='1' width='11' height='17' fill='${accent}' ` +
    `fill-opacity='0.85' stroke='black' stroke-opacity='0.6'/></svg>`;
  return `url("data:image/svg+xml,${encodeURIComponent(svg)}") 7 10, auto`;
}

/**
 * Push an appearance onto <html>. Pure DOM state; tokens.css does the
 * rest. Safe to call on every slider tick for live preview.
 */
export function applyAppearance(input: Appearance): Appearance {
  const a = normalizeAppearance(input);
  const root = document.documentElement;
  root.dataset.theme = a.theme;
  root.dataset.font = a.font;
  root.dataset.cursor = a.cursor;
  root.dataset.density = a.density;
  root.dataset.motion = a.motion;
  root.style.setProperty("--text-scale", String(a.textSize));
  root.style.setProperty("--radius-scale", String(a.radius));
  root.style.setProperty("--sidebar-w", `${a.sidebarWidth}px`);
  /* Custom colours: set inline so they win over every theme; removing
     the inline value hands the token back to the theme. Derived shades
     use color-mix so one picked colour stays coherent. */
  const setVar = (name: string, value: string | null) => {
    if (value) root.style.setProperty(name, value);
    else root.style.removeProperty(name);
  };
  const mix = (c: string, pct: number, other: string) =>
    `color-mix(in srgb, ${c} ${pct}%, ${other})`;
  setVar("--bg", a.background);
  setVar("--ink", a.background);
  setVar("--sidebar", a.background ? mix(a.background, 92, "#000") : null);
  setVar("--surface", a.surface);
  setVar("--surface-2", a.surface ? mix(a.surface, 90, "#fff") : null);
  setVar("--surface-3", a.surface ? mix(a.surface, 80, "#fff") : null);
  setVar("--text", a.text);
  setVar("--text-2", a.text ? mix(a.text, 78, "transparent") : null);
  setVar("--text-3", a.text ? mix(a.text, 58, "transparent") : null);
  setVar("--text-disabled", a.text ? mix(a.text, 42, "transparent") : null);
  setVar("--border", a.border);
  setVar("--border-soft", a.border ? mix(a.border, 55, "transparent") : null);
  setVar("--diff-add", a.diffAdd);
  setVar("--diff-del", a.diffDel);
  setVar("--diff-add-bg", a.diffAddBg);
  setVar("--diff-del-bg", a.diffDelBg);
  setVar("--bubble", a.bubble);
  setVar("--code-bg", a.codeBg);
  setVar("--ok", a.success);
  setVar("--ok-wash", a.success ? mix(a.success, 12, "transparent") : null);
  setVar("--warn", a.warning);
  setVar("--warn-wash", a.warning ? mix(a.warning, 12, "transparent") : null);
  setVar("--bad", a.error);
  setVar("--bad-wash", a.error ? mix(a.error, 12, "transparent") : null);
  setVar("--info", a.info);
  setVar("--info-wash", a.info ? mix(a.info, 12, "transparent") : null);
  root.style.setProperty("--glow", String(a.glow));
  if (a.accent) {
    root.dataset.accent = "custom";
    root.style.setProperty("--accent-override", a.accent);
  } else {
    root.dataset.accent = "theme";
    root.style.removeProperty("--accent-override");
  }
  const themeAccent =
    THEMES.find((t) => t.id === a.theme)?.swatches[2] ?? "#6d7cff";
  root.style.setProperty(
    "--cursor-block",
    blockCursorVar(a.accent ?? themeAccent),
  );
  return a;
}

// --- Backend mirror (best-effort) -------------------------------------
// Same auth pattern as lib/api.ts: cookie session (credentials: include),
// CSRF double-submit header on mutations, BASE for the /atlas/ subpath.
// Deliberately NOT api.ts's req(): a 401 here must never trigger its
// reload-to-login behaviour — appearance is cosmetic and the login /

const BACKEND_TIMEOUT_MS = 5_000;

async function backendFetchOnce(
  method: "GET" | "POST",
  body?: Appearance,
): Promise<{ ok: boolean; status: number; data: unknown }> {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), BACKEND_TIMEOUT_MS);
  try {
    const res = await fetch(`${BASE}/api/appearance`, {
      method,
      credentials: "include",
      signal: controller.signal,
      headers:
        method === "POST"
          ? {
              "content-type": "application/json",
              "x-csrf-token": csrfToken(),
            }
          : undefined,
      body: body ? JSON.stringify({ appearance: body }) : undefined,
    });
    if (!res.ok) return { ok: false, status: res.status, data: null };
    const raw = await res.text();
    return { ok: true, status: res.status,
             data: raw ? (JSON.parse(raw) as unknown) : null };
  } catch {
    return { ok: false, status: 0, data: null };
  } finally {
    clearTimeout(timeout);
  }
}

async function backendFetch(
  method: "GET" | "POST",
  body?: Appearance,
): Promise<unknown> {
  const first = await backendFetchOnce(method, body);
  if (first.ok) return first.data;
  // Stale CSRF cookie: refresh from the live session, retry once
  // (best-effort like everything here — local copy already applied).
  if (method === "POST" && first.status === 403
      && await refreshCsrf()) {
    const second = await backendFetchOnce(method, body);
    if (second.ok) return second.data;
  }
  return null;
}

/** Unwrap `{appearance: {...}}` envelopes; plain objects pass through. */
function unwrap(payload: unknown): unknown {
  if (payload && typeof payload === "object") {
    const inner = (payload as Record<string, unknown>).appearance;
    if (inner && typeof inner === "object") return inner;
  }
  return payload;
}

// Coalesce POSTs: slider drags save on every tick, so while one POST is
// in flight only the latest value is queued behind it.
let postInFlight = false;
let postQueued: Appearance | null = null;

function postAppearance(a: Appearance): void {
  if (postInFlight) {
    postQueued = a;
    return;
  }
  postInFlight = true;
  void backendFetch("POST", a).finally(() => {
    postInFlight = false;
    if (postQueued) {
      const next = postQueued;
      postQueued = null;
      postAppearance(next);
    }
  });
}

/**
 * Persist an appearance: applies immediately, writes localStorage, and
 * mirrors to POST /api/appearance best-effort (failures are silent —
 * the local copy is already saved). Returns the normalised value.
 */
export function saveAppearance(input: Appearance): Appearance {
  const a = applyAppearance(input);
  storeLocal(a);
  postAppearance(a);
  return a;
}

/**
 * Pull the backend copy (another browser may have changed it). On
 * success it is applied and saved locally; on any failure — offline,
 * unauthenticated, endpoint absent, empty payload — the local copy is
 * applied instead. Resolves with whichever appearance won.
 */
export async function fetchAppearance(): Promise<Appearance> {
  const payload = unwrap(await backendFetch("GET"));
  if (hasAppearanceFields(payload)) {
    const remote = normalizeAppearance(payload);
    const local = loadAppearance();
    /* The backend serves defaults until first save, which is
       indistinguishable from a deliberately saved default. If local
       holds a non-default choice and the server only has defaults,
       local wins and seeds the server instead of being clobbered. */
    if (
      JSON.stringify(remote) === JSON.stringify(DEFAULT_APPEARANCE) &&
      JSON.stringify(local) !== JSON.stringify(DEFAULT_APPEARANCE)
    ) {
      const a = applyAppearance(local);
      postAppearance(a);
      return a;
    }
    const a = applyAppearance(remote);
    storeLocal(a);
    return a;
  }
  return applyAppearance(loadAppearance());
}
