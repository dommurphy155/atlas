# Atlas Revamp — Quality Gates

## Gate 0 — Audit integrity ✅
- [x] 5 auditors filed evidence-backed reports (01–05), audit-only, sandbox-only.
- [x] No application files modified during audit phase.
- [x] No credentials in any report (structure/presence only for Codex config).

## Gate 1 — Complaints A–F root-caused ✅
- [x] A: terminal flow traced end-to-end (button→API→PTY→hub→WS→xterm→cleanup). Four compounding causes found.
- [x] B: Codex `env_key` provider vs installer's auth.json shape; service-env divergence; dummy-key supply implemented.
- [x] C: two incompatible split systems; rebuilt as one chat-only split (picker, divider, guard, persistence).
- [x] D: timestamps existed in API, hidden in UI; unified `lib/dates` + `<time dateTime>` everywhere.
- [x] E: palette glare measured (~1.9:1 UA-white rows); button reset; nav consolidated (tabs/global-split removed).
- [x] F: warm lifted graphite ramp adopted with measured contrast; design rationale in tokens.css + 02 report.

## Gate 2 — Fixes verified ✅
- [x] `tsc -b` clean; `vite build` clean (main JS 235KB gz 70KB, Chat lazy 348KB gz 93KB).
- [x] Python suite: **523 passed, 0 failed** (revamp regressions incl. true-chunked 413 hermetic under service env, per-owner terminal cap, settings allowlist, consecutive-only dedupe, Codex env shapes, TOTP fail-closed, ISO history epoch seconds, store owner+agent filter). Frontend: `node --test tests/dates.test.mjs` 4/4; `tests/browser_regressions.py` 7/7 (isolation storm, paging+poll survival, touch both directions, no Invalid Date).
- [x] Browser: 11 pages × 6 viewports, 0 pageerrors, 0 console errors; interactions all-pass (terminal open/echo/multi/close, switch-back scrollback, split picker/divider/kbd, palette+actions, mobile drawer+Escape, keypool pager immediacy, config preview).
- [x] Codex: config-structure-verified dummy injection for env_key providers; auth_source preflight in API + picker UI. (Live Codex *turn* not exercised — would spend real provider calls; documented limitation.)
- [x] Mutations tested on sandbox only.

## Gate 3 — Independent evaluation ✅
- [x] Passes 1–2 (after audit fixes): FAIL/FAIL with confirmed highs → fixed.
- [x] Pass 3: PASS/PASS/FAIL → confirmed highs (split guard corruption, mobile tables) fixed.
- [x] Pass 4: PASS/PASS/PASS (design conditional) → 2 confirmed highs (fonts honesty, stat truncation) fixed.
- [x] Pass 5–6: fixes applied (z-scale, terminal replay race, Ctrl+K, Codex visibility, chunked 413, TOTP gate, body-cap, dead CSS).
- [x] Pass 7 (final): **PASS ×3** (scores 2–4; functionality/security up to 4). One confirmed high from adversarial verification — forgeable ownership key (`password_hash[:16]` = public Argon2 prefix) — fixed (SHA-256 of full hash) and suite re-run green.
- [x] No agent approved its own work; every critical/high was adversarially re-verified.

## Gate 4 — Done criteria ✅ (with stated limitations)
- [x] Every original complaint investigated; all fixed except the documented Codex live-turn limitation.
- [x] Terminal workflow works repeatedly (create/echo/multi/switch-back scrollback/close/reload-restore).
- [x] Codex launches via supported auth shape (env_key dummy / auth.json preserved); picker shows truthful auth source.
- [x] Split usable (picker, divider drag+keyboard, dup guard, persistence, phone stacking).
- [x] Sessions show correct local timestamps (`<time dateTime>`, one dialect).
- [x] Quick-tab/palette readable; nav is one model (sidebar + labelled palette trigger + hash sync).
- [x] Colour system coherent (warm graphite, measured contrast ≥4.5:1 text roles).
- [x] Icons consistent (1.5 stroke; agent marks monochrome, Codex distinct).
- [x] Every page visually inspected at 6 viewports (final-* shots; screenshots are local-only evidence under `shots/`, gitignored — this file is the durable record).
- [x] Accessibility audited (labels, focus, targets, aria, reduced motion) each pass.
- [x] Performance measured (bundle split, gzip+immutable, poll gating, shared HTTP client, 60s update cache).
- [x] Backend/frontend integration tested live on sandbox.
- [x] Regression suites green (pytest 523; node 4/4; browser 7/7).
- [x] Independent evaluators retested; final pass all-PASS, no new confirmed critical/high after the ownership-key fix.
- [x] Reports/progress accurate (this file + 00-progress.md are tracked; 00-index.md / 01–05 reports are local working evidence).
- [x] Post-loop user fixes verified live + deployed: ISO Invalid Date, touch scrolling, portrait layout, agent isolation, poll-proof paging, sidebar stability (commits cf0301e..916a4b2).

### Honest remaining limitations (not hidden)
1. No real Codex turn was executed through the dashboard (would spend provider calls against live config); the fix is unit- and structure-verified.
2. Originality scored 2–3/3 by evaluators: the result is a competent, coherent instrument in a familiar admin grammar — distinctive palette/copy, not a novel form.
3. `Chat.tsx` (~1.3k lines) and `app.css` (~2.9k lines) still exceed the 800-line soft ceiling; splitting them is recommended future work, flagged by every evaluator pass.
4. Typography ships the OS system stack (webfont install was permission-gated in-session); tokens no longer claim otherwise.
5. Framework dependencies remain range-pinned (`>=`) except the four crypto-critical pins.
