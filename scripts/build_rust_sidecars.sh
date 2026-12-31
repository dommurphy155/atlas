#!/usr/bin/env bash
# Build the optional Rust sidecars if cargo is available; otherwise
# keep the Python path. This script NEVER fails an install: Atlas is
# fully functional without Rust (all ATLAS_RUST_* flags default off,
# Python fallback is identical — see rust/README.md).
# Builds atlas-voice-sidecar, atlas-proxy-sse (shadow) and atlas-cli-helper.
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
  for bin in atlas-voice-sidecar atlas-proxy-sse atlas-cli-helper; do
    cp "$REPO_ROOT/rust/target/release/$bin" "$REPO_ROOT/rust/bin/$bin" 2>/dev/null || true
  done
  echo "rust sidecars: built voice + proxy-sse + cli-helper (flags still off by default)"
else
  echo "rust sidecars: cargo build failed — using Python fallback (install continues)"
fi
exit 0
