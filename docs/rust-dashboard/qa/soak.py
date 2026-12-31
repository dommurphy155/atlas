#!/usr/bin/env python3
"""Lane E QA soak: Playwright iPad/phone against the Rust dashboard daemon.

Seeds a fresh temp data dir with the contract harness (synthetic admin,
dead proxy port, pinned HOME/XDG), launches the Rust binary on an
alternate loopback port serving the exact built web dist, then:

  1. UI login + page tour + screenshots at iPad and phone sizes
     (overflow, "Invalid Date", pageerror and failed-request checks)
  2. optional read-only bench via ../bench.py (authenticated routes too)
  3. soak loop: cycle pages / reload Chat for --soak-seconds, sampling
     server RSS and load average, watching for errors or wedges
  4. JSON report + contact-sheet.html in --out

Live/main are never touched: ports 8080/8788 are refused, all state
lives in the seed dir, and the server is killed on exit.

Run from repo root with the repo venv (dashboard imports for seeding)
and Playwright installed:

  .venv/bin/python docs/rust-dashboard/qa/soak.py \
      --rust-bin rust/target/release/atlas-dashboard \
      --dist dashboard/web/dist --out /tmp/atlas-qa-rust \
      --soak-seconds 240 --bench

Env: CHROME_PATH overrides the browser binary;
ATLAS_PLAYWRIGHT_NO_SANDBOX=1 passes --no-sandbox (root/containers).
"""
from __future__ import annotations

import argparse
import http.cookiejar
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
LIVE_PORTS = {8080, 8788}

DEVICES = {
    "ipad": {"viewport": {"width": 1180, "height": 820},
             "has_touch": True, "is_mobile": False, "device_scale_factor": 2},
    "ipad-portrait": {"viewport": {"width": 820, "height": 1180},
                      "has_touch": True, "is_mobile": False, "device_scale_factor": 2},
    "phone": {"viewport": {"width": 390, "height": 844},
              "has_touch": True, "is_mobile": True, "device_scale_factor": 3},
}
# Sidebar labels (dashboard/web/src/components/Sidebar.tsx).
TOUR = ["Overview", "Chat", "Models", "Appearance", "Live Requests", "Docs"]
# Sidebar destination toggle that must expand before the leaf is clickable.
TOUR_PARENT = {"Models": "Providers & models", "Appearance": "Settings",
               "Live Requests": "Monitoring"}


def load_harness():
    spec = importlib.util.spec_from_file_location(
        "contract_harness", REPO / "docs/rust-dashboard/contract/harness.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def rss_kib(pid: int) -> int | None:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except OSError:
        return None
    return None


def loadavg() -> list[float]:
    return [round(x, 2) for x in os.getloadavg()]


def wait_health(base: str, proc: subprocess.Popen, timeout: float = 30) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(base + "/api/health", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.4)
    return False


def api_cookie(base: str, user: str, password: str) -> str:
    """Login over HTTP, return a Cookie header value for bench.py.
    The value is only ever passed via env, never printed or recorded."""
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    req = urllib.request.Request(
        base + "/api/auth/login",
        data=json.dumps({"username": user, "password": password}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with opener.open(req, timeout=10) as r:
        r.read()
    return "; ".join(f"{c.name}={c.value}" for c in jar)


class Qa:
    def __init__(self, out: Path):
        self.out = out
        self.checks: list[dict] = []
        self.shots: list[str] = []
        self.nav_ms: list[dict] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail[:300]})
        print(("PASS " if ok else "FAIL ") + name + (f" :: {detail[:160]}" if detail else ""))
        return ok

    def shot(self, page, name: str) -> None:
        path = self.out / f"{name}.png"
        for attempt in (1, 2):
            try:
                page.screenshot(path=str(path), timeout=60000,
                                animations="disabled")
                self.shots.append(path.name)
                return
            except Exception as exc:
                if attempt == 2:
                    self.check(f"screenshot {name}", False, str(exc)[:160])


def login_ui(qa: Qa, page, base: str, user: str, password: str, device: str) -> bool:
    page.goto(base + "/", wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(1200)
    qa.shot(page, f"{device}-00-login")
    page.locator('input[type="text"]').first.fill(user)
    page.locator('input[type="password"]').first.fill(password)
    page.locator('button[type="submit"]').first.click()
    try:
        page.wait_for_selector("text=Overview", timeout=15000)
    except Exception:
        pass
    page.wait_for_timeout(1800)
    body = page.evaluate("() => document.body.innerText.slice(0, 400)")
    return qa.check(f"{device} UI login lands in app",
                    "Sign in" not in body or "Overview" in body, body.replace("\n", " ")[:120])


def page_checks(qa: Qa, page, device: str, label: str, errors: list, failed: list) -> None:
    slug = label.lower().replace(" ", "-")
    qa.shot(page, f"{device}-{slug}")
    info = page.evaluate("""() => ({
        text: document.body.innerText.slice(0, 200),
        invalidDate: document.body.innerText.includes('Invalid Date'),
        overflow: document.documentElement.scrollWidth - window.innerWidth,
        title: document.title })""")
    qa.check(f"{device} {label} renders", len(info["text"].strip()) > 20,
             info["text"].replace("\n", " ")[:100])
    qa.check(f"{device} {label} no Invalid Date", not info["invalidDate"])
    qa.check(f"{device} {label} no horizontal overflow", info["overflow"] <= 1,
             f"overflow={info['overflow']}px title={info['title']}")


def open_sidebar(page) -> None:
    """Portrait widths hide the sidebar behind the topbar menu button."""
    box = page.locator(".sidebar").first.bounding_box()
    if box and box["x"] + box["width"] <= 4:
        page.locator(".topbar button.mobile-menu").first.click(timeout=6000)
        page.wait_for_timeout(600)


def nav_sidebar(page, label: str) -> None:
    open_sidebar(page)
    parent = TOUR_PARENT.get(label)
    if parent:
        leaf = page.locator(f".nav-sub-item:has-text('{label}')").first
        if not leaf.is_visible():
            page.locator(f".nav-section-toggle:has-text('{parent}')").first.click(timeout=6000)
            page.wait_for_timeout(500)
        leaf.click(timeout=6000)
    else:
        page.locator(f".nav-item:has-text('{label}')").first.click(timeout=6000)


def tour_ipad(qa: Qa, page, device: str, errors: list, failed: list) -> None:
    for label in TOUR:
        t0 = time.time()
        try:
            nav_sidebar(page, label)
        except Exception as exc:
            qa.check(f"{device} nav to {label}", False, str(exc)[:160])
            continue
        page.wait_for_timeout(1600)
        qa.nav_ms.append({"device": device, "page": label,
                          "ms": round((time.time() - t0) * 1000)})
        page_checks(qa, page, device, label, errors, failed)


def tour_phone(qa: Qa, page, errors: list, failed: list) -> None:
    # Phone: bottom nav Chat, then Admin sheet -> Overview / Models.
    page.wait_for_timeout(800)
    page_checks(qa, page, "phone", "landing", errors, failed)
    try:
        page.locator(".phone-nav-item:has-text('Chat')").first.click(timeout=6000)
        page.wait_for_timeout(2000)
        page_checks(qa, page, "phone", "Chat", errors, failed)
    except Exception as exc:
        qa.check("phone nav to Chat", False, str(exc)[:160])
    try:  # Overview is the "Status" bottom-nav item on phone
        page.locator(".phone-nav-item:has-text('Status')").first.click(timeout=6000)
        page.wait_for_timeout(1600)
        page_checks(qa, page, "phone", "Overview", errors, failed)
    except Exception as exc:
        qa.check("phone nav to Overview", False, str(exc)[:160])
    try:
        page.locator(".phone-nav-item:has-text('Admin')").first.click(timeout=6000)
        page.wait_for_timeout(700)
        qa.shot(page, "phone-admin-sheet")
        page.locator(".phone-sheet-row:has-text('Models')").first.click(timeout=6000)
        page.wait_for_timeout(1600)
        page_checks(qa, page, "phone", "Models", errors, failed)
    except Exception as exc:
        qa.check("phone nav to Models", False, str(exc)[:160])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", type=int, default=18131)
    ap.add_argument("--rust-bin", default="rust/target/release/atlas-dashboard")
    ap.add_argument("--dist", default="dashboard/web/dist")
    ap.add_argument("--out", default="/tmp/atlas-qa-rust")
    ap.add_argument("--seed-dir", default=None, help="default: fresh temp dir")
    ap.add_argument("--soak-seconds", type=int, default=180)
    ap.add_argument("--bench", action="store_true", help="run bench.py read-only bench")
    ap.add_argument("--keep-seed", action="store_true")
    args = ap.parse_args()

    if args.port in LIVE_PORTS:
        print(f"refusing live port {args.port}", file=sys.stderr)
        return 2
    rust_bin = (REPO / args.rust_bin).resolve() if not Path(args.rust_bin).is_absolute() else Path(args.rust_bin)
    dist = (REPO / args.dist).resolve() if not Path(args.dist).is_absolute() else Path(args.dist)
    if not rust_bin.is_file() or not (dist / "index.html").is_file():
        print(f"missing rust bin {rust_bin} or dist {dist}/index.html; build first",
              file=sys.stderr)
        return 2
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    qa = Qa(out)
    report: dict = {"port": args.port, "rust_bin": str(rust_bin), "dist": str(dist),
                    "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "load_start": loadavg(), "samples": []}

    harness = load_harness()
    seed = Path(args.seed_dir) if args.seed_dir else Path(
        tempfile.mkdtemp(prefix="atlas-qa-seed-"))
    harness.create_seed(seed, port=args.port)
    harness.apply_seed_env(seed)
    harness.init_seed_db()
    env = {**os.environ, **harness.seed_env(seed),
           "DASHBOARD_PORT": str(args.port),
           "DASHBOARD_WEB_DIST": str(dist)}
    base = f"http://127.0.0.1:{args.port}"
    log = open(out / "server.log", "wb")
    proc = subprocess.Popen([str(rust_bin)], cwd=str(REPO), env=env,
                            stdout=log, stderr=subprocess.STDOUT)
    report["server_pid"] = proc.pid
    try:
        if not qa.check("rust daemon health on alt port", wait_health(base, proc)):
            print((out / "server.log").read_text(errors="replace")[-2000:])
            return 1
        report["rss_start_kib"] = rss_kib(proc.pid)

        from playwright.sync_api import sync_playwright
        launch: dict = {}
        chrome = os.environ.get("CHROME_PATH") or shutil.which("google-chrome")
        if chrome:
            launch["executable_path"] = chrome
        if os.environ.get("ATLAS_PLAYWRIGHT_NO_SANDBOX") == "1" or os.geteuid() == 0:
            launch["args"] = ["--no-sandbox"]
        errors: list[str] = []
        failed: list[str] = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch(**launch)
            pages = {}
            for device, cfg in DEVICES.items():
                ctx = browser.new_context(**cfg)
                page = ctx.new_page()
                page.on("pageerror", lambda e, d=device: errors.append(f"{d}: {e}"[:200]))
                page.on("response", lambda r, d=device: failed.append(
                    f"{d} {r.status} {r.url.split('?')[0]}") if r.status >= 400 else None)
                pages[device] = page
                if login_ui(qa, page, base, harness.TEST_USERNAME,
                            harness.TEST_PASSWORD, device):
                    if device == "phone":
                        tour_phone(qa, page, errors, failed)
                    elif device == "ipad":
                        tour_ipad(qa, page, device, errors, failed)
                    else:  # portrait: landing + chat only
                        page_checks(qa, page, device, "Overview", errors, failed)
                        try:
                            nav_sidebar(page, "Chat")
                            page.wait_for_timeout(2000)
                            page_checks(qa, page, device, "Chat", errors, failed)
                        except Exception as exc:
                            qa.check(f"{device} nav to Chat", False, str(exc)[:160])

            if args.bench:
                cookie = api_cookie(base, harness.TEST_USERNAME, harness.TEST_PASSWORD)
                bench_env = {**os.environ, "ATLAS_BENCH_COOKIE": cookie}
                cmd = [sys.executable, str(REPO / "docs/rust-dashboard/bench.py"),
                       "bench", "--base-url", base, "--pid", str(proc.pid),
                       "--n", "60", "--warmup", "10",
                       "--concurrency", "10", "--concurrency-n", "20",
                       "--cookie-env", "ATLAS_BENCH_COOKIE", "--json",
                       "--route", "/api/health", "--route", "/api/auth/status",
                       "--route", "/", "--route", "/api/overview",
                       "--route", "/api/chat/sessions",
                       "--route", "/api/models/providers"]
                print("+ bench:", " ".join(cmd[2:]))
                r = subprocess.run(cmd, env=bench_env, capture_output=True,
                                   text=True, timeout=600)
                (out / "bench.json").write_text(r.stdout)
                (out / "bench.stderr.txt").write_text(r.stderr)
                qa.check("bench.py completed", r.returncode == 0,
                         r.stderr.strip()[-200:])
                report["load_during_bench"] = loadavg()

            # Soak: cycle iPad pages + phone reloads until deadline.
            deadline = time.time() + args.soak_seconds
            cycle = 0
            ipad = pages["ipad"]
            phone = pages["phone"]
            while time.time() < deadline:
                cycle += 1
                for label in ("Chat", "Overview", "Models", "Chat"):
                    if time.time() >= deadline:
                        break
                    try:
                        nav_sidebar(ipad, label)
                    except Exception as exc:
                        qa.check(f"soak cycle {cycle} nav {label}", False, str(exc)[:160])
                    ipad.wait_for_timeout(2500)
                try:
                    phone.reload(wait_until="domcontentloaded", timeout=30000)
                    phone.wait_for_timeout(2000)
                except Exception as exc:
                    qa.check(f"soak cycle {cycle} phone reload", False, str(exc)[:160])
                sample = {"cycle": cycle, "rss_kib": rss_kib(proc.pid),
                          "load": loadavg(), "errors": len(errors),
                          "failed": len(failed), "alive": proc.poll() is None}
                report["samples"].append(sample)
                print("sample", json.dumps(sample))
                if proc.poll() is not None:
                    qa.check("server alive during soak", False, f"exit={proc.returncode}")
                    break
            qa.shot(ipad, "ipad-soak-end")
            qa.shot(phone, "phone-soak-end")
            browser.close()

        qa.check("no pageerrors", not errors, "; ".join(errors[:5]))
        # 4xx on optional/probe routes is recorded, not auto-fatal; 5xx is.
        five = [f for f in failed if " 5" in f.split(" ", 2)[1][:2] or " 500" in f]
        qa.check("no 5xx responses", not five, "; ".join(five[:5]))
        report["pageerrors"] = errors
        report["failed_requests"] = failed
        report["rss_end_kib"] = rss_kib(proc.pid)
        report["load_end"] = loadavg()
        qa.check("server still healthy after soak", wait_health(base, proc, 10))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        log.close()
        if not args.keep_seed:
            shutil.rmtree(seed, ignore_errors=True)

    report["checks"] = qa.checks
    report["screenshots"] = qa.shots
    report["nav_ms"] = qa.nav_ms
    report["passed"] = sum(1 for c in qa.checks if c["ok"])
    report["failed"] = sum(1 for c in qa.checks if not c["ok"])
    (out / "report.json").write_text(json.dumps(report, indent=2))
    cards = "\n".join(
        f'<figure><img src="{s}" loading="lazy"><figcaption>{s}</figcaption></figure>'
        for s in qa.shots)
    (out / "contact-sheet.html").write_text(
        "<!doctype html><meta charset=utf-8><title>Atlas Rust QA contact sheet</title>"
        "<style>body{background:#111;color:#eee;font-family:sans-serif}"
        ".grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:12px}"
        "figure{margin:0}img{width:100%;height:auto;border:1px solid #333}"
        "figcaption{font-size:12px;padding:4px 0}</style>"
        f"<h1>Atlas Rust QA: {report['passed']} passed, {report['failed']} failed</h1>"
        f"<div class=grid>{cards}</div>")
    print(f"\n{report['passed']} passed, {report['failed']} failed; "
          f"report {out}/report.json, contact sheet {out}/contact-sheet.html")
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
