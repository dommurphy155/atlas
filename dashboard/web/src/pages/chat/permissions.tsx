import { Check, ChevronDown, Hand, ShieldAlert, ShieldCheck } from "lucide-react";
import { useEffect, useState } from "react";
import { api } from "../../lib/api";
import GlassMenu from "./GlassMenu";
import type { PermissionMode } from "./types";

/* The three permission modes, in reference order. Copy is exact:
   labels/descriptions come from the product reference, Full access is
   matte orange with a checkmark when selected. */
export const PERMISSION_MODES: {
  id: PermissionMode;
  label: string;
  description: string;
}[] = [
  {
    id: "ask",
    label: "Ask for approval",
    description: "Always ask to edit external files and use the internet",
  },
  {
    id: "approve_for_me",
    label: "Approve for me",
    description: "Only ask for actions detected as potentially unsafe",
  },
  {
    id: "full",
    label: "Full access",
    description: "Full computer access (elevated risk)",
  },
];

export function normalizeMode(raw: string | undefined | null): PermissionMode {
  if (raw === "ask" || raw === "full") return raw;
  if (raw === "workspace" || raw === "readonly" || raw === "manual")
    return "ask";
  return "approve_for_me";
}

export function modeLabel(mode: PermissionMode): string {
  return PERMISSION_MODES.find((m) => m.id === mode)?.label ?? mode;
}

function ModeIcon({ mode, size = 18 }: { mode: PermissionMode; size?: number }) {
  if (mode === "ask") return <Hand size={size} strokeWidth={1.75} />;
  if (mode === "full") return <ShieldAlert size={size} strokeWidth={1.75} />;
  return <ShieldCheck size={size} strokeWidth={1.75} />;
}

/* Honest per-harness note: Claude Code, Codex (app-server) and
   Hermes (ACP) prompt mid-turn with approval cards. Hermes needs
   its ACP extra installed; without it the one-shot fallback blocks
   actions needing approval instead of asking, and says so in chat. */
function harnessNote(agent: string, classifierAvailable: boolean): string {
  if (agent === "atlas")
    return "Atlas acts through tiered operator tools: reads and reversible changes run with undo, consequential actions card here, and destructive/spend/security actions always need your tap — Full access never waives those.";
  if (agent === "claude")
    return classifierAvailable
      ? ""
      : "Approve for me asks with approval cards on this routing — Claude's auto-approve classifier needs real Anthropic routing. Full access never asks.";
  if (agent === "opencode")
    return "OpenCode runs headless: Ask auto-rejects permission prompts instead of asking; Approve/Full auto-approve.";
  if (agent === "hermes")
    return "Hermes asks mid-turn over ACP. Cards expire after 50s (Hermes auto-denies at 60s).";
  return "";
}

export default function PermissionsButton({
  agent,
  mode,
  onChange,
  disabled,
  modes,
}: {
  agent: string;
  mode: PermissionMode;
  onChange: (mode: PermissionMode) => void;
  disabled?: boolean;
  /** Restrict offered modes (room: Codex is read-only, no Full access). */
  modes?: PermissionMode[];
}) {
  const [open, setOpen] = useState(false);
  // Classifier warning only when it matters: routing to real
  // Anthropic (with a key) enables Claude auto mode, so no note.
  // Unknown state keeps the honest note.
  const [classifierAvailable, setClassifierAvailable] = useState(false);
  useEffect(() => {
    if (agent !== "claude" || !open) return;
    let live = true;
    api.modelProviders()
      .then((r) => {
        if (live) setClassifierAvailable(
          Boolean(r.claude_classifier_available));
      })
      .catch(() => { /* keep the honest note */ });
    return () => { live = false; };
  }, [agent, open]);
  const note = harnessNote(agent, classifierAvailable);
  return (
    <div className="chat-menu-wrap perm-wrap">
      <button
        type="button"
        className={`perm-btn ${mode === "full" ? "full" : ""}`}
        onClick={() => setOpen((v) => !v)}
        disabled={disabled}
        aria-haspopup="menu"
        aria-expanded={open}
        title="Permissions"
        aria-label={`Permissions: ${modeLabel(mode)}`}
      >
        <ModeIcon mode={mode} size={14} />
        <span>{modeLabel(mode)}</span>
        <ChevronDown size={12} strokeWidth={1.75} />
      </button>
      <GlassMenu
        open={open}
        onClose={() => setOpen(false)}
        placement="up"
        label="Permissions"
        className="perm-menu"
      >
        {PERMISSION_MODES.filter((m) => !modes || modes.includes(m.id)).map((m) => (
          <button
            key={m.id}
            type="button"
            role="menuitemradio"
            aria-checked={mode === m.id}
            className={`perm-item ${m.id === "full" ? "full" : ""} ${
              mode === m.id ? "on" : ""
            }`}
            onClick={() => {
              setOpen(false);
              if (m.id !== mode) onChange(m.id);
            }}
          >
            <span className="perm-item-ic">
              <ModeIcon mode={m.id} size={20} />
            </span>
            <span className="perm-item-text">
              <span className="perm-item-label">{m.label}</span>
              <span className="perm-item-desc">{m.description}</span>
            </span>
            {mode === m.id && (
              <Check size={18} strokeWidth={2} className="perm-item-check" />
            )}
          </button>
        ))}
        {note && <div className="perm-note">{note}</div>}
      </GlassMenu>
    </div>
  );
}
