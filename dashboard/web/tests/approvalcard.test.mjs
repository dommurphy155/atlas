// Approval cards: long commands capped+scrollable with hint/expand/copy,
// scope line for remembered rules, remembered decision label.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";

const card = readFileSync(
  join(process.cwd(), "src/pages/chat/ApprovalCard.tsx"), "utf8");
const css = readFileSync(
  join(process.cwd(), "src/styles/chat.css"), "utf8");
const room = readFileSync(
  join(process.cwd(), "src/pages/chat/room/RoomWorkspace.tsx"), "utf8");
const perms = readFileSync(
  join(process.cwd(), "src/pages/chat/permissions.tsx"), "utf8");

test("long detail: capped scroll box, hint, expand, copy", () => {
  assert.match(card, /Scroll to see full command · \{lines\} lines/);
  assert.match(card, /approval-detail expanded|expanded \? "expanded"/);
  assert.match(card, /Copy full command/);
  assert.match(card, /aria-expanded=\{expanded\}/);
  assert.match(css, /\.approval-detail \{[^}]*max-height: 132px/);
  assert.match(css, /\.approval-detail\.expanded \{ max-height: min\(50vh/);
  assert.match(css, /@media \(max-width: 560px\) \{\s*\.approval-detail \{ max-height: 96px/);
  assert.match(css, /overflow-y: auto/);
});

test("room card reuses capped detail", () => {
  assert.match(room, /import \{ ApprovalDetail \} from "\.\.\/ApprovalCard"/);
  assert.match(room, /<ApprovalDetail/);
});

test("remembered scope + decision label", () => {
  assert.match(card, /approval-scope/);
  assert.match(card, /remembered: "Allowed by remembered rule"/);
  assert.match(card, /scope: String\(meta\.scope/);
});

test("classifier warning conditional on Anthropic routing", () => {
  assert.match(perms, /claude_classifier_available/);
  assert.match(perms, /classifierAvailable\s*\n?\s*\? ""/);
  assert.match(perms, /needs real Anthropic routing/);
});
