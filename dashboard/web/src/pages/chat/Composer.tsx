import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { api } from "../../lib/api";
import AgentIcon from "./AgentIcon";
import PastedTextChips from "./PastedTextChips";
import {
  isLargePaste, makePastedBlock, type PastedBlock,
} from "./pastedText";

type Commands = {
  agents: { name: string; display: string }[];
  skills: string[];
  plugins: string[];
};

type Item = { kind: "agent" | "skill" | "plugin"; name: string; label: string };

// Composer with a "/" menu. Typing "/" at the start of an empty composer opens
// it; the list is filtered as you type, arrow keys move, Enter inserts, Escape
// closes. Insertion is text, not a send: you still choose what to do with it.
export default function Composer({
  value,
  onChange,
  onSend,
  busy,
  placeholder,
  title,
  inputRef,
  onPasteFiles,
  pastedBlocks = [],
  onPastedBlocksChange,
}: {
  value: string;
  onChange: (v: string) => void;
  onSend: () => void;
  busy: boolean;
  placeholder: string;
  title?: string;
  inputRef: React.MutableRefObject<HTMLTextAreaElement | null>;
  onPasteFiles?: (files: File[]) => void;
  pastedBlocks?: PastedBlock[];
  onPastedBlocksChange?: (blocks: PastedBlock[]) => void;
}) {
  const [cmds, setCmds] = useState<Commands | null>(null);
  const [open, setOpen] = useState(false);
  const [sel, setSel] = useState(0);
  const listRef = useRef<HTMLDivElement>(null);

  // Loaded once per mount; cheap, and the endpoint reads straight off disk.
  useEffect(() => {
    let live = true;
    api
      .chatCommands()
      .then((c) => live && setCmds(c))
      .catch(() => live && setCmds({ agents: [], skills: [], plugins: [] }));
    return () => {
      live = false;
    };
  }, []);

  const items = useMemo<Item[]>(() => {
    if (!cmds) return [];
    const all: Item[] = [
      ...cmds.agents.map((a) => ({
        kind: "agent" as const,
        name: a.name,
        label: a.display,
      })),
      ...cmds.skills.map((s) => ({ kind: "skill" as const, name: s, label: s })),
      ...cmds.plugins.map((p) => ({ kind: "plugin" as const, name: p, label: p })),
    ];
    return all;
  }, [cmds]);

  // The query is whatever follows the leading "/".
  const query = open && value.startsWith("/") ? value.slice(1).toLowerCase() : null;
  const shown = useMemo(() => {
    if (query === null) return [];
    const q = query.trim();
    if (!q) return items;
    return items.filter(
      (i) =>
        i.name.toLowerCase().includes(q) || i.label.toLowerCase().includes(q),
    );
  }, [query, items]);

  useEffect(() => {
    setSel(0);
  }, [query]);

  // Autosize BEFORE paint, and only when the height actually changes.
  // The old post-paint effect set height:auto then scrollHeight on every
  // keystroke: the box collapsed and regrew each character, the caret
  // dropped below the text line and the button bar jumped around.
  useLayoutEffect(() => {
    const el = inputRef.current;
    if (!el) return;
    const max = parseFloat(getComputedStyle(el).maxHeight) || 168;
    el.style.height = "auto";
    const next = Math.min(el.scrollHeight, max);
    el.style.height = `${next}px`;
    el.style.overflowY = el.scrollHeight > max ? "auto" : "hidden";
  }, [value, inputRef]);

  useEffect(() => {
    if (!open) return;
    const el = listRef.current?.querySelector<HTMLElement>(`[data-i="${sel}"]`);
    el?.scrollIntoView({ block: "nearest" });
  }, [sel, open]);

  function insert(it: Item) {
    const token = `/${it.name} `;
    onChange(token);
    setOpen(false);
    inputRef.current?.focus();
  }

  function onKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (open && e.key === "Enter" && !e.shiftKey && !shown.length) {
      // Menu open but nothing matches: Enter must not send the raw "/query"
      // as a message. Close the menu and keep the text for editing.
      e.preventDefault();
      setOpen(false);
      return;
    }
    if (open && shown.length) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setSel((s) => (s + 1) % shown.length);
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        setSel((s) => (s - 1 + shown.length) % shown.length);
        return;
      }
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        insert(shown[sel] || shown[0]);
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        setOpen(false);
        return;
      }
    }
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      if (!busy) onSend();
    }
  }

  return (
    <div className="chat-composer-wrap">
      {onPastedBlocksChange && (
        <PastedTextChips blocks={pastedBlocks} onChange={onPastedBlocksChange} />
      )}
      {open && shown.length > 0 && (
        <div className="slash-menu" ref={listRef} role="listbox" id="chat-slash-menu">
          {shown.map((it, i) => (
            <button
              key={`${it.kind}-${it.name}`}
              id={`slash-${i}`}
              data-i={i}
              tabIndex={-1}
              role="option"
              aria-selected={i === sel}
              className={`slash-item ${i === sel ? "on" : ""}`}
              onMouseEnter={() => setSel(i)}
              onClick={() => insert(it)}
            >
              {it.kind === "agent" ? (
                <AgentIcon agent={it.name} size={13} />
              ) : (
                <span className="slash-kind">{it.kind[0].toUpperCase()}</span>
              )}
              <span className="slash-label">{it.label}</span>
              <span className="slash-kind-tag">{it.kind}</span>
            </button>
          ))}
        </div>
      )}
      <textarea
        ref={inputRef}
        role="combobox"
        aria-expanded={open}
        aria-controls="chat-slash-menu"
        aria-activedescendant={
          open && shown[sel] ? `slash-${sel}` : undefined
        }
        aria-label="Message"
        className="chat-input"
        rows={1}
        value={value}
        placeholder={placeholder}
        title={title}
        onChange={(e) => {
          const v = e.target.value;
          onChange(v);
          // "/" opens the menu only at the very start of an empty composer, so
          // a slash mid-sentence stays a slash.
          setOpen(v.startsWith("/") && !v.slice(1).includes(" "));
        }}
        onKeyDown={onKeyDown}
        onPaste={(e) => {
          // Pasted image/video files become attachments. A large block
          // of plain text becomes an attachment-like chip instead of
          // filling the textarea, so typing can carry on immediately.
          // Small pastes stay inline, untouched.
          const files = Array.from(e.clipboardData?.files || []);
          if (files.length && onPasteFiles) {
            e.preventDefault();
            onPasteFiles(files);
            return;
          }
          const text = e.clipboardData?.getData("text/plain") || "";
          if (text && onPastedBlocksChange && isLargePaste(text)) {
            e.preventDefault();
            onPastedBlocksChange([...pastedBlocks, makePastedBlock(text)]);
            requestAnimationFrame(() => inputRef.current?.focus());
          }
        }}
      />
    </div>
  );
}
