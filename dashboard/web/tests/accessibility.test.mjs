// Desktop accessibility/keyboard pass: valid ARIA semantics (axe
// critical/serious findings), approval announcement + focus shortcut,
// menu Tab-close, visible focus for outline-suppressing inputs.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";

const read = (p) => readFileSync(join(process.cwd(), p), "utf8");
const composer = read("src/pages/chat/Composer.tsx");
const tabbar = read("src/pages/chat/TabBar.tsx");
const sessions = read("src/pages/chat/SessionSidebar.tsx");
const topbar = read("src/components/TopBar.tsx");
const card = read("src/pages/chat/ApprovalCard.tsx");
const room = read("src/pages/chat/room/RoomWorkspace.tsx");
const chat = read("src/pages/chat/Chat.tsx");
const glass = read("src/pages/chat/GlassMenu.tsx");
const menu = read("src/pages/chat/Menu.tsx");
const tokens = read("src/styles/tokens.css");
const rules = read("src/pages/ApprovalRules.tsx");

test("composer textarea carries no invalid combobox role", () => {
  assert.doesNotMatch(composer, /role="combobox"/);
  assert.match(composer, /aria-label="Slash commands\. Arrow keys move/);
});

test("chat tabs and session list use valid group semantics", () => {
  assert.doesNotMatch(tabbar, /role="tablist"|role="tab"/);
  assert.match(tabbar, /role="group" aria-label="Open chats and terminals/);
  assert.match(tabbar, /aria-current=\{isActive/);
  assert.doesNotMatch(sessions, /role="listbox"/);
  assert.match(sessions, /role="group" aria-label="Chats\. Arrow keys move/);
  assert.match(sessions, /className="sr-only">, \{statusLabel\(s\.status\)\}/);
});

test("palette trigger accessible name contains visible text", () => {
  assert.doesNotMatch(topbar, /aria-label="Search pages/);
  assert.match(topbar, /<kbd>Ctrl K<\/kbd>/);
});

test("approval cards announce without stealing focus, shortcut jumps to them", () => {
  // Pending cards announce assertively; resolved cards vanish
  // immediately (render null) instead of lingering as polite cards.
  assert.match(card, /aria-live="assertive"/);
  assert.match(card, /if \(approval\.decision \|\| expired\) return null;/);
  assert.match(card, /data-approval-pending/);
  assert.match(card, /approval-countdown" aria-hidden="true"/);
  assert.match(room, /data-approval-pending="true"/);
  assert.match(chat, /e\.shiftKey && \(e\.key === "A"/);
  assert.match(chat, /data-approval-pending="true"/);
});

test("menus close on Tab and support Home/End", () => {
  for (const src of [glass, menu]) {
    assert.match(src, /e\.key === "Tab"/);
    assert.match(src, /tabbedAway/);
  }
  assert.match(glass, /"Home","End"/);
});

test("visible focus and reduced motion", () => {
  assert.match(tokens, /\.sr-only \{/);
  assert.match(tokens, /\.chat-session-search:focus-visible/);
  assert.match(tokens, /\.chat-composer-box:focus-within/);
  assert.match(tokens, /prefers-reduced-motion: reduce/);
});

test("remembered rules revoke is specifically labelled", () => {
  assert.match(rules, /aria-label=\{`Revoke rule allowing/);
  assert.match(rules, /<span className="sr-only">Actions<\/span>/);
  assert.match(rules, /role="alert"/);
});
