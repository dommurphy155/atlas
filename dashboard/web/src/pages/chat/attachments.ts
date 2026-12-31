// Composer attachments + voice: pure helpers (validation, capability
// notes, stored-message markers, speech-recognition detection).
// Server is the authority — it re-sniffs magic bytes and enforces the
// same caps; these checks just fail fast with a readable reason.

export type Attachment = {
  id: string;
  kind: "image" | "video";
  mime: string;
  name: string;
  size: number;
  frames: number;
  note: string;
  url: string;
};

export const MAX_IMAGE_BYTES = 8 * 1024 * 1024;
export const MAX_VIDEO_BYTES = 25 * 1024 * 1024;
export const MAX_PER_MESSAGE = 4;

const IMAGE_TYPES = ["image/png", "image/jpeg", "image/gif", "image/webp"];
const VIDEO_TYPES = ["video/mp4", "video/quicktime", "video/webm"];
export const ACCEPT = [...IMAGE_TYPES, ...VIDEO_TYPES].join(",");

export function validateFile(
  name: string,
  type: string,
  size: number,
  currentCount: number,
): string | null {
  if (currentCount >= MAX_PER_MESSAGE)
    return `At most ${MAX_PER_MESSAGE} attachments per message.`;
  const isImage = IMAGE_TYPES.includes(type);
  const isVideo = VIDEO_TYPES.includes(type);
  if (!isImage && !isVideo)
    return `${name}: only PNG, JPEG, GIF or WebP images and MP4, MOV or WebM video can be attached.`;
  const cap = isImage ? MAX_IMAGE_BYTES : MAX_VIDEO_BYTES;
  if (size > cap)
    return `${name} is ${(size / 1048576).toFixed(1)}MB — max ${cap / 1048576}MB for ${isImage ? "images" : "video"}.`;
  if (size === 0) return `${name} is empty.`;
  return null;
}

/** How attachments reach each harness — shown in the composer so the
 *  degradation (video frames, Hermes one-shot paths) is never silent. */
export function capabilityNote(agent: string): string {
  switch (agent) {
    case "atlas":
      return "Images go to the Atlas brain when it supports vision; otherwise Atlas says so and works from your text. Video is sent as extracted frames.";
    case "claude":
      return "Images go to Claude Code as native image blocks. Video is sent as extracted frames.";
    case "codex":
      return "Images go to Codex as native localImage input. Video is sent as extracted frames.";
    case "hermes":
      return "Images go to Hermes as native ACP image blocks. Video is sent as extracted frames.";
    case "opencode":
      return "Images go to OpenCode as file attachments. Video is sent as extracted frames.";
    default:
      return "Images attach natively where the harness supports them. Video is sent as extracted frames.";
  }
}

// Stored user-message marker: [[attachment:<id>:<kind>:<name>]]
// Written by the backend (attachments.marker) and mirrored here for
// the optimistic bubble; stripped from display text, rendered as a
// preview fetched from the auth-gated serving endpoint.
const MARKER = /\[\[attachment:([a-f0-9]{32}):(image|video):([^\]]*)\]\]/g;

export type MarkerRef = { id: string; kind: "image" | "video"; name: string };

export function splitMarkers(content: string): {
  text: string;
  attachments: MarkerRef[];
} {
  const attachments: MarkerRef[] = [];
  const text = content
    .replace(MARKER, (_m, id, kind, name) => {
      attachments.push({ id, kind, name });
      return "";
    })
    .replace(/\n{3,}/g, "\n\n")
    .trim();
  return { text, attachments };
}

export function markerFor(a: Attachment): string {
  return `[[attachment:${a.id}:${a.kind}:${a.name}]]`;
}

// ---------------------------------------------------------------------------
// Voice dictation (Web Speech API). No server transcriber exists, so
// unsupported browsers get an honest disabled state with the reason.
// ---------------------------------------------------------------------------
export type SpeechCtor = new () => SpeechRecognitionLike;

export interface SpeechRecognitionLike {
  lang: string;
  interimResults: boolean;
  continuous: boolean;
  onstart: (() => void) | null;
  onresult: ((e: SpeechResultEventLike) => void) | null;
  onerror: ((e: { error: string }) => void) | null;
  onend: (() => void) | null;
  start: () => void;
  stop: () => void;
  abort?: () => void;
}

export interface SpeechResultEventLike {
  resultIndex: number;
  results: ArrayLike<{ isFinal: boolean; 0: { transcript: string } }>;
}

export function speechCtor(
  win: Record<string, unknown> = window as unknown as Record<string, unknown>,
): SpeechCtor | null {
  const ctor = win.SpeechRecognition || win.webkitSpeechRecognition;
  return typeof ctor === "function" ? (ctor as SpeechCtor) : null;
}

export function voiceUnavailableReason(
  win: Record<string, unknown> = window as unknown as Record<string, unknown>,
  secure: boolean = window.isSecureContext,
): string | null {
  if (!secure)
    return "Voice dictation needs a secure context (https or localhost) and a browser with speech recognition. No server transcriber is installed.";
  if (!speechCtor(win))
    return "This browser has no Web Speech recognition (Chrome/Edge do), and no server transcriber is installed, so dictation is unavailable here.";
  return null;
}
