# rust_proxy_parity

Black-box parity + bench tooling for the Rust proxy. Stdlib only.

- `mock_upstream.py`: deterministic OpenAI/Anthropic mock, scenario via
  `MOCK:<name>` in message text, records upstream requests (auth redacted).
- `cases.py`: 72 golden contract cases (order matters, errors last).
- `harness.py`: run cases against spawned Python/Rust or a running
  proxy, capture/compare golden JSON. See `docs/rust-proxy/PARITY.md`.
- `bench.py`: latency TTFB/total p50/p95/p99, throughput, RSS, CPU
  under concurrent streams, Python vs Rust. See `docs/rust-proxy/BENCH.md`.
- `common.py`: fake-data tree + env contract shared by both targets.
- `inventory.py`: regenerates `docs/rust-proxy/INVENTORY.generated.md`.
- `golden/python-df7b456.json`: Python baseline golden.
- `test_parity_contract.py`: unit tests for the tooling itself.

```bash
python -m pytest tests/rust_proxy_parity/test_parity_contract.py -q
python -m tests.rust_proxy_parity.harness --spawn-python \
  --compare tests/rust_proxy_parity/golden/python-df7b456.json
python -m tests.rust_proxy_parity.bench --python --rust-bin rust/bin/atlas-proxy
python -m tests.rust_proxy_parity.inventory --check
```
