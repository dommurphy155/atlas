import { useState } from "react";
import { ClipboardPaste, Eye, Pencil, X } from "lucide-react";
import Markdown from "./Markdown";
import {
  collapsedPreview,
  isLongMessage,
  lineCount,
  pastedPreview,
  type PastedBlock,
} from "./pastedText";

/* Attachment-like chips for large pasted text. The textarea stays free
   for typing; each chip can be previewed, edited or removed. */
export default function PastedTextChips({
  blocks,
  onChange,
}: {
  blocks: PastedBlock[];
  onChange: (blocks: PastedBlock[]) => void;
}) {
  const [openId, setOpenId] = useState<string | null>(null);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editText, setEditText] = useState("");

  if (!blocks.length) return null;

  const open = blocks.find((b) => b.id === openId) || null;

  return (
    <div className="pasted-text-wrap">
      <div className="pasted-text-row">
        {blocks.map((block) => {
          const lines = lineCount(block.text);
          return (
            <div
              key={block.id}
              className={`pasted-text-chip ${openId === block.id ? "on" : ""}`}
              title={pastedPreview(block.text)}
            >
              <ClipboardPaste size={15} strokeWidth={1.75} aria-hidden="true" />
              <button
                type="button"
                className="pasted-text-chip-main"
                aria-expanded={openId === block.id}
                aria-label={`Preview pasted text, ${lines} lines`}
                onClick={() => {
                  setOpenId(openId === block.id ? null : block.id);
                  setEditingId(null);
                }}
              >
                <span className="pasted-text-chip-title">
                  Pasted text · {lines} {lines === 1 ? "line" : "lines"}
                </span>
                <span className="pasted-text-chip-preview">
                  {pastedPreview(block.text)}
                </span>
              </button>
              <button
                type="button"
                className="pasted-text-chip-btn"
                aria-label="View pasted text"
                title="View"
                onClick={() => {
                  setOpenId(block.id);
                  setEditingId(null);
                }}
              >
                <Eye size={13} strokeWidth={1.75} />
              </button>
              <button
                type="button"
                className="pasted-text-chip-btn"
                aria-label="Remove pasted text"
                title="Remove"
                onClick={() => {
                  onChange(blocks.filter((b) => b.id !== block.id));
                  if (openId === block.id) setOpenId(null);
                  if (editingId === block.id) setEditingId(null);
                }}
              >
                <X size={13} strokeWidth={2} />
              </button>
            </div>
          );
        })}
      </div>
      {open && (
        <div className="pasted-text-panel" role="region" aria-label={`Pasted text preview, ${lineCount(open.text)} lines`}>
          <div className="pasted-text-panel-head">
            <span>
              Pasted text · {lineCount(open.text)} lines ·{" "}
              {open.text.length.toLocaleString()} characters
            </span>
            <span className="pasted-text-panel-actions">
              {editingId === open.id ? (
                <>
                  <button
                    type="button"
                    onClick={() => {
                      onChange(
                        blocks.map((b) =>
                          b.id === open.id ? { ...b, text: editText } : b,
                        ),
                      );
                      setEditingId(null);
                    }}
                  >
                    Save
                  </button>
                  <button type="button" onClick={() => setEditingId(null)}>
                    Cancel
                  </button>
                </>
              ) : (
                <button
                  type="button"
                  onClick={() => {
                    setEditText(open.text);
                    setEditingId(open.id);
                  }}
                >
                  <Pencil size={12} strokeWidth={1.75} /> Edit
                </button>
              )}
              <button type="button" onClick={() => setOpenId(null)}>
                Close
              </button>
            </span>
          </div>
          {editingId === open.id ? (
            <textarea
              className="pasted-text-edit"
              value={editText}
              aria-label="Edit pasted text"
              onChange={(e) => setEditText(e.target.value)}
            />
          ) : (
            <pre className="pasted-text-full" tabIndex={0} aria-label="Full pasted text">{open.text}</pre>
          )}
        </div>
      )}
    </div>
  );
}

/* Long sent user messages collapse to their first portion behind
   Show more / Show less. Copy/edit/resend still use the full text —
   this only changes display. */
export function LongUserMessage({ text }: { text: string }) {
  const [expanded, setExpanded] = useState(false);
  if (!isLongMessage(text)) return <Markdown text={text} />;
  const lines = lineCount(text);
  return (
    <div className="long-user-message">
      <Markdown text={expanded ? text : collapsedPreview(text)} />
      <button
        type="button"
        className="long-user-toggle"
        aria-expanded={expanded}
        onClick={(e) => {
          e.stopPropagation();
          setExpanded((v) => !v);
        }}
        onPointerDown={(e) => e.stopPropagation()}
      >
        {expanded ? "Show less" : `Show more · ${lines} lines`}
      </button>
    </div>
  );
}
