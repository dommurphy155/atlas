#!/usr/bin/env bash
# Build + install the Rust sidecars. Rust is ON by default in Atlas
# (no enable flags anywhere): every Rust path is attempted first and
# Python is only the fallback for a missing/failing/declining binary
# (see rust/README.md). So this script is self-healing:
#
#   1. Find cargo: $CARGO override, PATH, ~/.cargo/bin (rustup
#      installs there but non-login shells/systemd often lack it on
#      PATH — the classic "built nothing, silently" trap),
#      $CARGO_HOME/bin, /usr/local/cargo/bin.
#   2. No cargo anywhere: install a minimal user toolchain via rustup
#      (https://rustup.rs, --profile minimal --no-modify-path), then
#      build. Needs curl or wget + network; failure is not fatal.
#   3. Build the stdlib-only workspace offline, smoke-test each
#      binary, and atomically install it into rust/bin/ (tmp + mv, so
#      a running helper is never half-overwritten; a failed build or
#      smoke test keeps any previously installed binary).
#
# This script NEVER fails an install: if no toolchain can be had or
# the build breaks, it says so and exits 0 — Atlas then runs on the
# identical Python fallback until the next install/update retries.
#
# Usage: scripts/build_rust_sidecars.sh [--check]
#   --check   report what would happen, build/install nothing
# Env: CARGO=/path/to/cargo overrides cargo discovery (used by tests;
#      a set-but-missing override is respected, no toolchain install).
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BINARIES="atlas-voice-sidecar atlas-proxy-sse atlas-cli-helper atlas-tui"

find_cargo() {
  if [ -n "${CARGO:-}" ]; then
    command -v "$CARGO" >/dev/null 2>&1 && { echo "$CARGO"; return 0; }
    [ -x "$CARGO" ] && { echo "$CARGO"; return 0; }
    return 1
  fi
  local candidate
  for candidate in "$(command -v cargo 2>/dev/null || true)" \
      "$HOME/.cargo/bin/cargo" \
      "${CARGO_HOME:-$HOME/.cargo}/bin/cargo" \
      "/usr/local/cargo/bin/cargo"; do
    if [ -n "$candidate" ] && [ -x "$candidate" ]; then
      echo "$candidate"; return 0
    fi
  done
  return 1
}

install_toolchain() {
  # Minimal rustup user toolchain. Bounded, quiet, never fatal.
  echo "rust sidecars: cargo not found — installing minimal Rust toolchain (rustup)…"
  local installer=""
  if command -v curl >/dev/null 2>&1; then
    installer="$(curl --proto "=https" --tlsv1.2 -sSf --max-time 120 https://sh.rustup.rs 2>/dev/null)" || installer=""
  elif command -v wget >/dev/null 2>&1; then
    installer="$(wget -qO- --timeout=120 https://sh.rustup.rs 2>/dev/null)" || installer=""
  fi
  if [ -z "$installer" ]; then
    echo "rust sidecars: could not download rustup (no curl/wget or no network)"
    return 1
  fi
  # rustup itself downloads the toolchain; give it room but bound it.
  if command -v timeout >/dev/null 2>&1; then
    printf "%s" "$installer" | timeout 900 sh -s -- -y --profile minimal --no-modify-path >/dev/null 2>&1
  else
    printf "%s" "$installer" | sh -s -- -y --profile minimal --no-modify-path >/dev/null 2>&1
  fi
}

smoke_test() {
  # $1 = binary path, $2 = name. Proves the built artifact runs.
  case "$2" in
    atlas-cli-helper)
      [ "$("$1" health 2>/dev/null)" = "OK atlas-cli-helper 0.1" ] ;;
    atlas-proxy-sse)
      [ "$(printf "HEALTH\n" | "$1" 2>/dev/null)" = "OK atlas-proxy-sse 0.1" ] ;;
    atlas-voice-sidecar)
      # Bind an ephemeral loopback port; still alive after a beat = ok.
      "$1" 127.0.0.1:0 >/dev/null 2>&1 &
      local pid=$!
      sleep 0.3
      if kill -0 "$pid" 2>/dev/null; then
        kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null; return 0
      fi
      wait "$pid" 2>/dev/null; return 1 ;;
    atlas-tui)
      "$1" --help >/dev/null 2>&1 || [ $? -eq 42 ] ;;
    *) return 1 ;;
  esac
}

CARGO_BIN="$(find_cargo || true)"

if [ "${1:-}" = "--check" ]; then
  if [ -n "$CARGO_BIN" ]; then
    echo "rust sidecars: cargo found ($("$CARGO_BIN" --version 2>/dev/null || echo unknown) at $CARGO_BIN) — would build rust/ workspace and install to rust/bin/"
  elif [ -n "${CARGO:-}" ]; then
    echo "rust sidecars: CARGO override ($CARGO) not executable — would use Python fallback"
  else
    echo "rust sidecars: cargo not found — would install minimal rustup toolchain, then build rust/ workspace"
  fi
  exit 0
fi

if [ -z "$CARGO_BIN" ] && [ -z "${CARGO:-}" ]; then
  install_toolchain || true
  CARGO_BIN="$(find_cargo || true)"
fi

if [ -z "$CARGO_BIN" ]; then
  echo "rust sidecars: no cargo available — using Python fallback (install continues; rerun after installing Rust)"
  exit 0
fi

# Stdlib-only workspace: builds offline, no crates.io access needed.
if ! "$CARGO_BIN" build --release --offline \
     --manifest-path "$REPO_ROOT/rust/Cargo.toml"; then
  echo "rust sidecars: cargo build failed — keeping any installed binaries, Python fallback covers the rest (install continues)"
  exit 0
fi

mkdir -p "$REPO_ROOT/rust/bin"
installed=""
for bin in $BINARIES; do
  src="$REPO_ROOT/rust/target/release/$bin"
  dst="$REPO_ROOT/rust/bin/$bin"
  if [ ! -x "$src" ]; then
    echo "rust sidecars: $bin missing after build — Python fallback for it"
    continue
  fi
  if ! smoke_test "$src" "$bin"; then
    echo "rust sidecars: $bin failed smoke test — not installing it (previous binary kept)"
    continue
  fi
  tmp="$dst.tmp.$$"
  if cp "$src" "$tmp" && chmod +x "$tmp" && mv -f "$tmp" "$dst"; then
    installed="$installed $bin"
  else
    rm -f "$tmp"
    echo "rust sidecars: could not install $bin to rust/bin/ — Python fallback for it"
  fi
done

if [ -n "$installed" ]; then
  echo "rust sidecars: built + installed$installed to rust/bin/ (Rust on by default; Python fallback only if a binary is missing/fails)"
else
  echo "rust sidecars: nothing installed — using Python fallback (install continues)"
fi
exit 0
