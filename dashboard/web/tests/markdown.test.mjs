// Markdown renderer fixture tests: compile the TSX with esbuild and render
// to strings via react-dom/server? The module uses JSX; instead we test the
// pure block/inline helpers by rendering with ReactDOMServer (available via
// the app's react-dom dependency through esbuild bundling).
import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const dir = mkdtempSync(join(tmpdir(), "atlas-md-"));
const entry = join(dir, "entry.tsx");
const out = join(mkdtempSync(join(tmpdir(), "atlas-md-out-")), "mod.mjs");
writeFileSync(entry, `
import Markdown from ${JSON.stringify(join(process.cwd(), "src/pages/chat/Markdown.tsx"))};
export default Markdown;
`);
execFileSync(join(process.cwd(), "node_modules", ".bin", "esbuild"),
  [entry, "--bundle", "--format=esm", "--outfile=" + out, "--loader:.tsx=tsx", "--jsx=automatic"],
  { stdio: "pipe" });
const { default: Markdown } = await import(pathToFileURL(out).href);
const { renderToStaticMarkup } = await import("react-dom/server");
const { createElement } = await import("react");

function html(src) { return renderToStaticMarkup(createElement(Markdown, { text: src })); }

test("fenced code keeps literal content and language label", () => {
  const s = html("```py\nprint('**not bold**')\n```");
  assert.match(s, /chat-code-lang/);
  assert.match(s, /\*\*not bold\*\*/);
});

test("unterminated fence degrades to code block, not lost text", () => {
  const s = html("before\n\n```\nstill here");
  assert.match(s, /still here/);
});

test("table cells split on unescaped pipes only", () => {
  const s = html("| A | B |\n| --- | --- |\n| x \\| y | z |");
  assert.match(s, /x \| y/);
});

test("nested list renders child items under parent", () => {
  const s = html("- parent\n  - child\n- sibling");
  assert.match(s, /parent/);
  assert.match(s, /child/);
  assert.match(s, /sibling/);
});

test("unsafe link hrefs are not rendered as anchors", () => {
  const s = html("[click](javascript:alert(1))");
  assert.doesNotMatch(s, /href="javascript:/);
});

test("unclosed inline markers stay literal text", () => {
  const s = html("a **bold");
  assert.match(s, /\*\*bold/);
});

test("empty-label link renders with href as label (does not vanish)", () => {
  const s = html("see [](https://example.com/x) end");
  assert.match(s, /href="https:\/\/example\.com\/x"/);
  assert.match(s, />https:\/\/example\.com\/x</);
});

test("empty-label unsafe link renders label text, not an anchor", () => {
  const s = html("[](javascript:alert)");
  assert.doesNotMatch(s, /<a /);
  assert.match(s, /javascript:alert/);
});

test("deeply nested blockquote is depth-capped, content kept", () => {
  const src = "> ".repeat(200) + "deep text";
  const s = html(src);
  assert.match(s, /deep text/);
  const quotes = (s.match(/<blockquote/g) || []).length;
  assert.ok(quotes <= 10, `blockquote nesting ${quotes} exceeds cap`);
});
