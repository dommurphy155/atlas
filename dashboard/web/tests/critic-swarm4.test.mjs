// Critic swarm4 top findings regression pins (source-level).
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
const web = join(dirname(fileURLToPath(import.meta.url)), "..");
const read = (p) => readFileSync(join(web, p), "utf8");

test("phone chat single-column, no dead rail, keyboard composer", () => {
  const css = read("src/styles/chat-responsive.css");
  assert.ok(css.includes("@media (max-width: 700px)"));
  assert.ok(css.includes(".chat-sessions.collapsed { display:none !important; }"));
  assert.ok(css.includes("grid-template-columns: minmax(0,1fr) !important"));
  assert.ok(css.includes("max-height: 560px"), "keyboard-height chrome yields");
  const chat = read("src/pages/chat/Chat.tsx");
  assert.ok(chat.includes("chat-sessions-fab"), "sessions toggle in header");
  assert.ok(chat.includes("window.innerWidth <= 700"));
});
test("chat API failure is not no-agents; login stale + eviction", () => {
  assert.ok(read("src/pages/chat/PaneView.tsx").includes("doesn’t mean no agents are installed"));
  assert.ok(read("src/pages/chat/Chat.tsx").includes("setAgentsError(errorMessage(e))"));
  const login = read("src/pages/Login.tsx");
  assert.ok(login.includes("atlas.sessionEnded"));
  assert.ok(login.includes('if (err && lockedFor <= 0) setErr("")'), "stale banner clears on edit");
  assert.ok(read("src/lib/api.ts").includes('sessionStorage.setItem("atlas.sessionEnded"'));
});
test("board Escape, terminal focus, roving, picker arrows, one-menu", () => {
  assert.ok(read("src/pages/chat/room/RoomWorkspace.tsx").includes('e.key === "Escape" && !mentionOpen'));
  assert.ok(read("src/pages/chat/TerminalPane.tsx").includes("atlas:focus-terminal"));
  assert.ok(read("src/components/Sidebar.tsx").includes("navFocus"));
  assert.ok(read("src/pages/chat/AgentPicker.tsx").includes("tabIndex={active === a.name ? 0 : -1}"));
  assert.ok(read("src/pages/chat/ModelPicker.tsx").includes('e.key === "ArrowDown"'));
  assert.ok(read("src/components/ui.tsx").includes('aria-label="Close dialog"'));
  const conv = read("src/pages/chat/Conversation.tsx");
  assert.ok(conv.includes("chat-overflow-toggle"));
  assert.ok(conv.includes("aria-expanded={moreMenu}"));
  assert.ok(conv.includes("onClick={() => setMoreMenu((v) => !v)}"));
});
test("room folder/draft/proxy truth, typed path", () => {
  const room = read("src/pages/chat/room/RoomWorkspace.tsx");
  assert.ok(room.includes("atlas.room.draft."));
  assert.ok(room.includes("cwd={activeId ? room?.cwd"));
  assert.ok(room.includes("room-proxy-note"));
  const fp = read("src/pages/chat/FolderPicker.tsx");
  assert.ok(fp.includes("Use typed path"));
  assert.ok(fp.includes("default ·"));
});
test("overview/logs/keypool/bell dedupe and grouping", () => {
  const ov = read("src/pages/Overview.tsx");
  assert.ok(!ov.includes("unknown — proxy down"));
  assert.ok(ov.includes("acc[key].count += 1"), "latest errors grouped");
  assert.ok(read("src/pages/Logs.tsx").includes("last written"));
  const kp = read("src/pages/Keypool.tsx");
  assert.ok(kp.includes("Health filters unavailable"), "health filters explain proxy-down state");
  assert.ok(kp.includes("pool #"));
  const bell = read("src/pages/chat/NotificationCentre.tsx");
  assert.ok(bell.includes("Needs attention"));
  assert.ok(bell.includes('aria-label="Close notifications"'));
});
test("security/git/config/models", () => {
  const sec = read("src/pages/Security.tsx");
  assert.ok(sec.includes("!chainUnconfigured"));
  assert.ok(sec.includes("sec-confirm-password"));
  assert.ok(read("src/pages/Git.tsx").includes("runtime data / secrets"));
  const cfg = read("src/pages/Config.tsx");
  assert.ok(cfg.includes("Port must be 1–65535"));
  assert.ok(!cfg.includes('label="Password to apply"'), "no password re-entry");
  assert.ok(read("src/pages/Models.tsx").includes("not a benchmark winner"));
});
