# Atlas Revamp — Progress Log (FINAL)

Last updated: 2026-12-09 — loop complete (Gate 4 met; see 00-quality-gates.md).

## Current objective
COMPLETE + DEPLOYED. Revamp committed on `main` (7d25330) plus follow-up fixes
through 916a4b2; production `atlas-dashboard.service` restarted onto the new
builds (verified live). Post-loop user-reported fixes also shipped: ISO
"Invalid Date" (discovery epoch normalization + defensive dates.ts), chat
scroll height-chain + touch scrolling (block scroller, no scrollbar-gutter),
portrait landscape-pattern layout, paged sessions with poll-proof merging,
agent isolation (store owner+agent predicates), sidebar width lock.
Final test state: pytest 523 passed; node --test dates 4/4; browser
regressions 7/7 (dashboard/web/tests/).

## Completed work (summary)
- Audit swarm (5 auditors, 53 findings) → 00-index backlog → fix cycles → 4 evaluator passes.
- Complaints A–F all root-caused and fixed (terminal 4-layer failure incl. Sampler
  `Thread._stop` shadowing + resize feedback loop + height blowout; Codex env_key
  dummy supply + preflight; split rebuilt chat-only; timestamps unified in lib/dates;
  palette glare + nav consolidation; warm-graphite design system).
- Backend hardening: per-route rate buckets, streamed body-cap true-abort (413),
  lifespan migration, settings allowlist+single-reauth, TOTP fail-closed gate,
  stable ownership keys, sequenced hub control frames, atomic terminal subscribe.
- Frontend: visited-panes nav (tabs/global-split removed), hash page sync, palette
  actions, lazy Chat chunk (main 580KB→235KB), mobile adaptations per evaluator passes.
- CLI: stdout hygiene (quiet proxy.config import), errors→stderr, dashboard logs
  wiring, working fuzzy match, safe change-port via ports_cli helpers.
- Tests: pytest 523 passed / 0 failed; node dates.test.mjs 4/4; browser_regressions.py 7/7.

## Evaluator history
- Pass 1–2: FAIL (confirmed highs) → fixed.
- Pass 3: PASS/PASS/FAIL → split-guard + mobile-table highs fixed.
- Pass 4: PASS×3 → fonts/stat highs fixed.
- Pass 5–6: fixes applied (hub race, Ctrl+K, z-scale, Codex visibility, chunked 413).
- Pass 7 (final): PASS×3 (scores 2–4); 1 confirmed high (forgeable ownership key
  from Argon2 prefix) fixed + suite re-verified green.

## Outstanding issues (honest list)
1. No live Codex turn exercised (paid-call boundary) — structure/unit verified.
2. Originality 2–3: competent instrument, familiar grammar.
3. Chat.tsx/app.css over the 800-line ceiling — future split recommended.
4. System font stack shipped (webfont install permission-gated); tokens honest about it.
5. Framework deps still `>=` ranges (crypto four pinned exactly).

## Test results (final)
- pytest: 523 passed, 0 failed. (Earlier in-loop count of 521 superseded;
  the two added tests are at HEAD a8010d1 — see 00-quality-gates.md.)
- Browser (sandbox :18080): all interactions pass incl. terminal switch-back
  scrollback (clean-state), split picker/divider, palette actions, mobile drawer.
- Sweep: 0 pageerrors, 0 console errors, 11 pages × 6 viewports (final-* shots).

## Failed approaches (recorded for future sessions)
- Hooks effect after early returns → React #310 blank app (caught by sweep).
- Hub terminal detection by ring existence → broke empty-session snapshots; replaced
  with router-supplied `is_terminal`.
- `resp.headers.raw =` assignment → AttributeError 500; use delete-then-set + uvicorn
  `server_header=False`.
- Ownership keyed to per-login cookie digest → orphaned sessions; then to
  `hash[:16]` prefix → publicly forgeable; final: SHA-256(full hash) HMAC key.
- Test-module purging polluted later tests; regression tests now restore sys.modules.

## Active agent assignments
None. Loop stopped at Gate 4; post-loop user-reported fixes shipped after.

## Exact next steps (post-ship follow-ups)
1. Split Chat.tsx/app.css (over size ceiling); prune orphan CSS classes.
2. Pin framework deps; consider self-hosted fonts (permission-gated in-session).
3. Run one real dashboard→Codex turn against the live config to close limitation 1.
