import { useState } from "react";
import type { ParsedDiff } from "./diff";

const COLLAPSE_AT = 40;

/** Clean diff card: file path, +added/-removed, mono lines, large diffs
 *  collapse behind an explicit expand. */
export default function DiffView({ diff }: { diff: ParsedDiff }) {
  const [open, setOpen] = useState(diff.lines.length <= COLLAPSE_AT);
  const shown = open ? diff.lines : diff.lines.slice(0, COLLAPSE_AT);
  return (
    <div className="chat-diff">
      <div className="chat-diff-head">
        <span className="chat-diff-path mono" title={diff.path}>
          {diff.path || "file edit"}
        </span>
        <span className="chat-diff-counts mono">
          <span className="chat-diff-plus">+{diff.added}</span>{" "}
          <span className="chat-diff-minus">-{diff.removed}</span>
        </span>
      </div>
      <div className="chat-diff-body mono" role="table" aria-label={`Diff for ${diff.path || "file"}`}>
        {shown.map((l, i) => (
          <div key={i} className={`chat-diff-line ${l.kind}`}>
            <span className="chat-diff-sign" aria-hidden="true">
              {l.kind === "add" ? "+" : l.kind === "del" ? "-" : " "}
            </span>
            <span className="chat-diff-text">{l.text || " "}</span>
          </div>
        ))}
      </div>
      {diff.lines.length > COLLAPSE_AT && (
        <button
          type="button"
          className="chat-diff-more"
          aria-expanded={open}
          onClick={() => setOpen((v) => !v)}
        >
          {open
            ? "Collapse diff"
            : `Show all ${diff.lines.length} lines`}
        </button>
      )}
    </div>
  );
}
