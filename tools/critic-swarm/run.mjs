// Atlas dashboard critic swarm — deterministic checks, 10 isolated personas.
// Inspired by pierridotite/web-agent-testers (MIT): persona + own browser
// context + screenshot evidence + path compiled to a Playwright regression.
// Difference: checks are scripted (zero model usage); persona critique is
// offloaded separately to a free model. Usage: node run.mjs [baseUrl]
import puppeteer from "puppeteer-core";
import fs from "fs";
import path from "path";
import { fileURLToPath } from "url";

const here = path.dirname(fileURLToPath(import.meta.url));
const BASE = process.argv[2] || "http://127.0.0.1:8080";
const OUT = process.env.SWARM_OUT || path.join(process.env.HOME, "workspace/your_files/atlas-critic-swarm");
const personas = JSON.parse(fs.readFileSync(path.join(here, "personas.json"), "utf8"));
fs.mkdirSync(path.join(OUT, "screenshots"), { recursive: true });

const exeDir = fs.readdirSync(`${process.env.HOME}/.cache/puppeteer/chrome-headless-shell`)[0];
const executablePath = `${process.env.HOME}/.cache/puppeteer/chrome-headless-shell/${exeDir}/chrome-headless-shell-linux64/chrome-headless-shell`;
const browser = await puppeteer.launch({ executablePath, args: ["--no-sandbox", "--disable-gpu"] });

const results = [];
let sharedCookies = null;
for (const p of personas) {
  const ctx = await browser.createBrowserContext();
  const page = await ctx.newPage();
  const errors = [];
  page.on("console", m => { if (m.type() === "error") errors.push(m.text().slice(0, 200)); });
  page.on("pageerror", e => errors.push(String(e).slice(0, 200)));
  await page.setViewport({ width: p.viewport[0], height: p.viewport[1], isMobile: p.viewport[0] < 500, hasTouch: p.viewport[0] < 1100 });
  await page.goto(BASE + "/", { waitUntil: "networkidle2", timeout: 30000 }).catch(() => {});
  let login = 200;
  if (sharedCookies) { await page.setCookie(...sharedCookies); }
  else {
    login = await page.evaluate(async () => {
      const r = await fetch("/api/auth/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ password: "Atlas-VM-Preview-123!" }) });
      return r.status;
    }).catch(() => 0);
    sharedCookies = await page.cookies();
    console.log("cookies", sharedCookies.map(c=>c.name+":"+c.secure+":"+c.sameSite));
  }
  await page.reload({ waitUntil: "networkidle2" }).catch(() => {});
  await page.goto(`${BASE}/#/${p.route}`, { waitUntil: "networkidle2", timeout: 30000 }).catch(() => {});
  await new Promise(r => setTimeout(r, 2500));
  const checks = await page.evaluate(() => {
    const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.visibility !== "hidden" && s.display !== "none"; };
    const controls = [...document.querySelectorAll("button,a,[role=button],input,select,textarea")].filter(vis);
    const small = controls.filter(el => { const r = el.getBoundingClientRect(); return r.width < 24 || r.height < 24; });
    const unnamed = controls.filter(el => !(el.getAttribute("aria-label") || el.textContent.trim() || el.getAttribute("title") || el.placeholder));
    const text = document.body.innerText || "";
    return {
      overflowX: document.documentElement.scrollWidth > innerWidth + 1,
      controls: controls.length,
      smallTargets: small.length,
      unnamedControls: unnamed.length,
      hasNewChat: /new chat|new conversation|\+/i.test(text),
      headings: [...document.querySelectorAll("h1,h2")].filter(vis).map(h => h.textContent.trim()).slice(0, 5),
      bodyChars: text.length,
      tinyText: [...document.querySelectorAll("body *")].filter(el => vis(el) && el.children.length === 0 && el.textContent.trim() && parseFloat(getComputedStyle(el).fontSize) < 11).length,
    };
  });
  const shot = path.join(OUT, "screenshots", `${p.id}.png`);
  await page.screenshot({ path: shot });
  results.push({ persona: p, login, checks, consoleErrors: [...new Set(errors)].slice(0, 5), screenshot: shot });
  console.log(p.id, "login", login, JSON.stringify(checks), "errors", errors.length);
  await ctx.close();
}
await browser.close();
fs.writeFileSync(path.join(OUT, "results.json"), JSON.stringify(results, null, 2));
console.log("wrote", path.join(OUT, "results.json"));
