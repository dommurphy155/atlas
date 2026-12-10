"""Per-file coverage floors (enforced in CI + release).

coverage.py only supports a single aggregate fail_under, which let
critical files (proxy lifespan 32%, ws 47%, streaming 50%) hide under
a healthy-looking total. This script reads the JSON coverage report
and fails if any floored file drops below its minimum.

Usage: coverage json -o coverage.json && python scripts/check_coverage_floors.py coverage.json
Measured baselines (post residual-fix sweep, 72.2% total): floors sit
~3 points below measured so platform drift doesn't flake, but any real
regression (deleted tests, dead paths) trips immediately. Raise, never
lower silently.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

# file -> minimum percent_covered (branch coverage, as reported)
FLOORS: dict[str, float] = {
    "proxy/main.py": 30.0,          # measured 32.4
    "proxy/streaming.py": 47.0,     # measured 49.8
    "proxy/routes.py": 63.0,        # measured 66.7
    "proxy/translation_pkg/messages.py": 46.0,   # measured 49.3
    "proxy/translation_pkg/reasoning.py": 50.0,  # measured 53.0
    "dashboard/api/routers/chat_pkg/ws.py": 44.0,  # measured 47.0
}


def main() -> int:
    path = Path(sys.argv[1] if len(sys.argv) > 1 else "coverage.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    files = data.get("files", {})
    failures: list[str] = []
    for fname, floor in FLOORS.items():
        entry = files.get(fname)
        if entry is None:
            failures.append(f"{fname}: NOT IN REPORT (floor {floor}%)")
            continue
        pct = float(entry["summary"]["percent_covered"])
        status = "ok" if pct >= floor else "FAIL"
        print(f"{status} {fname}: {pct:.1f}% (floor {floor}%)")
        if pct < floor:
            failures.append(f"{fname}: {pct:.1f}% < floor {floor}%")
    if failures:
        print("\nPer-file coverage floors violated:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("\nAll per-file coverage floors satisfied.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
