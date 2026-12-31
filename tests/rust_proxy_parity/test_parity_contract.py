"""Unit tests for the parity tooling itself (no live proxy needed).

Run: python -m pytest tests/rust_proxy_parity/test_parity_contract.py
 or: python -m unittest tests.rust_proxy_parity.test_parity_contract
"""
from __future__ import annotations

import json
import unittest
import urllib.request
from pathlib import Path

from . import bench, cases, common, harness, inventory, mock_upstream

REPO = Path(__file__).resolve().parents[2]


class MockTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = mock_upstream.serve(0)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def post(self, path, body):
        req = urllib.request.Request(
            self.base + path, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer sk-fake-secret"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def setUp(self):
        mock_upstream.reset()

    def test_chat_and_messages_shapes(self):
        status, raw = self.post("/or/v1/chat/completions",
                                {"model": "m", "messages": []})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["choices"][0]["message"]
                         ["content"], "hello from mock")
        status, raw = self.post("/or/v1/messages",
                                {"model": "m", "messages": []})
        self.assertEqual(json.loads(raw)["content"][0]["text"],
                         "hello from mock")

    def test_scenario_and_redaction(self):
        status, _ = self.post("/nv/v1/chat/completions", {
            "model": "m", "messages": [
                {"role": "user", "content": "MOCK:error-429"}]})
        self.assertEqual(status, 429)
        log = mock_upstream.requests_log()
        self.assertEqual(log[0]["path"], "/nv/v1/chat/completions")
        self.assertNotIn("sk-fake-secret", json.dumps(log))
        self.assertIn("redacted", log[0]["headers"]["authorization"])

    def test_empty_then_ok_stateful(self):
        body = {"model": "m", "messages": [
            {"role": "user", "content": "MOCK:empty-then-ok"}]}
        _, first = self.post("/or/v1/chat/completions", body)
        _, second = self.post("/or/v1/chat/completions", body)
        self.assertEqual(json.loads(first)["choices"][0]["message"]
                         ["content"], "")
        self.assertEqual(json.loads(second)["choices"][0]["message"]
                         ["content"], "hello from mock")

    def test_stream_frames(self):
        status, raw = self.post("/or/v1/chat/completions", {
            "model": "m", "stream": True, "messages": []})
        self.assertEqual(status, 200)
        self.assertIn(b"[DONE]", raw)
        events = harness.parse_sse(raw)
        self.assertEqual(events[-1]["data"], "[DONE]")


class CasesTest(unittest.TestCase):
    def test_unique_names_and_expectations(self):
        names = [c["name"] for c in cases.CASES]
        self.assertEqual(len(names), len(set(names)))
        self.assertGreaterEqual(len(names), 70)
        for case in cases.CASES:
            self.assertIn(case["method"], ("GET", "POST", "OPTIONS"))
            self.assertTrue(case["path"].startswith("/"))
            self.assertIsInstance(case["expect"], int)

    def test_golden_covers_every_case(self):
        golden = REPO / "tests/rust_proxy_parity/golden" / \
            "python-df7b456.json"
        if not golden.exists():
            self.skipTest("golden not captured yet")
        captured = {c["name"] for c in
                    json.loads(golden.read_text())["cases"]}
        self.assertEqual(captured, {c["name"] for c in cases.CASES})


class HarnessTest(unittest.TestCase):
    def test_normalize_volatile(self):
        out = harness.normalize(
            {"created": 123, "id": "resp_parity-chat_ok", "keep": 1},
            "/v1/models")
        self.assertEqual(out["keep"], 1)
        self.assertNotIn("parity-chat_ok", json.dumps(out))

    def test_diff_reports_paths(self):
        lines = list(harness.diff({"a": [1, 2]}, {"a": [1, 3]}, "case"))
        self.assertEqual(len(lines), 1)
        self.assertIn("case.a[1]", lines[0])


class BenchTest(unittest.TestCase):
    def test_percentile(self):
        self.assertEqual(bench.percentile([1, 2, 3, 4, 5], 50), 3)
        self.assertIsNone(bench.percentile([], 95))

    def test_rss_and_cpu_self(self):
        import os
        self.assertGreater(bench.rss_kb(os.getpid()), 0)
        self.assertGreaterEqual(bench.cpu_seconds(os.getpid()), 0)


class CommonTest(unittest.TestCase):
    def test_env_points_every_provider_at_mock(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            common.write_fake_data(data)
            env = common.make_env(18901, 18788, data)
            for env_name, prefix, _ in common.PROVIDERS.values():
                self.assertIn(f"127.0.0.1:18901/{prefix}/v1", env[env_name])
            self.assertEqual(env["LISTEN_PORT"], "18788")
            self.assertTrue((data / "proxy_data" /
                             "runtime_provider.json").exists())
            keys = (data / "openrouter_data" /
                    "openroute_keys.txt").read_text().splitlines()
            self.assertEqual(len(keys), 32)
            self.assertTrue(all("parity-fake" in k for k in keys))


class InventoryTest(unittest.TestCase):
    def test_generated_inventory_current(self):
        generated = REPO / "docs/rust-proxy/INVENTORY.generated.md"
        if not generated.exists():
            self.skipTest("inventory not generated yet")
        self.assertEqual(generated.read_text(), inventory.collect(REPO))

    def test_inventory_lists_routes_and_env(self):
        text = inventory.collect(REPO)
        for needle in ("/v1/chat/completions", "/v1/messages",
                       "/v1/responses", "ATLAS_API_TOKEN", "LISTEN_PORT",
                       "FORCE_DEFAULT_MODEL", "ATLAS_OPENAI_BASE_URL"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
