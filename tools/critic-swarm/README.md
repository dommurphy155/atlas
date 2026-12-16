# Atlas dashboard critic swarm

10 critic personas, each isolated browser context + viewport, deterministic
checks (overflow, target size, unnamed controls, tiny text, console errors),
screenshot evidence. Inspired by pierridotite/web-agent-testers (MIT) —
persona/own-browser/screenshot/Playwright-path concepts, reimplemented
scripted so the run itself burns zero model usage. Persona critique is
offloaded to a free model (NVIDIA qwen/qwen4-35b-a3b via Atlas) separately.

Run: `node run.mjs [baseUrl]` → results.json + screenshots in
`~/workspace/your_files/atlas-critic-swarm/` (SWARM_OUT to override).
Login is done once and the session cookie shared — dashboard rate-limits
login to 5/min, so per-persona login would 429 (found live).

Regression: `BASE_URL=... ATLAS_DASH_PASSWORD=... npx playwright test tests`
