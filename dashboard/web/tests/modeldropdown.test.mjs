// Model dropdown contract (Dominic, 2026-12-30): top model is a
// dropdown, providers are dropdowns inside it, free first and paid
// last, 5 models visible per provider with internal scroll.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";

const read = (rel) => readFileSync(join(process.cwd(), rel), "utf8");
const dropdown = read("src/components/ModelDropdown.tsx");
const shellCss = read("src/styles/shell.css");
const overview = read("src/components/OverviewSwitcher.tsx");
const brainPill = read("src/pages/chat/atlas/BrainPill.tsx");

test("tiers are free first, paid last", () => {
  const tiers = [...dropdown.matchAll(/\["(free|no_api_key|local|paid)",/g)]
    .map((m) => m[1]);
  assert.deepEqual(tiers.slice(0, 4),
    ["free", "no_api_key", "local", "paid"]);
  assert.match(dropdown, /PAID — billed to your account/);
});

test("each provider is an expandable dropdown with 5 visible models", () => {
  assert.match(dropdown, /aria-expanded=\{isOpen\}/);
  assert.match(dropdown, /model-dropdown-model-scroll/);
  assert.match(shellCss,
    /\.model-dropdown-model-scroll \{[^}]*max-height:calc\(5 \* 54px/);
  assert.match(shellCss,
    /\.model-dropdown-model-scroll \{[^}]*overflow-y:auto/);
  assert.match(dropdown, /scroll for more/);
});

test("no-key and paid states are explicit, logos never recoloured", () => {
  assert.match(dropdown, /no key/);
  assert.match(dropdown, /No API key configured/);
  assert.match(dropdown, /ProviderLogo/);
  assert.match(shellCss, /\.mdl-logo svg[^{]*\{ filter:none !important/);
});

test("top pill and brain pill both use the shared dropdown", () => {
  assert.match(overview, /<ModelDropdown/);
  assert.match(overview, /api\.switchModel\(prov, mod, ""\)/);
  assert.match(brainPill, /<ModelDropdown/);
  assert.match(brainPill, /autoOption/);
  // Voice-lane pin is checked with the router before pinning.
  assert.match(brainPill, /api\.atlasBrain\(lane, next\)/);
  assert.match(brainPill, /Can't pin that for/);
  assert.match(brainPill, /check\.provider !== provider/);
});

test("keyboard: Escape closes, arrows move, search is labelled", () => {
  assert.match(dropdown, /e\.key === "Escape"/);
  assert.match(dropdown, /ArrowDown/);
  assert.match(dropdown, /aria-label="Search providers and models"/);
  assert.match(dropdown, /aria-haspopup="true"/);
});
