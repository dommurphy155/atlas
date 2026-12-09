"""Browser regression checks for the chat fixes (run against a SANDBOX instance).

Usage:
  python3 browser_regressions.py [base_url] [cookies_json]

Defaults: BASE_URL=http://127.0.0.1:18081, cookies
/tmp/atlas-revamp/iso-cookies.json (legacy sandbox fixture). All three are
env-overridable: BASE_URL, COOKIES_PATH, CHROME_PATH. --no-sandbox is only
passed when ATLAS_PLAYWRIGHT_NO_SANDBOX=1 (containers without a sandbox).
Requires a sandbox with seeded claude/codex/hermes sessions incl. ~46 codex
sessions for paging. Exits non-zero on any FAIL.

Covers:
- agent isolation under rapid switching (no cross-agent rows)
- pagination beyond first batch + survival across the 10s poll
- touch scrolling via CDP (both directions, mid + at-bottom)
- no "Invalid Date" anywhere (ISO history payloads)
"""
import json
import os
import sys
import time

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("BASE_URL", "http://127.0.0.1:18081")
COOKIES_PATH = sys.argv[2] if len(sys.argv) > 2 else os.environ.get(
    "COOKIES_PATH", "/tmp/atlas-revamp/iso-cookies.json")
# No hardcoded Chromium build: default to Playwright's own bundled browser
# (``python -m playwright install chromium``); CHROME_PATH overrides.
CHROME = os.environ.get("CHROME_PATH") or None
raw = json.load(open(COOKIES_PATH))
cookies = [
    {"name": k, "value": v, "domain": "127.0.0.1", "path": "/",
     "httpOnly": k == "atlas_session", "sameSite": "Strict"}
    for k, v in raw.items()
]
fails = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f" :: {detail}" if detail else ""))
    if not cond:
        fails.append(name)


def rows(pg):
    return pg.evaluate("""() => Array.from(document.querySelectorAll('button.chat-session-main'))
      .map(e => e.innerText.split('\\n')[0].slice(0,44))""")


def swipe(pg, x, y_from, y_to):
    cdp = pg.context.new_cdp_session(pg)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchStart",
             "touchPoints": [{"x": x, "y": y_from, "id": 1}]})
    for i in range(1, 16):
        y = y_from + (y_to - y_from) * i / 15
        cdp.send("Input.dispatchTouchEvent", {"type": "touchMove",
                 "touchPoints": [{"x": x, "y": y, "id": 1}]})
        time.sleep(0.04)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    cdp.detach()


with sync_playwright() as p:
    launch_kwargs = {}
    if CHROME:
        launch_kwargs["executable_path"] = CHROME
    if os.environ.get("ATLAS_PLAYWRIGHT_NO_SANDBOX") == "1":
        launch_kwargs["args"] = ["--no-sandbox"]
    b = p.chromium.launch(**launch_kwargs)
    ctx = b.new_context(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
    ctx.add_cookies(cookies)
    pg = ctx.new_page()
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)[:150]))
    pg.goto(BASE + "/", wait_until="domcontentloaded", timeout=30000)
    pg.evaluate("() => { localStorage.removeItem('atlas.chat.v1'); localStorage.removeItem('atlas.workspace.v1'); }")
    pg.reload(wait_until="domcontentloaded", timeout=30000)
    pg.wait_for_timeout(900)
    pg.locator(".topbar button.mobile-menu").click(timeout=8000)
    pg.wait_for_timeout(600)
    pg.locator(".sidebar >> text=Chat").first.click(timeout=5000)
    pg.wait_for_timeout(2200)

    # isolation under rapid switching
    for agent in ["Codex", "Hermes", "Claude", "Codex", "Claude"]:
        pg.locator(f".chat-agent-chip:has-text('{agent}')").first.click(timeout=5000)
        pg.wait_for_timeout(250)
    pg.wait_for_timeout(3000)
    r = rows(pg)
    check("rapid switch ends on Claude only", not any("codex" in x.lower() or "bulk" in x.lower() for x in r),
          str(r[:3]))

    # paging + poll survival (settle first: the storm's last load must land)
    pg.wait_for_timeout(1500)
    pg.locator(".chat-agent-chip:has-text('Codex')").first.click(timeout=5000)
    pg.wait_for_timeout(2600)
    n1 = len(rows(pg))
    for _ in range(3):
        pg.evaluate("() => { const el=document.querySelector('.chat-sessions-list'); if(el) el.scrollTop = el.scrollHeight; }")
        pg.wait_for_timeout(1200)
    n2 = len(rows(pg))
    check("paging appends beyond first batch", n1 <= 21 and n2 > n1, f"{n1} -> {n2}")
    # Deliberately wait across a quiet-reload window: rows must not shrink
    # (the pre-WS regression replaced 46 loaded rows with page 1).
    pg.wait_for_timeout(11500)
    n3 = len(rows(pg))
    check("rows survive quiet poll (no shrink)", n3 >= n2, f"{n2} -> {n3}")
    bodybad = pg.evaluate("() => document.body.innerText.includes('Invalid Date')")
    check("no Invalid Date anywhere", not bodybad)

    # touch scroll both directions on a long session
    pg.locator(".chat-agent-chip:has-text('Claude')").first.click(timeout=5000)
    pg.wait_for_timeout(2200)
    try:
        pg.locator("button.chat-session-main:has-text('question number 0')").first.click(timeout=6000)
    except Exception:
        pg.locator("button.chat-session-main").first.click(timeout=6000)
    pg.wait_for_selector(".chat-msg", timeout=15000)
    pg.wait_for_timeout(1200)
    def top():
        return pg.evaluate("() => Math.round(document.querySelector('.chat-messages')?.scrollTop || 0)")
    # Wait for the bottom anchor to settle, then swipe from inside the box.
    for _ in range(10):
        a = top()
        pg.wait_for_timeout(400)
        if top() == a:
            break
    box = pg.locator(".chat-messages").bounding_box()
    if box and box["height"] >= 120:
        cx = box["x"] + box["width"] / 2
        y0 = box["y"] + box["height"] * 0.35
        y1 = box["y"] + box["height"] * 0.65
        start = top()
        swipe(pg, cx, y0, y1)  # finger down -> toward older
        pg.wait_for_timeout(1300)
        check("touch swipe toward older scrolls", top() < start, f"{start} -> {top()}")
        mid = top()
        swipe(pg, cx, y1, y0)  # finger up -> toward newer
        pg.wait_for_timeout(1300)
        check("touch swipe toward newer scrolls", top() > mid, f"{mid} -> {top()}")
    else:
        check("touch swipe toward older scrolls", False, f"box={box}")
    check("no pageerrors", errs == [], str(errs[:2]))
    ctx.close()
    b.close()

print("FAILS:", fails if fails else "none")
sys.exit(1 if fails else 0)
