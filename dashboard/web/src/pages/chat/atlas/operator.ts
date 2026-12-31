// Atlas Operator — pure helpers shared by the brain pill, push-to-talk,
// status cards, delegation board and settings. No DOM at module load so
// these unit-test in node (tests/atlas-operator.test.mjs).

export type BrainInfo = {
  provider: string;
  model: string;
  tier: string; // free | keyless | local | paid | unknown …
  cost_label: string;
  reason: string;
  available: boolean;
  lane?: string;
};

export type OperatorSettings = {
  policy: "auto_free" | "auto_best";
  per_turn_cap_usd: number | null;
  per_day_cap_usd: number | null;
  paid_providers: string[];
  voice_replies: boolean;
  wake_foreground: boolean;
  kill_switch: boolean;
  voice_provider: string; // auto|edge|piper|openai|browser (kokoro legacy pin)
  stt_provider: string; // auto|whisper|openai|browser
  voice_filler: boolean;
  nvidia_voice: string;
  edge_voice: string;
  kokoro_voice: string;
  kokoro_blend_voice: string;
  kokoro_blend_weight: number; // 0-100, % of blend voice
  voice_speed: number; // 0.5-2
  voice_pitch_hz: number; // Edge-only pitch offset, -50..50Hz
};

export const DEFAULT_SETTINGS: OperatorSettings = {
  policy: "auto_free",
  per_turn_cap_usd: null,
  per_day_cap_usd: null,
  paid_providers: [],
  voice_replies: true,
  wake_foreground: true, // default ON (Dominic); explicit off persists
  kill_switch: false,
  voice_provider: "auto",
  stt_provider: "auto",
  voice_filler: true,
  nvidia_voice: "Magpie-Multilingual.EN-US.Aria",
  edge_voice: "en-GB-RyanNeural",
  kokoro_voice: "bm_george",
  kokoro_blend_voice: "",
  kokoro_blend_weight: 0,
  voice_speed: 1,
  voice_pitch_hz: 0,
};

export type EdgeVoiceOption = {
  id: string;
  label: string;
  locale: "en-GB" | "en-US";
  gender: "Female" | "Male";
  style: string;
};

/**
 * Curated Edge neural voices for the picker: British voices first,
 * then American, with male/female styles labelled for quick choice.
 * Multilingual variants keep the same personality and can pronounce
 * non-English words more naturally.
 */
export const EDGE_VOICE_OPTIONS: EdgeVoiceOption[] = [
  { id: "en-GB-RyanNeural", label: "Ryan", locale: "en-GB", gender: "Male", style: "friendly, positive" },
  { id: "en-GB-SoniaNeural", label: "Sonia", locale: "en-GB", gender: "Female", style: "friendly, positive" },
  { id: "en-GB-OliverNeural", label: "Oliver", locale: "en-GB", gender: "Male", style: "friendly, positive" },
  { id: "en-GB-HollieNeural", label: "Hollie", locale: "en-GB", gender: "Female", style: "friendly, positive" },
  { id: "en-GB-ThomasNeural", label: "Thomas", locale: "en-GB", gender: "Male", style: "friendly, positive" },
  { id: "en-GB-LibbyNeural", label: "Libby", locale: "en-GB", gender: "Female", style: "friendly, positive" },
  { id: "en-GB-MaisieNeural", label: "Maisie", locale: "en-GB", gender: "Female", style: "bright, youthful" },
  { id: "en-US-AvaNeural", label: "Ava", locale: "en-US", gender: "Female", style: "expressive, caring" },
  { id: "en-US-AndrewNeural", label: "Andrew", locale: "en-US", gender: "Male", style: "warm, confident" },
  { id: "en-US-EmmaNeural", label: "Emma", locale: "en-US", gender: "Female", style: "cheerful, clear" },
  { id: "en-US-BrianNeural", label: "Brian", locale: "en-US", gender: "Male", style: "approachable, casual" },
  { id: "en-US-JennyNeural", label: "Jenny", locale: "en-US", gender: "Female", style: "friendly, considerate" },
  { id: "en-US-GuyNeural", label: "Guy", locale: "en-US", gender: "Male", style: "passionate, energetic" },
  { id: "en-US-AriaNeural", label: "Aria", locale: "en-US", gender: "Female", style: "positive, confident" },
  { id: "en-US-ChristopherNeural", label: "Christopher", locale: "en-US", gender: "Male", style: "reliable, authoritative" },
  { id: "en-US-MichelleNeural", label: "Michelle", locale: "en-US", gender: "Female", style: "friendly, pleasant" },
  { id: "en-US-EricNeural", label: "Eric", locale: "en-US", gender: "Male", style: "rational, measured" },
  { id: "en-US-AnaNeural", label: "Ana", locale: "en-US", gender: "Female", style: "cute, playful" },
  { id: "en-US-RogerNeural", label: "Roger", locale: "en-US", gender: "Male", style: "lively, upbeat" },
  { id: "en-US-SteffanNeural", label: "Steffan", locale: "en-US", gender: "Male", style: "rational, measured" },
  { id: "en-US-AvaMultilingualNeural", label: "Ava Multilingual", locale: "en-US", gender: "Female", style: "expressive, caring" },
  { id: "en-US-AndrewMultilingualNeural", label: "Andrew Multilingual", locale: "en-US", gender: "Male", style: "warm, confident" },
  { id: "en-US-EmmaMultilingualNeural", label: "Emma Multilingual", locale: "en-US", gender: "Female", style: "cheerful, clear" },
  { id: "en-US-BrianMultilingualNeural", label: "Brian Multilingual", locale: "en-US", gender: "Male", style: "approachable, casual" },
];

export const EDGE_VOICES = EDGE_VOICE_OPTIONS.map((v) => v.id);

export type EdgeVoicePreset = {
  id: string;
  label: string;
  detail: string;
  edge_voice: string;
  voice_speed: number;
  voice_pitch_hz: number;
};

/** Generic British male delivery presets tuned from a short reference. */
export const EDGE_VOICE_PRESETS: EdgeVoicePreset[] = [
  { id: "ryan-butler", label: "British Butler · Ryan", detail: "Pitch −8Hz · rate 0%", edge_voice: "en-GB-RyanNeural", voice_speed: 1, voice_pitch_hz: -8 },
  { id: "ryan-brisk", label: "British Brisk · Ryan", detail: "Pitch −10Hz · rate +4%", edge_voice: "en-GB-RyanNeural", voice_speed: 1.04, voice_pitch_hz: -10 },
  { id: "ryan-softer", label: "British Softer · Ryan", detail: "Pitch −6Hz · rate −3%", edge_voice: "en-GB-RyanNeural", voice_speed: 0.97, voice_pitch_hz: -6 },
  { id: "thomas-butler", label: "British Butler · Thomas", detail: "Pitch −12Hz · rate 0%", edge_voice: "en-GB-ThomasNeural", voice_speed: 1, voice_pitch_hz: -12 },
  { id: "thomas-deeper", label: "British Deeper · Thomas", detail: "Pitch −14Hz · rate 0%", edge_voice: "en-GB-ThomasNeural", voice_speed: 1, voice_pitch_hz: -14 },
  { id: "thomas-lighter", label: "British Lighter · Thomas", detail: "Pitch −10Hz · rate 0%", edge_voice: "en-GB-ThomasNeural", voice_speed: 1, voice_pitch_hz: -10 },
];

/** All 54 Kokoro-82M voices, en-GB first. Prefix = lang+gender. */
export const KOKORO_VOICES = [
  "bm_george", "bm_daniel", "bm_fable", "bm_lewis",
  "bf_emma", "bf_alice", "bf_isabella", "bf_lily",
  "af_heart", "af_bella", "af_nicole", "af_sarah", "af_sky",
  "af_alloy", "af_aoede", "af_jessica", "af_kore", "af_nova", "af_river",
  "am_michael", "am_adam", "am_echo", "am_eric", "am_fenrir",
  "am_liam", "am_onyx", "am_puck", "am_santa",
  "ef_dora", "em_alex", "em_santa", "ff_siwis",
  "hf_alpha", "hf_beta", "hm_omega", "hm_psi",
  "if_sara", "im_nicola",
  "jf_alpha", "jf_gongitsune", "jf_nezumi", "jf_tebukuro", "jm_kumo",
  "pf_dora", "pm_alex", "pm_santa",
  "zf_xiaobei", "zf_xiaoni", "zf_xiaoxiao", "zf_xiaoyi",
  "zm_yunjian", "zm_yunxi", "zm_yunxia", "zm_yunyang",
];

export type MemoryItem = {
  id: string;
  kind: string; // fact|preference|rule|decision|project
  text: string;
  scope: string; // global|project|session
  source?: string;
  confidence?: number | null;
  pinned: boolean;
  local_only?: boolean;
  created_at?: number;
  updated_at?: number;
  expires_at?: number | null;
};

export type DelegationTask = {
  id: string;
  title: string;
  agent: string;
  status: string;
  detail?: string;
  cwd?: string;
  progress?: number | null;
  session_id?: string;
  updated_at?: number;
};

export type StatusCardRow = { label: string; value: string; status?: string };
export type StatusCard = { title: string; rows: StatusCardRow[]; agent?: string };

/** Coerce an unknown JSON value to a trimmed string ("" when absent). */
export function str(v: unknown): string {
  if (typeof v === "string") return v.trim();
  if (typeof v === "number" || typeof v === "boolean") return String(v);
  return "";
}

function num(v: unknown): number | null {
  const n = typeof v === "number" ? v : typeof v === "string" ? Number(v) : NaN;
  return Number.isFinite(n) ? n : null;
}

/** Normalise a brain payload; tolerant of missing/renamed fields. */
export function parseBrain(raw: unknown): BrainInfo | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  const inner = (r.brain && typeof r.brain === "object"
    ? (r.brain as Record<string, unknown>)
    : r);
  const provider = str(inner.provider);
  const model = str(inner.model);
  const available =
    typeof inner.available === "boolean"
      ? inner.available
      : Boolean(provider || model);
  if (!provider && !model && !available) return null;
  return {
    provider,
    model,
    tier: str(inner.tier) || "unknown",
    cost_label: str(inner.cost_label) || str(inner.cost) || "",
    reason: str(inner.reason),
    available,
    lane: str(inner.lane) || undefined,
  };
}

/** One-line brain label for the pill: "kilo · kilo-auto/free · free". */
export function brainLabel(brain: BrainInfo | null): string {
  if (!brain) return "Brain · checking…";
  if (!brain.available) return "Brain · none available";
  const who = [brain.provider, brain.model].filter(Boolean).join(" · ");
  const cost = brain.cost_label || brain.tier;
  return `Brain · ${who || "auto"}${cost ? ` · ${cost}` : ""}`;
}

export function brainTitle(brain: BrainInfo | null): string {
  if (!brain) return "Checking which brain Atlas would use…";
  if (!brain.available)
    return "No brain available — add a provider key, use a keyless lane, or start a local model. Atlas never spends without Auto-Best opt-in.";
  const bits = [
    `Atlas brain: ${brain.provider || "auto"}${brain.model ? ` / ${brain.model}` : ""}`,
    brain.cost_label ? `Cost: ${brain.cost_label}` : `Tier: ${brain.tier}`,
  ];
  if (brain.reason) bits.push(brain.reason);
  bits.push("Tap for Auto-Free / Auto-Best caps and operator settings.");
  return bits.join("\n");
}

/** MediaRecorder mime candidates, best first (Chrome webm/opus, Safari mp4). */
export const MIME_CANDIDATES = [
  "audio/webm;codecs=opus",
  "audio/webm",
  "audio/mp4",
  "audio/ogg;codecs=opus",
  "audio/wav",
];

export function pickMimeType(
  isSupported: (mime: string) => boolean,
): string {
  for (const mime of MIME_CANDIDATES) {
    try {
      if (isSupported(mime)) return mime;
    } catch {
      /* feature-detect must never throw into the tap handler */
    }
  }
  return "";
}

export function extensionForMime(mime: string): string {
  if (mime.includes("mp4")) return "m4a";
  if (mime.includes("ogg")) return "ogg";
  if (mime.includes("wav")) return "wav";
  return "webm";
}

/**
 * Agent-name correction for transcripts that never touch the server
 * STT (browser dictation fallback). Mirrors the server table in
 * services/atlas/voice.py: unambiguous mishearings always, ambiguous
 * words only after ask/tell/get/have. Dogfood: "go and ask Claude
 * to read the codex and atlas folder" arrived as "Jonas Clor to
 * read the Codex and Atlas folder" and the brain refused.
 */
const CLAUDE_MISHEARINGS =
  "clor|clore|claw|claws|clod|claud|clawed|klaude|klaud|clord|chord";
export function correctAgentNames(text: string): string {
  let out = text;
  out = out.replace(
    new RegExp(`\\bjonas\\s+(?:${CLAUDE_MISHEARINGS}|cloud)\\b`, "gi"),
    "ask Claude");
  out = out.replace(
    new RegExp(
      `\\b(?:go\\s+and\\s+|go\\s+)?(ask|tell|get|have)\\s+` +
        `(?:${CLAUDE_MISHEARINGS})\\b`, "gi"),
    "$1 Claude");
  out = out.replace(
    new RegExp(`\\b(?:${CLAUDE_MISHEARINGS})\\s+code\\b`, "gi"),
    "Claude Code");
  out = out.replace(/\b(?:clor|clore|klaude|klaud|clord)\b/gi, "Claude");
  out = out.replace(/\b(ask|tell|get|have)\s+cloud\b/gi, "$1 Claude");
  out = out.replace(/\b(ask|tell|get|have)\s+kodak'?s?\b/gi, "$1 Codex");
  out = out.replace(/\b(?:code x|co dex|code ex)\b/gi, "Codex");
  out = out.replace(/\b(?:hermis|hermy's|ermes)\b/gi, "Hermes");
  out = out.replace(
    /\b(ask|tell|get|have|using|use|with|to|and)\s+open code\b/gi,
    "$1 OpenCode");
  out = out.replace(/\b(ask|tell|get|have)\s+pie\b/gi, "$1 Pi");
  out = out.replace(/\bclaude\b/gi, "Claude");
  out = out.replace(/\bcodex\b/gi, "Codex");
  out = out.replace(/\bhermes\b/gi, "Hermes");
  out = out.replace(/\bopencode\b/gi, "OpenCode");
  // "read the art folder" is the Atlas folder misheard (wake
  // dogfood 2026-12-31) — only in folder context, so genuine
  // "art folder" chat about pictures survives unless a read/check
  // verb puts it in project-folder position.
  out = out.replace(
    /\b(read|check|open|look at|look in|review|scan|in|from)\s+(?:the\s+)?art\s+folder\b/gi,
    "$1 the Atlas folder");
  out = out.replace(/\batlas\b/gi, "Atlas");
  return dedupeRepeatedSegments(out);
}

/** Transcript text from a transcribe response of any plausible shape. */
export function transcriptOf(raw: unknown): string {
  if (typeof raw === "string") return raw.trim();
  if (!raw || typeof raw !== "object") return "";
  const r = raw as Record<string, unknown>;
  return (
    str(r.text) ||
    str(r.transcript) ||
    str(r.result) ||
    (r.data && typeof r.data === "object"
      ? transcriptOf(r.data)
      : "")
  );
}

/**
 * Natural spoken form of a reply. Chat UI keeps exact paths/code;
 * TTS must not read them literally ("slash atlas slash tmp" —
 * Dominic dogfood). Paths become folder names, markdown/bullets/
 * arrows/symbols are flattened to pauses or plain words.
 */
export function spokenText(text: string): string {
  const folderName = (raw: string): string => {
    const clean = raw.replace(/\/+$/, "");
    if (clean === "~" || clean === "/root") return clean === "~" ? "home folder" : "root folder";
    if (clean === "/tmp") return "temp folder";
    const parts = clean.replace(/^~\//, "").replace(/^\/root\//, "")
      .replace(/^\//, "").split("/").filter(Boolean);
    const last = (parts[parts.length - 1] || clean)
      .replace(/[-_]+/g, " ").trim();
    if (!last) return "folder";
    return /^(the\s)/i.test(last) ? `${last} folder` : `the ${last} folder`;
  };
  let out = text
    .replace(/```[\s\S]*?```/g, " code block omitted. ")
    .replace(/!\[[^\]]*\]\([^)]*\)/g, "")
    .replace(/\[([^\]]*)\]\(([^)]*)\)/g, "$1")
    .replace(/https?:\/\/\S+/g, " link ")
    // Path -> path (folder lists): speak the left side once, drop
    // the duplicated resolved path on the right of the arrow.
    .replace(/`?(~(?:\/[\w.-]+)*|\/[\w.-]+(?:\/[\w.-]+)*)`?\s*(?:\([^)]*\))?\s*(?:→|->|=>)\s*`?(?:~(?:\/[\w.-]+)*|\/[\w.-]+(?:\/[\w.-]+)*)`?/g,
      (_m, path: string) => ` ${folderName(path)}, `)
    .replace(/`(~(?:\/[\w.-]+)*|\/[\w.-]+(?:\/[\w.-]+)*)`/g,
      (_m, path: string) => ` ${folderName(path)} `)
    .replace(/(?<![\w/])(~(?:\/[\w.-]+)+|\/(?:root|tmp|home|etc|var|usr|opt)(?:\/[\w.-]+)*)(?![\w/])/g,
      (_m, path: string) => ` ${folderName(path)} `)
    .replace(/`([^`]*)`/g, "$1")
    .replace(/^#{1,6}\s+/gm, "")
    .replace(/^\s*[-*•]\s+/gm, ", ")
    .replace(/\s*(?:→|->|=>)\s*/g, " to ")
    .replace(/\b([\w-]+)\.(ts|tsx|js|jsx|mjs|py|json|md|css|html|sh|toml|ya?ml)\b/g,
      "$1 dot $2")
    .replace(/\s*\/\s*/g, ", ")
    .replace(/[*_>#|]/g, " ")
    .replace(/[\[\]{}<>]/g, " ")
    .replace(/\s*=\s*/g, " equals ")
    .replace(/\s*\+\s*/g, " plus ")
    .replace(/\s*&\s*/g, " and ")
    .replace(/@/g, " at ")
    .replace(/\s+/g, " ")
    .replace(/\s+([,.;!?])/g, "$1")
    .replace(/,\s*,+/g, ",")
    .replace(/:\s*,/g, ":")
    .replace(/^[,\s]+/, "")
    .trim();
  // Folder-list dedupe: "the atlas folder, the atlas folder" once.
  out = out.replace(/\b(the [\w ]+? folder)(?:,\s*\1\b)+/gi, "$1");
  // Conversational surface form. Piper reads formal uncontracted
  // prose like a notice board; contractions and plain connectives
  // are most of what makes the same voice sound human.
  out = out
    .replace(/\bI am\b/g, "I'm").replace(/\byou are\b/gi, "you're")
    .replace(/\bwe are\b/gi, "we're").replace(/\bthey are\b/gi, "they're")
    .replace(/\bit is\b/gi, "it's").replace(/\bthat is\b/gi, "that's")
    .replace(/\bthere is\b/gi, "there's").replace(/\bhere is\b/gi, "here's")
    .replace(/\bI have\b/g, "I've").replace(/\bwe have\b/gi, "we've")
    .replace(/\byou have\b/gi, "you've").replace(/\bdo not\b/gi, "don't")
    .replace(/\bdoes not\b/gi, "doesn't").replace(/\bdid not\b/gi, "didn't")
    .replace(/\bcannot\b/gi, "can't").replace(/\bwill not\b/gi, "won't")
    .replace(/\bI will\b/g, "I'll").replace(/\bwe will\b/gi, "we'll")
    .replace(/\be\.g\./gi, "for example").replace(/\bi\.e\./gi, "that is")
    .replace(/\betc\./gi, "and so on")
    .replace(/^(?:done|complete|finished)[.!]\s+/i, "")
    .replace(/\s+/g, " ").trim();
  return out ? out[0].toUpperCase() + out.slice(1) : out;
}

/**
 * Split reply text into speakable sentence chunks for speechSynthesis /
 * TTS. Markdown/paths are normalised to natural speech (spokenText);
 * very long sentences are cut at clause boundaries so captions and
 * audio stay roughly in step.
 */
export function sentenceChunks(text: string, maxLen = 150): string[] {
  const flat = spokenText(text);
  if (!flat) return [];
  const sentences = (flat.match(/[^.!?]+[.!?]+["')\]]*\s*|[^.!?]+$/g) || [flat])
    .map((s) => s.trim()).filter(Boolean);
  // First audio should arrive quickly, but not as a clipped
  // fragment. Aim for a complete opening thought around 45-75
  // characters; later chunks can carry a fuller breath.
  const pieces: string[] = [];
  for (const sentence of sentences) {
    let rest = sentence;
    while (rest.length > maxLen) {
      const limit = pieces.length === 0 ? 78 : maxLen;
      let cut = rest.lastIndexOf(", ", limit);
      if (cut < 38) cut = rest.lastIndexOf(" ", limit);
      if (cut <= 0) cut = limit;
      pieces.push(rest.slice(0, cut + (rest[cut] === "," ? 1 : 0)).trim());
      rest = rest.slice(cut + 1).trim();
    }
    if (rest) pieces.push(rest);
  }
  // Merge tiny fragments into the previous breath. Separate Piper
  // calls for "Done." / "It's ready." were a major robotic tell:
  // every fragment got full sentence-final pitch and a browser gap.
  const out: string[] = [];
  for (const piece of pieces) {
    const previous = out[out.length - 1];
    const target = out.length === 0 ? 78 : maxLen;
    if (previous && (previous.length < 42 || piece.length < 28) &&
        previous.length + piece.length + 1 <= target) {
      out[out.length - 1] = `${previous} ${piece}`;
    } else {
      out.push(piece);
    }
  }
  return out.filter(Boolean);
}

/**
 * Parse a status card from a tool_result meta payload:
 *   {"card": {"title": "Agents", "rows": [["Claude Code","Working"], …]}}
 * Rows may be [label, value] pairs, {label, value, status} objects, or a
 * plain object map. Returns null for anything that is not a card.
 */
export function parseStatusCard(meta: string | undefined | null): StatusCard | null {
  if (!meta) return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(meta);
  } catch {
    return null;
  }
  if (!parsed || typeof parsed !== "object") return null;
  const root = parsed as Record<string, unknown>;
  const cardRaw =
    root.card && typeof root.card === "object"
      ? (root.card as Record<string, unknown>)
      : root.title && root.rows
        ? root
        : null;
  if (!cardRaw) return null;
  const title = str(cardRaw.title) || "Status";
  const rows: StatusCardRow[] = [];
  const rawRows = cardRaw.rows;
  if (Array.isArray(rawRows)) {
    for (const row of rawRows) {
      if (Array.isArray(row) && row.length >= 1) {
        rows.push({
          label: str(row[0]),
          value: str(row[1]),
          status: str(row[2]) || undefined,
        });
      } else if (row && typeof row === "object") {
        const o = row as Record<string, unknown>;
        rows.push({
          label: str(o.label) || str(o.name) || str(o.key),
          value: str(o.value) || str(o.detail) || str(o.text),
          status: str(o.status) || str(o.state) || undefined,
        });
      } else if (typeof row === "string" && row.trim()) {
        rows.push({ label: row.trim(), value: "" });
      }
    }
  } else if (rawRows && typeof rawRows === "object") {
    for (const [k, v] of Object.entries(rawRows as Record<string, unknown>)) {
      rows.push({ label: k, value: str(v) });
    }
  }
  if (!rows.length && cardRaw.data && typeof cardRaw.data === "object") {
    const data = cardRaw.data as Record<string, unknown>;
    const session = data.session && typeof data.session === "object"
      ? data.session as Record<string, unknown> : {};
    const delegation = data.delegation && typeof data.delegation === "object"
      ? data.delegation as Record<string, unknown> : {};
    const watcher = data.watcher && typeof data.watcher === "object"
      ? data.watcher as Record<string, unknown> : {};
    const add = (label: string, value: unknown, status?: unknown) => {
      const v = str(value);
      if (v) rows.push({ label, value: v, status: str(status) || undefined });
    };
    add("Agent", data.agent || session.agent || delegation.agent);
    add("Session", session.title);
    add("Folder", session.cwd);
    add("Status", delegation.state || session.status);
    add("Result", delegation.reply || delegation.error);
    add("Follow-up", watcher.registered === true
      ? str(watcher.status) || "Watcher registered"
      : watcher.registered === false ? "No watcher registered" : "");
    if (Array.isArray(data.sessions)) {
      for (const raw of data.sessions.slice(0, 12)) {
        if (!raw || typeof raw !== "object") continue;
        const s = raw as Record<string, unknown>;
        add(str(s.agent) || "Session", s.title || s.cwd, s.status);
      }
    }
    /* Generic card data (health, brain, providers, folders,
       memory, rooms, undo, appearance…): these kinds carried
       data with no delegation/session fields, so the card parsed
       to null and the row expanded to a blank DETAILS label.
       Summarise safe fields as label/value rows; ids and secrets
       never surface. */
    const skip = /(^id$|_id$|token|secret|password|api_?key|auth|chain)/i;
    const summarise = (v: unknown, depth = 0): string => {
      if (typeof v === "boolean") return v ? "yes" : "no";
      if (typeof v === "number") return String(v);
      if (typeof v === "string") return v.trim().slice(0, 240);
      if (Array.isArray(v)) {
        if (!v.length) return "none";
        const names = v.slice(0, 3).map((item) => {
          if (typeof item === "string") return item.slice(0, 80);
          const o = item && typeof item === "object"
            ? item as Record<string, unknown> : {};
          return str(o.title || o.name || o.label || o.agent ||
            o.path || o.model || o.text || o.key).slice(0, 80);
        }).filter(Boolean);
        const count = `${v.length} item${v.length === 1 ? "" : "s"}`;
        return names.length ? `${count}: ${names.join(", ")}` : count;
      }
      if (v && typeof v === "object" && depth < 2) {
        const o = v as Record<string, unknown>;
        const parts: string[] = [];
        for (const key of [
          "reachable", "status", "message", "running", "provider",
          "default_model", "model", "healthy", "total", "count",
          "available", "cost_label", "lane", "title", "name",
          "label", "agent", "cwd", "path", "enabled", "ok",
        ]) {
          if (!(key in o) || skip.test(key)) continue;
          const s = summarise(o[key], depth + 1);
          if (s) parts.push(`${key.replace(/[_-]+/g, " ")} ${s}`);
          if (parts.length >= 4) break;
        }
        return parts.join(" · ").slice(0, 320);
      }
      return "";
    };
    const preferred = [
      "provider", "default_model", "active_provider", "active_model",
      "model", "cost_label", "lane", "policy", "available", "reason",
      "proxy", "runtime", "busy_sessions", "kill_switch",
      "brain_configured", "usage_today", "brain", "count", "ok",
      "home", "default", "current_session_cwd", "recents", "matches",
      "agents", "providers", "models", "pending", "memories",
      "rooms", "undo", "actions", "changed", "appearance",
    ];
    const seen = new Set(["agent", "session", "delegation", "watcher",
      "sessions"]);
    const addGeneric = (key: string) => {
      if (seen.has(key) || skip.test(key) || !(key in data)) return;
      seen.add(key);
      const label = key.replace(/[_-]+/g, " ")
        .replace(/^\w/, (c) => c.toUpperCase());
      if (rows.some((r) => r.label.toLowerCase() === label.toLowerCase()))
        return;
      add(label, summarise(data[key]));
    };
    for (const key of preferred) {
      if (rows.length >= 12) break;
      addGeneric(key);
    }
    for (const key of Object.keys(data)) {
      if (rows.length >= 12) break;
      addGeneric(key);
    }
  }
  const clean = rows.filter((r) => r.label || r.value);
  if (!clean.length) return null;
  return { title, rows: clean.slice(0, 24), agent: str(cardRaw.agent) || undefined };
}

/** Brain-switch status event meta {provider, model, reason} → notice text. */
export function brainSwitchNotice(meta: string | undefined | null): string {
  if (!meta) return "";
  try {
    const r = JSON.parse(meta) as Record<string, unknown>;
    const provider = str(r.provider);
    const model = str(r.model);
    if (!provider && !model) return "";
    const reason = str(r.reason);
    return `Brain switched to ${[provider, model].filter(Boolean).join(" / ")}${reason ? ` — ${reason}` : ""}`;
  } catch {
    return "";
  }
}

export type BoardColumn = "queued" | "working" | "needs_you" | "done";
export const BOARD_COLUMNS: { id: BoardColumn; label: string }[] = [
  { id: "queued", label: "Queued" },
  { id: "working", label: "Working" },
  { id: "needs_you", label: "Needs you" },
  { id: "done", label: "Done" },
];

export function boardColumn(status: string): BoardColumn {
  const s = (status || "").toLowerCase();
  if (["queued", "pending", "assigned", "idle", "waiting"].includes(s))
    return "queued";
  if (
    ["needs_you", "awaiting_input", "approval", "blocked", "paused",
     "failed", "disconnected"].includes(s)
  )
    return "needs_you";
  if (["done", "completed", "complete", "verified", "succeeded"].includes(s))
    return "done";
  return "working"; // active|working|running|in_progress|reviewing|…
}

export function parseTask(raw: unknown): DelegationTask | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  const id = str(r.id) || str(r.session_id);
  const title = str(r.title) || str(r.task) || str(r.name);
  if (!id && !title) return null;
  const progress = num(r.progress);
  return {
    id: id || title,
    title: title || "Delegated task",
    agent: str(r.agent) || str(r.to_agent) || "atlas",
    status: str(r.status) || str(r.state) || "queued",
    detail: str(r.detail) || str(r.description) || str(r.summary) || undefined,
    cwd: str(r.cwd) || str(r.folder) || undefined,
    progress:
      progress === null ? null : Math.max(0, Math.min(100, progress <= 1 ? progress * 100 : progress)),
    session_id: str(r.session_id) || undefined,
    updated_at: num(r.updated_at) ?? undefined,
  };
}

export function parseMemory(raw: unknown): MemoryItem | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  const text = str(r.text) || str(r.content);
  const id = str(r.id);
  if (!text || !id) return null;
  return {
    id,
    kind: str(r.kind) || "fact",
    text,
    scope: str(r.scope) || "global",
    source: str(r.source) || undefined,
    confidence: num(r.confidence),
    pinned: Boolean(r.pinned),
    local_only: Boolean(r.local_only),
    created_at: num(r.created_at) ?? undefined,
    updated_at: num(r.updated_at) ?? undefined,
    expires_at: num(r.expires_at),
  };
}

export function parseSettings(raw: unknown): OperatorSettings {
  const out = { ...DEFAULT_SETTINGS };
  if (!raw || typeof raw !== "object") return out;
  const r = (raw as Record<string, unknown>).settings &&
    typeof (raw as Record<string, unknown>).settings === "object"
    ? ((raw as Record<string, unknown>).settings as Record<string, unknown>)
    : (raw as Record<string, unknown>);
  if (r.policy === "auto_best" || r.policy === "auto_free") out.policy = r.policy;
  if (r.atlas_brain_policy === "auto_best" || r.atlas_brain_policy === "auto_free")
    out.policy = r.atlas_brain_policy;
  out.per_turn_cap_usd = num(r.per_turn_cap_usd ?? r.atlas_paid_per_turn_cap_usd);
  out.per_day_cap_usd = num(r.per_day_cap_usd ?? r.atlas_paid_daily_cap_usd);
  if (Array.isArray(r.paid_providers))
    out.paid_providers = r.paid_providers.map(str).filter(Boolean);
  if (typeof r.atlas_paid_allowlist === "string")
    out.paid_providers = r.atlas_paid_allowlist.split(",").map((x) => x.trim()).filter(Boolean);
  if (str(r.atlas_voice_provider)) out.voice_provider = str(r.atlas_voice_provider);
  if (str(r.atlas_stt_provider)) out.stt_provider = str(r.atlas_stt_provider);
  if (str(r.atlas_voice_filler)) out.voice_filler = str(r.atlas_voice_filler) === "true";
  if (str(r.atlas_nvidia_voice)) out.nvidia_voice = str(r.atlas_nvidia_voice);
  if (str(r.atlas_edge_voice)) out.edge_voice = str(r.atlas_edge_voice);
  if (str(r.atlas_kokoro_voice)) out.kokoro_voice = str(r.atlas_kokoro_voice);
  out.kokoro_blend_voice = str(r.atlas_kokoro_blend_voice);
  const bw = num(r.atlas_kokoro_blend_weight);
  if (bw !== null) out.kokoro_blend_weight = Math.max(0, Math.min(100, bw));
  const vs = num(r.atlas_voice_speed);
  if (vs !== null) out.voice_speed = Math.max(0.5, Math.min(2, vs));
  const pitch = num(r.atlas_voice_pitch_hz);
  if (pitch !== null)
    out.voice_pitch_hz = Math.max(-50, Math.min(50, Math.round(pitch)));
  if (str(r.voice_provider)) out.voice_provider = str(r.voice_provider);
  if (str(r.stt_provider)) out.stt_provider = str(r.stt_provider);
  if (typeof r.voice_filler === "boolean") out.voice_filler = r.voice_filler;
  if (str(r.nvidia_voice)) out.nvidia_voice = str(r.nvidia_voice);
  if (str(r.edge_voice)) out.edge_voice = str(r.edge_voice);
  if (str(r.kokoro_voice)) out.kokoro_voice = str(r.kokoro_voice);
  if (typeof r.kokoro_blend_voice === "string") out.kokoro_blend_voice = r.kokoro_blend_voice;
  const bw2 = num(r.kokoro_blend_weight);
  if (bw2 !== null) out.kokoro_blend_weight = Math.max(0, Math.min(100, bw2));
  const vs2 = num(r.voice_speed);
  if (vs2 !== null) out.voice_speed = Math.max(0.5, Math.min(2, vs2));
  const pitch2 = num(r.voice_pitch_hz);
  if (pitch2 !== null)
    out.voice_pitch_hz = Math.max(-50, Math.min(50, Math.round(pitch2)));
  if (typeof r.voice_replies === "boolean") out.voice_replies = r.voice_replies;
  if (typeof r.wake_foreground === "boolean") out.wake_foreground = r.wake_foreground;
  if (typeof r.kill_switch === "boolean") out.kill_switch = r.kill_switch;
  if (typeof r.kill_switch_engaged === "boolean")
    out.kill_switch = r.kill_switch_engaged;
  return out;
}

/** Validate Auto-Best caps; returns an error string or null. */
export function capsError(s: OperatorSettings): string | null {
  if (s.policy !== "auto_best") return null;
  for (const [label, v] of [
    ["per-turn", s.per_turn_cap_usd],
    ["per-day", s.per_day_cap_usd],
  ] as const) {
    if (v !== null && (!Number.isFinite(v) || v < 0))
      return `The ${label} cap must be a number of dollars, 0 or more.`;
  }
  if (s.per_turn_cap_usd === null && s.per_day_cap_usd === null)
    return "Auto-Best needs at least one cap — Atlas never spends uncapped.";
  if (
    s.per_turn_cap_usd !== null &&
    s.per_day_cap_usd !== null &&
    s.per_turn_cap_usd > s.per_day_cap_usd
  )
    return "The per-turn cap cannot be higher than the per-day cap.";
  return null;
}

/** Foreground wake phrase: the word "atlas" as its own word. */
export function wakePhraseHeard(transcript: string): boolean {
  return /\batlas\b/i.test(transcript || "");
}

/**
 * Command carried by a wake utterance: null = no wake word,
 * "" = wake word only (keep listening for the command),
 * otherwise the words after "Atlas" ("Atlas, check Claude" ->
 * "check Claude"). A leading "hey" is part of the wake, not the
 * command. Wake never opens the menu — the command is captured
 * in place (Dominic dogfood).
 */
export function wakeCommandFrom(transcript: string): string | null {
  const m = /\batlas\b/i.exec(transcript || "");
  if (!m) return null;
  return transcript
    .slice(m.index + m[0].length)
    .replace(/^[\s,.:;!?-]+/, "")
    .trim();
}

/** Strip a repeated wake word from a captured follow-up utterance. */
export function stripWakePrefix(transcript: string): string {
  return (transcript || "")
    .replace(/^\s*(hey\s+)?atlas\b[\s,.:;!?-]*/i, "")
    .trim();
}

/**
 * Collapse repeated SR segments inside one command. Safari
 * revisions overlap: "get Claude get Claude go and get Claude to
 * read the art folder" (Dominic, 2026-12-31) is one command heard
 * as a tail fragment, then the fuller revision. Rules, in order:
 * immediate repeats of a >=2-word phrase collapse to one; a short
 * leading fragment whose >=2-word phrase recurs a few words later
 * inside a longer continuation is dropped in favour of the fuller
 * revision (keeping its lead-in, e.g. "go and"). Single-word
 * repeats ("very very") and distant repeats are left alone.
 */
export function dedupeRepeatedSegments(text: string): string {
  let words = (text || "").replace(/\s+/g, " ").trim().split(" ")
    .filter(Boolean);
  const norm = (w: string) => w.toLowerCase().replace(/[^a-z0-9']/g, "");
  const phraseAt = (i: number, n: number) =>
    words.slice(i, i + n).map(norm).join(" ");
  let changed = true;
  while (changed) {
    changed = false;
    // Immediate repeat: [P][P] -> [P], longest phrase first.
    outer: for (let n = Math.min(6, Math.floor(words.length / 2)); n >= 2; n--) {
      for (let i = 0; i + 2 * n <= words.length; i++) {
        if (phraseAt(i, n) && phraseAt(i, n) === phraseAt(i + n, n)) {
          words = [...words.slice(0, i + n), ...words.slice(i + 2 * n)];
          changed = true;
          break outer;
        }
      }
    }
    if (changed) continue;
    // Leading fragment superseded by a fuller revision: the first
    // >=2 words recur within the next few words and the recurrence
    // continues past them. Drop up to the revision's lead-in
    // (words immediately before the recurrence that are not part
    // of the fragment, e.g. "go and" in "... go and get Claude").
    for (let n = Math.min(4, words.length); n >= 2 && !changed; n--) {
      const head = phraseAt(0, n);
      if (!head) continue;
      for (let j = 1; j <= Math.min(8, words.length - n); j++) {
        if (phraseAt(j, n) === head && words.length > j + n) {
          // Keep up to 2 lead-in words before the recurrence when
          // they read as a command lead-in, not fragment tail.
          const lead = words.slice(Math.max(n, j - 2), j);
          const leadNorm = lead.map(norm).join(" ");
          const keepLead = /^(go and|go|and|please|now)$/.test(leadNorm)
            ? lead : [];
          words = [...keepLead, ...words.slice(j)];
          changed = true;
          break;
        }
      }
    }
  }
  return words.join(" ");
}

/**
 * Merge wake-capture segments without dropping the beginning.
 * Safari SR splits one command into segments/interims: the first
 * carries "go and get Claude to review the atlas", a later final
 * may carry only "folder please". Overwriting pending with the
 * latest segment delivered just the tail (Dominic dogfood), so:
 * growing interim replaces, tail segment appends, overlap dedupes,
 * and a shorter revision never shrinks what was already heard.
 * Revisions also arrive as supersets containing the earlier
 * fragment anywhere ("get Claude" then "go and get Claude to
 * read...") — containment wins over appending, which is what
 * produced "get Claude go and get Claude..." duplicates.
 */
export function mergeWakeCommand(existing: string, incoming: string): string {
  const a = (existing || "").replace(/\s+/g, " ").trim();
  const b = (incoming || "").replace(/\s+/g, " ").trim();
  if (!a) return dedupeRepeatedSegments(b);
  if (!b) return dedupeRepeatedSegments(a);
  const normWords = (t: string) =>
    t.toLowerCase().split(" ").map((w) => w.replace(/[^a-z0-9']/g, ""));
  const aw = a.split(" ");
  const bw = b.split(" ");
  const an = normWords(a);
  const bn = normWords(b);
  const contains = (hay: string[], needle: string[]) => {
    if (!needle.length || needle.length > hay.length) return false;
    for (let i = 0; i + needle.length <= hay.length; i++)
      if (needle.every((w, k) => hay[i + k] === w)) return true;
    return false;
  };
  if (contains(bn, an)) return dedupeRepeatedSegments(b);
  if (contains(an, bn)) return dedupeRepeatedSegments(a);
  const maxOverlap = Math.min(aw.length, bw.length);
  for (let n = maxOverlap; n > 0; n--) {
    if (an.slice(-n).join(" ") === bn.slice(0, n).join(" "))
      return dedupeRepeatedSegments(
        [...aw, ...bw.slice(n)].join(" "));
    if (bn.slice(-n).join(" ") === an.slice(0, n).join(" "))
      return dedupeRepeatedSegments(
        [...bw, ...aw.slice(n)].join(" "));
  }
  return dedupeRepeatedSegments(`${a} ${b}`);
}

/* Filler ("One moment.") is a backchannel for a SLOW turn only:
 * it fires if the brain has produced no spoken reply within this
 * window, and never for trivial utterances (greetings/acks) where
 * the reply itself is the acknowledgement — "hello" -> "one
 * second" -> "hello" reads as Atlas stalling (Dominic dogfood). */
export const FILLER_DELAY_MS = 1400;

const TRIVIAL_RE =
  /^(hi|hiya|hello|hey|yo|morning|afternoon|evening|good (morning|afternoon|evening|night)|thanks|thank you|cheers|ok|okay|yes|yeah|yep|no|nope|bye|goodbye|nice one|sound|sound mate|bro|mate)[.! ]*$/i;

export function isTrivialUtterance(text: string): boolean {
  const t = (text || "").trim();
  return t.length <= 24 && TRIVIAL_RE.test(t);
}

export function isIOSLike(ua: string, maxTouchPoints = 0): boolean {
  return (
    /iPad|iPhone|iPod/.test(ua) ||
    // iPadOS Safari reports as Macintosh with touch.
    (/Macintosh/.test(ua) && maxTouchPoints > 1)
  );
}

export const MIC_IOS_NOTE =
  "On iPad/iPhone the mic permission lasts only for this launch of Atlas — iOS asks again next time you open the app. That is an iOS limit, not Atlas forgetting. Text always works.";

export const WAKE_LIMITS =
  "On by default, foreground only: say “Atlas” then your command anywhere in the dashboard while it is open and on screen — the logo pulses while it takes the command and while Atlas replies; it does not open the menu (click the logo for that). Browsers will not open the mic before your first tap or keypress, so listening arms on load and starts after that first gesture (or immediately if mic permission is already granted). iOS grants mic permission per launch, so it asks again next time you open the app, and stops listening the moment you leave — there is no background wake word in a web app. Browser speech recognition may send audio to Apple/Google to transcribe. Turn it off any time with the toggle in the floating panel or here.";

/* ------------------------------------------------------------------ */
/* Floating button geometry (pure, unit-tested). The FAB docks to a   */
/* left/right edge; offset is the 0..1 ratio of its travel down the   */
/* viewport so rotation/resize keeps it where the user left it.       */
/* ------------------------------------------------------------------ */
export type FabDock = { edge: "left" | "right"; offset: number };
export const FAB_SIZE = 54;
export const FAB_MARGIN = 12;
export const FAB_DRAG_THRESHOLD = 6;
export const DEFAULT_FAB_DOCK: FabDock = { edge: "right", offset: 0.78 };

const clampN = (n: number, lo: number, hi: number) =>
  Math.min(hi, Math.max(lo, n));

export function parseFabDock(raw: unknown): FabDock {
  if (!raw || typeof raw !== "object") return { ...DEFAULT_FAB_DOCK };
  const r = raw as Record<string, unknown>;
  const offset = num(r.offset);
  return {
    edge: r.edge === "left" ? "left" : "right",
    offset: offset === null ? DEFAULT_FAB_DOCK.offset : clampN(offset, 0, 1),
  };
}

/** Clamp a FAB top-left inside the viewport (safe margins included by caller). */
export type ViewRect = { x: number; y: number; w: number; h: number };

export function clampFabPos(
  x: number, y: number, vw: number, vh: number,
  size = FAB_SIZE, margin = FAB_MARGIN, origin = { x: 0, y: 0 },
): { x: number; y: number } {
  return {
    x: clampN(x, origin.x + margin,
      Math.max(origin.x + margin, origin.x + vw - size - margin)),
    y: clampN(y, origin.y + margin,
      Math.max(origin.y + margin, origin.y + vh - size - margin)),
  };
}

export function dockPosition(
  dock: FabDock, vw: number, vh: number,
  size = FAB_SIZE, margin = FAB_MARGIN, origin = { x: 0, y: 0 },
): { x: number; y: number } {
  const travel = Math.max(0, vh - size - margin * 2);
  return clampFabPos(
    origin.x + (dock.edge === "left" ? margin : vw - size - margin),
    origin.y + margin + clampN(dock.offset, 0, 1) * travel,
    vw, vh, size, margin, origin,
  );
}

/** Nearest edge for a dropped FAB; offset from its clamped height. */
export function snapDock(
  x: number, y: number, vw: number, vh: number,
  size = FAB_SIZE, margin = FAB_MARGIN, origin = { x: 0, y: 0 },
): FabDock {
  const c = clampFabPos(x, y, vw, vh, size, margin, origin);
  const travel = Math.max(1, vh - size - margin * 2);
  return {
    edge: c.x + size / 2 < origin.x + vw / 2 ? "left" : "right",
    offset: clampN((c.y - origin.y - margin) / travel, 0, 1),
  };
}

export function isFabDrag(dx: number, dy: number): boolean {
  return Math.hypot(dx, dy) > FAB_DRAG_THRESHOLD;
}

/**
 * Panel top-left: beside the FAB's edge, bottom-aligned with it when
 * there is room, always clamped inside the viewport margins. Panel
 * size is measured after render; CSS caps it to the viewport first.
 */
export function panelPosition(
  fab: { x: number; y: number },
  panel: { w: number; h: number },
  vw: number, vh: number,
  size = FAB_SIZE, margin = FAB_MARGIN, origin = { x: 0, y: 0 },
): { x: number; y: number } {
  const leftSide = fab.x + size / 2 < origin.x + vw / 2;
  const x = origin.x + (leftSide ? margin : vw - margin - panel.w);
  /* Above the FAB when it fits (FAB stays visible/tappable to close),
     below it when docked high, else bottom-aligned and clamped. */
  const above = fab.y - 8 - panel.h;
  const below = fab.y + size + 8;
  const y = above >= origin.y + margin ? above
    : below + panel.h <= origin.y + vh - margin ? below
    : fab.y + size - panel.h;
  return {
    x: clampN(x, origin.x + margin,
      Math.max(origin.x + margin, origin.x + vw - margin - panel.w)),
    y: clampN(y, origin.y + margin,
      Math.max(origin.y + margin, origin.y + vh - margin - panel.h)),
  };
}

/**
 * Wake may fire only on the phrase, outside the TTS echo-guard window
 * and while Atlas itself is not speaking — its own voice saying
 * "Atlas" must never wake it.
 */
export function wakeShouldFire(
  transcript: string, now: number, guardUntil: number, ttsSpeaking: boolean,
): boolean {
  return !ttsSpeaking && now >= guardUntil && wakePhraseHeard(transcript);
}
