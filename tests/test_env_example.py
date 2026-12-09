"""proxy/.env.example must not lie (cleanup Stage 1.6).

The old example documented a HuggingFace provider, dead keys
(ATLAS_HF_*, FORCE_DEFAULT_MODEL_HF, ATLAS_CMD_NAME — the real var is
ATLAS_BIN_NAME), inverted defaults, and `CORS_ORIGINS=*` presented as a
wildcard (the code filters `*` out). It also omitted keys the code
reads, including the security-relevant ATLAS_API_TOKEN.

This test pins: every non-comment KEY= in the example is a key the code
actually reads, and no HF-era keys remain.

Run:
    cd ~/atlas && .venv/bin/python -m pytest tests/test_env_example.py -q
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))


def _example_keys() -> set[str]:
    text = (REPO / "proxy" / ".env.example").read_text(encoding="utf-8")
    keys = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^([A-Z][A-Z0-9_]*)=", line)
        if m:
            keys.add(m.group(1))
    return keys


def _code_read_keys() -> set[str]:
    """Keys read anywhere in first-party Python via _env*/environ.get."""
    keys: set[str] = set()
    pat = re.compile(r'\b_env(?:_bool|_int|_float)?\(\s*"([A-Z][A-Z0-9_]*)"'
                     r'|\benviron\.get\(\s*"([A-Z][A-Z0-9_]*)"'
                     r'|\benviron\.setdefault\(\s*"([A-Z][A-Z0-9_]*)"')
    for root in (REPO / "proxy", REPO / "atlas" / "bin", REPO / "setup",
                 REPO / "dashboard" / "api"):
        for path in root.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            for m in pat.finditer(path.read_text(encoding="utf-8", errors="replace")):
                keys.update(g for g in m.groups() if g)
    # Keys the proxy reads indirectly at quick glance in config.py that
    # the regexes above still catch via _env( — plus the two documented
    # indirection aliases (ATLAS_PROXY_READ_TIMEOUT etc. are _env keys).
    return keys


def test_example_keys_are_all_read_by_code():
    example = _example_keys()
    read = _code_read_keys()
    dead = example - read
    assert not dead, f".env.example documents keys nothing reads: {sorted(dead)}"


def test_no_huggingface_residue_in_example():
    keys = _example_keys()
    hf = {k for k in keys if "HF" in k or "HUGGING" in k}
    assert not hf, f"HF-era keys still documented: {sorted(hf)}"
    assert "ATLAS_CMD_NAME" not in keys  # real var is ATLAS_BIN_NAME


def test_security_and_identity_keys_documented():
    keys = _example_keys()
    # The auth gate must be discoverable from the example — it was absent.
    assert "ATLAS_API_TOKEN" in keys or "ATLAS_API_TOKEN" in (
        REPO / "proxy" / ".env.example").read_text()
    assert "ATLAS_BIN_NAME" in keys


def test_prompt_override_copies_stay_in_sync():
    """data/proxy_data/prompt_override.txt (git) and npm/assets/... (npm
    bundle) are a deliberate duplication explained in npm/lib/install.js
    seedAssets(). Guard byte-equality so the two distributions cannot
    silently diverge."""
    git_copy = REPO / "data" / "proxy_data" / "prompt_override.txt"
    npm_copy = REPO / "npm" / "assets" / "prompt_override.txt"
    if not git_copy.exists() or not npm_copy.exists():
        import pytest
        pytest.skip("prompt_override copy missing (git copy is data/-local)")
    assert git_copy.read_bytes() == npm_copy.read_bytes(), (
        "prompt_override.txt copies diverged: data/proxy_data/ vs npm/assets/"
    )
