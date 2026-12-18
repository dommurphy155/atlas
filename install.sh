#!/usr/bin/env bash
# Atlas proxy installer — Linux & macOS.
#
# One-command setup: bootstrap → enter OpenRouter keys → start proxy → verify
# → optionally set a dashboard password and start the dashboard → exit.
#
# Usage:
#   install.sh                 Interactive install
#   install.sh --dry-run       Bootstrap only (venv + deps), no wizard
#   install.sh --check         Run diagnostics (atlas doctor)
#   install.sh --uninstall     Stop proxy and remove runtime config
#   install.sh --help          Show this help
#
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OS="$(uname -s | tr '[:upper:]' '[:lower:]')"
case "$OS" in
  linux*) OS=linux ;;
  darwin*) OS=macos ;;
  *) echo "[!] unsupported OS: $OS" >&2; exit 1 ;;
esac

# Fetch the bundled Bun binary for the OpenCode relay sidecar if no bun
# is available. The proxy also auto-downloads it on first OpenCode use;
# fetching at install time makes a fresh install complete and verified.
# Non-fatal: a failed download is retried lazily by the proxy.
ensure_relay_bun() {
  if [ -x "$REPO_ROOT/relay/bin/bun" ] || command -v bun >/dev/null 2>&1 || [ -x "$HOME/.bun/bin/bun" ]; then
    return 0
  fi
  echo "→ fetching bundled Bun for the OpenCode relay (one-time)..."
  "$REPO_ROOT/.venv/bin/python" -c "
import sys; sys.path.insert(0, '$REPO_ROOT')
from proxy.opencode_sidecar import ensure_bun
sys.exit(0 if ensure_bun() else 1)
" || echo "[!] bundled Bun download failed — the proxy will retry on first OpenCode use, or install Bun from https://bun.sh" >&2
}

DRY_RUN=0
MODE="install"
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --check)   MODE="check"; shift ;;
    --uninstall) MODE="uninstall"; shift ;;
    --help|-h) sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "[!] unknown option: $1" >&2; exit 2 ;;
  esac
done

# ---- Check Python 3.10+ (silent on success — installers stay quiet until asked)
if ! command -v python3 >/dev/null 2>&1; then
  echo "[!] python3 not found — install Python 3.10+ and re-run." >&2; exit 1
fi
python3 - <<'PY'
import sys
v = sys.version_info[:2]
if v < (3, 10):
    print(f"[!] python3 is {v[0]}.{v[1]}; Atlas requires 3.10+", file=sys.stderr)
    sys.exit(7)
PY

# ---- Dry-run: bootstrap only
if [ $DRY_RUN -eq 1 ]; then
  echo "DRY-RUN: bootstrap only (venv + deps), no wizard"
  if [ ! -x "$REPO_ROOT/.venv/bin/python" ]; then
    python3 -m venv "$REPO_ROOT/.venv"
  fi
  "$REPO_ROOT/.venv/bin/python" -m pip install --quiet --upgrade pip >/dev/null 2>&1 || true
  "$REPO_ROOT/.venv/bin/python" -m pip install --quiet -r "$REPO_ROOT/requirements.txt" -r "$REPO_ROOT/requirements-tui.txt" || { echo "[!] pip install failed"; exit 1; }
  ensure_relay_bun
  exit 0
fi

# ---- --check: run diagnostics
if [ "$MODE" = "check" ]; then
  echo "→ running diagnostics"
  VENV_PY="$REPO_ROOT/.venv/bin/python"
  if [ -x "$VENV_PY" ]; then
    "$VENV_PY" -c "
import sys; sys.path.insert(0, '$REPO_ROOT')
from setup import core
osmod = core._os_module()
ok, msg = osmod.verify_startup(core.repo_root())
print('OK  ' + msg if ok else 'FAIL ' + msg)
sys.exit(0 if ok else 1)
"
  else
    echo "ERR: venv not found — run install first" >&2; exit 1
  fi
  exit 0
fi

# ---- --uninstall: stop proxy and remove runtime config
if [ "$MODE" = "uninstall" ]; then
  echo "→ stopping proxy and cleaning up"
  VENV_PY="$REPO_ROOT/.venv/bin/python"
  if [ -x "$VENV_PY" ]; then
    "$VENV_PY" -c "
import sys; sys.path.insert(0, '$REPO_ROOT')
from setup import core
ok, msg = core._os_module().uninstall_runtime(core.repo_root())
print(msg)
" || true
  fi
  # NOTE: no bare `kill $(cat run.pid)` fallback — a recycled PID would
  # kill a stranger's process. uninstall_runtime()'s cleanup() is
  # identity-checked in every backend; if anything still runs, the
  # message above tells the user to stop it explicitly.
  echo "→ uninstall complete"
  exit 0
fi

# ---- Create venv (quiet; failures still loud)
if [ ! -x "$REPO_ROOT/.venv/bin/python" ]; then
  python3 -m venv "$REPO_ROOT/.venv"
  [ -x "$REPO_ROOT/.venv/bin/python" ] || { echo "[!] venv creation failed"; exit 1; }
fi

# ---- Install dependencies (quiet)
"$REPO_ROOT/.venv/bin/python" -m pip install --quiet --upgrade pip >/dev/null 2>&1 || true
"$REPO_ROOT/.venv/bin/python" -m pip install --quiet -r "$REPO_ROOT/requirements.txt" -r "$REPO_ROOT/requirements-tui.txt" || { echo "[!] pip install failed"; exit 1; }

# ---- Bundled Bun for the OpenCode relay (skipped if bun already present)
ensure_relay_bun

# ---- Run the wizard
cd "$REPO_ROOT"
exec "$REPO_ROOT/.venv/bin/python" -m setup.wizard
