# Rust proxy (lane D prep)

Parity/bench/cutover preparation for replacing the Python proxy
(`proxy/`, 13,334 lines) with a Rust binary, big-bang style like the
dashboard. Lane D owns only `docs/rust-proxy/**` and
`tests/rust_proxy_parity/**`; no proxy or Rust code was changed.

- [INVENTORY.md](INVENTORY.md): every route/env/config/provider/error/
  telemetry behaviour with source refs, consumers, known gaps.
- [INVENTORY.generated.md](INVENTORY.generated.md): machine-generated
  exhaustive lists (files/defs, routes, env vars, paid providers).
- [PARITY.md](PARITY.md): golden contract harness, 72 cases captured
  from Python at df7b456, second-instance cases, diffs to ratify.
- [BENCH.md](BENCH.md): Python baseline numbers + how to bench Rust.
- [CUTOVER.md](CUTOVER.md): systemd drop-in cutover, backup, verify,
  rollback. Coordinator executes; nothing here was run against live.
