#!/usr/bin/env bash
# Build the optional Rust sidecars if cargo is available; otherwise
# keep the Python path. This script NEVER fails an install: Atlas is
# fully functional without Rust (feature flag ATLAS_RUST_VOICE_SIDECAR
# defaults off, Python fallback is identical — see rust/README.md).
# Builds both sidecars: atlas-voice-sidecar and atlas-proxy-sse
# (shadow-only; ATLAS_RUST_PROXY_SSE_SHADOW defaults off).
#
# Usage: scripts/build_rust_sidecars.sh [--check]
#   --check   report what would happen, build nothing
# Env: CARGO=/path/to/cargo overrides cargo discovery (used by tests).
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CARGO_BIN="${CARGO:-cargo}"

if ! command -v "$CARGO_BIN" >/dev/null 2>&1; then
  echo "rust sidecars: cargo not found — using Python fallback (no action needed)"
  exit 0
fi

if [ "${1:-}" = "--check" ]; then
  echo "rust sidecars: cargo found ($("$CARGO_BIN" --version 2>/dev/null || echo unknown)) — would build rust/ workspace"
  exit 0
fi

# Stdlib-only workspace: builds offline, no crates.io access needed.
if "$CARGO_BIN" build --release --offline \
     --manifest-path "$REPO_ROOT/rust/Cargo.toml"; then
  mkdir -p "$REPO_ROOT/rust/bin"
  cp "$REPO_ROOT/rust/target/release/atlas-voice-sidecar" \
     "$REPO_ROOT/rust/bin/atlas-voice-sidecar" 2>/dev/null || true
  cp "$REPO_ROOT/rust/target/release/atlas-proxy-sse" \
     "$REPO_ROOT/rust/bin/atlas-proxy-sse" 2>/dev/null || true
  echo "rust sidecars: built rust/bin/atlas-voice-sidecar and rust/bin/atlas-proxy-sse (flags still off by default)"
else
  echo "rust sidecars: cargo build failed — using Python fallback (install continues)"
fi
exit 0
