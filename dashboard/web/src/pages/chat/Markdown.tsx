import { memo, ReactNode } from "react";

/* Agent output is markdown. This renders it as markdown — headings, lists,
   tables, quotes, fenced code, and inline **bold** *italic* `code` ~~strike~~
   [links](url) — without ever touching innerHTML. Everything is a React text
   node, so a strict CSP holds and agent output cannot inject markup.
   Unclosed fences and stray markers degrade to plain text instead of vanishing. */

const SAFE = /^(https?:|mailto:)/i;

function inline(text: string, key: string): ReactNode[] {
  const out: ReactNode[] = [];
  // code first: its contents are literal, never further parsed
  const re =
    /(`+)([\s\S]*?)\1|\*\*([\s\S]+?)\*\*|__([\s\S]+?)__|~~([\s\S]+?)~~|\*([^*\n]+?)\*|_([^_\n]+?)_|\[([^\]]*)\]\(([^)\s]+)\)/g;
  let last = 0;
  let m: RegExpExecArray | null;
  let n = 0;
  while ((m = re.exec(text))) {
    if (m.index > last) out.push(text.slice(last, m.index));
    const k = `${key}i${n++}`;
    if (m[1]) out.push(<code key={k} className="chat-inline-code">{m[2]}</code>);
    else if (m[3] || m[4]) out.push(<strong key={k}>{m[3] || m[4]}</strong>);
    else if (m[5]) out.push(<s key={k}>{m[5]}</s>);
    else if (m[6] || m[7]) out.push(<em key={k}>{m[6] || m[7]}</em>);
    else if (m[9]) {
      // Keyed on the HREF group, not the label: [](url) has an empty
      // label (m[8] === "") and the old m[8] check made the whole link
      // vanish. Empty label falls back to showing the href itself.
      const href = m[9];
      const label = m[8] || href;
      out.push(
        SAFE.test(href) ? (
          <a key={k} className="chat-link" href={href} target="_blank" rel="noreferrer noopener">
            {label}
          </a>
        ) : (
          <span key={k}>{label}</span>
        ),
      );
    }
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

function Table({ rows }: { rows: string[][] }) {
  const [head, ...body] = rows;
  return (
    <div className="chat-table-wrap">
      <table className="chat-table">
        <thead>
          <tr>
            {head.map((c, i) => (
              <th key={i}>{inline(c, `th${i}`)}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {body.map((r, i) => (
            <tr key={i}>
              {r.map((c, j) => (
                <td key={j}>{inline(c, `td${i}-${j}`)}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

const MAX_QUOTE_DEPTH = 8;

function blocks(src: string, depth = 0): ReactNode[] {
  const lines = src.replace(/\r\n?/g, "\n").split("\n");
  const out: ReactNode[] = [];
  let i = 0;
  let key = 0;

  while (i < lines.length) {
    const line = lines[i];

    // fenced code — an unterminated fence runs to the end rather than eating the text
    const fence = line.match(/^\s*(```|~~~)\s*([\w+-]*)\s*$/);
    if (fence) {
      const marker = fence[1];
      const lang = fence[2] || "";
      const body: string[] = [];
      i++;
      while (i < lines.length && !new RegExp(`^\\s*${marker}\\s*$`).test(lines[i])) {
        body.push(lines[i]);
        i++;
      }
      i++; // closing fence (or past the end)
      out.push(
        <pre key={`b${key++}`} className="chat-code">
          {lang && <span className="chat-code-lang">{lang}</span>}
          <code>{body.join("\n")}</code>
        </pre>,
      );
      continue;
    }

    if (!line.trim()) {
      i++;
      continue;
    }

    // heading
    const h = line.match(/^(#{1,6})\s+(.*)$/);
    if (h) {
      const level = Math.min(3, h[1].length);
      out.push(
        <div key={`b${key++}`} className={`chat-h chat-h${level}`}>
          {inline(h[2].replace(/\s+#+\s*$/, ""), `h${key}`)}
        </div>,
      );
      i++;
      continue;
    }

    if (/^\s*([-*_])\s*\1\s*\1[\s\S]*$/.test(line) && line.trim().length <= 8) {
      out.push(<hr key={`b${key++}`} className="chat-hr" />);
      i++;
      continue;
    }

    // table: a header row followed by a --- separator
    if (line.includes("|") && /^\s*\|?[\s:-]+\|[\s:|-]*$/.test(lines[i + 1] || "")) {
      // Split on unescaped pipes only; \| inside a cell is literal.
      const cells = (l: string) =>
        l
          .replace(/^\s*\|/, "")
          .replace(/\|\s*$/, "")
          .split(/(?<!\\)\|/)
          .map((c) => c.trim().replace(/\\\|/g, "|"));
      const rows = [cells(line)];
      i += 2;
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
        rows.push(cells(lines[i]));
        i++;
      }
      out.push(<Table key={`b${key++}`} rows={rows} />);
      continue;
    }

    // blockquote
    if (/^\s*>\s?/.test(line)) {
      const body: string[] = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        body.push(lines[i].replace(/^\s*>\s?/, ""));
        i++;
      }
      // Depth-capped recursion: agent output with thousands of nested
      // "> > > …" markers recursed once per level and could blow the
      // stack. Past the cap the remainder renders as plain text.
      out.push(
        <blockquote key={`b${key++}`} className="chat-quote">
          {depth >= MAX_QUOTE_DEPTH
            ? body.join("\n")
            : blocks(body.join("\n"), depth + 1)}
        </blockquote>,
      );
      continue;
    }

    // lists — same marker kind and indent keeps the run together; deeper
    // indents nest under the previous item (indent-aware, one level of
    // run collection with recursive rendering of child runs).
    const bullet = line.match(/^(\s*)([-*+])\s+(.*)$/);
    const numbered = line.match(/^(\s*)(\d+)[.)]\s+(.*)$/);
    if (bullet || numbered) {
      const ordered = !!numbered;
      const indent = (bullet || numbered)![1].length;
      type Item = { text: string; children: Item[] };
      const items: Item[] = [];
      const stack: { indent: number; list: Item[] }[] = [{ indent, list: items }];
      while (i < lines.length) {
        const b = lines[i].match(/^(\s*)([-*+])\s+(.*)$/);
        const n = lines[i].match(/^(\s*)\d+[.)]\s+(.*)$/);
        const m = ordered ? n : b;
        if (!m || (ordered ? !!b : !!n)) break;
        const curIndent = m[1].length;
        const text = ordered ? m[2] : m[3];
        while (stack.length > 1 && curIndent < stack[stack.length - 1].indent) stack.pop();
        const top = stack[stack.length - 1];
        if (curIndent > top.indent) {
          const parent = top.list[top.list.length - 1];
          if (!parent) break;
          const childList: Item[] = [];
          parent.children = childList;
          stack.push({ indent: curIndent, list: childList });
        }
        stack[stack.length - 1].list.push({ text, children: [] });
        i++;
      }
      const renderItems = (list: Item[], path: string): ReactNode[] =>
        list.map((it, j) => (
          <li key={`${path}-${j}`}>
            {inline(it.text, `${path}-${j}`)}
            {it.children.length > 0 && (
              <ul className="chat-list">{renderItems(it.children, `${path}-${j}`)}</ul>
            )}
          </li>
        ));
      const List = ordered ? "ol" : "ul";
      out.push(
        <List key={`b${key++}`} className="chat-list">
          {renderItems(items, `l${key}`)}
        </List>,
      );
      continue;
    }

    // paragraph: soft-wrapped lines join into one block
    const para: string[] = [];
    while (i < lines.length) {
      const l = lines[i];
      if (
        !l.trim() ||
        /^\s*(```|~~~)/.test(l) ||
        /^(#{1,6})\s+/.test(l) ||
        /^\s*>\s?/.test(l) ||
        /^\s*([-*+]|\d+[.)])\s+/.test(l)
      )
        break;
      para.push(l);
      i++;
    }
    out.push(
      <p key={`b${key++}`} className="chat-p">
        {inline(para.join("\n"), `p${key}`)}
      </p>,
    );
  }
  return out;
}

function Markdown({ text }: { text: string }) {
  return <div className="chat-prose">{blocks(text)}</div>;
}

export default memo(Markdown);
