// Composer caret/height regression pins: autosize must never collapse
// the live textarea (iOS painted the caret on a phantom line below the
// text), and must re-measure on keyboard/resize/font changes.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
const web = join(dirname(fileURLToPath(import.meta.url)), "..");
const read = (p) => readFileSync(join(web, p), "utf8");

test("composer autosize measures a mirror, never collapses live textarea", () => {
  const auto = read("src/pages/chat/autosize.ts");
  assert.ok(auto.includes('document.createElement("textarea")'), "mirror element");
  assert.ok(auto.includes("mirror.scrollHeight"), "mirror measured");
  assert.ok(!auto.includes('el.style.height = "auto"'), "live element never collapsed");
  assert.ok(auto.includes("el.scrollTop = 0"), "scroll reset when content fits");
  assert.ok(auto.includes("visualViewport"), "keyboard resize re-measures");
  assert.ok(auto.includes('addEventListener("resize"'), "window resize re-measures");
  assert.ok(auto.includes("document.fonts"), "font swap re-measures");
  const composer = read("src/pages/chat/Composer.tsx");
  assert.ok(composer.includes("useAutosizeTextarea(inputRef, value"));
  assert.ok(!composer.includes('el.style.height = "auto"'));
  const room = read("src/pages/chat/room/RoomWorkspace.tsx");
  assert.ok(room.includes("useAutosizeTextarea(composerRef, composer"),
    "Multi-Chat composer autosizes the same way");
});

test("composer height quantised to whole lines, mirror font exact", () => {
  const auto = read("src/pages/chat/autosize.ts");
  // Safari font shorthand unreliable: copy properties individually.
  assert.ok(!auto.includes("`font:${cs.font}`"), "no font shorthand");
  for (const prop of ["fontFamily", "fontWeight", "fontStyle",
                      "overflowWrap", "tabSize"])
    assert.ok(auto.includes(prop), prop);
  assert.ok(auto.includes("getBoundingClientRect().width"),
    "border-box mirror width");
  assert.ok(auto.includes("width < 40"),
    "narrow/hidden pane never pins phantom height");
  assert.ok(auto.includes("ResizeObserver"),
    "split-pane resize re-fits");
  assert.ok(auto.includes("quantiseComposerHeight"));
});

test("diff preview collapses at 15 lines, caret never scroll-reset multi-line", () => {
  const diff = read("src/pages/chat/DiffView.tsx");
  assert.ok(diff.includes("const COLLAPSE_AT = 15;"), "15-line preview");
  assert.ok(diff.includes("Show all"), "expand affordance");
  const auto = read("src/pages/chat/autosize.ts");
  assert.ok(auto.includes("Math.ceil"), "fractional line box rounds up");
  assert.ok(auto.includes("oneLine && el.scrollTop !== 0"),
    "scroll reset only for one-line content");
  assert.ok(auto.includes("el.style.overflowY !== overflow"),
    "overflow touched only on change");
});
