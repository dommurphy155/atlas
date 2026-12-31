"""Shared spawn/env helpers: one fake-data tree + env for Python and Rust.

The Rust binary is assumed to honour the same env contract as Python
(LISTEN_HOST/LISTEN_PORT, ATLAS_DATA_DIR, provider base-url/key-file env,
FORCE_DEFAULT_MODEL, runtime_provider.json). That assumption is the parity
contract itself; if the coordinator's binary takes flags instead, pass
--rust-cmd with {port}/{data_dir} placeholders and keep the env anyway.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

# provider -> (base-url env, path prefix on the mock, key prefix)
PROVIDERS = {
    "openrouter": ("ATLAS_OPENROUTER_BASE_URL", "or", "sk-"),
    "nvidia": ("ATLAS_NV_BASE_URL", "nv", "nvapi-"),
    "kilo": ("ATLAS_KILO_BASE_URL", "kilo", ""),
    "dahl": ("ATLAS_DAHL_BASE_URL", "dahl", "dahl_"),
    "inferaft": ("ATLAS_INFERAFT_BASE_URL", "inferaft", "rl_"),
    "openai": ("ATLAS_OPENAI_BASE_URL", "openai", "sk-"),
    "anthropic": ("ATLAS_ANTHROPIC_BASE_URL", "anthropic", "sk-ant-"),
    "google": ("ATLAS_GOOGLE_BASE_URL", "google", ""),
    "xai": ("ATLAS_XAI_BASE_URL", "xai", "xai-"),
    "deepseek": ("ATLAS_DEEPSEEK_BASE_URL", "deepseek", "sk-"),
    "zai": ("ATLAS_ZAI_BASE_URL", "zai", ""),
    "moonshot": ("ATLAS_MOONSHOT_BASE_URL", "moonshot", "sk-"),
    "minimax": ("ATLAS_MINIMAX_BASE_URL", "minimax", ""),
    "alibaba": ("ATLAS_ALIBABA_BASE_URL", "alibaba", "sk-"),
    "mistral": ("ATLAS_MISTRAL_BASE_URL", "mistral", ""),
    "cohere": ("ATLAS_COHERE_BASE_URL", "cohere", ""),
}
# Paid providers with a separate Anthropic-messages base URL env.
MESSAGES_BASE_ENVS = {
    "deepseek": "ATLAS_DEEPSEEK_MESSAGES_BASE_URL",
    "zai": "ATLAS_ZAI_MESSAGES_BASE_URL",
    "moonshot": "ATLAS_MOONSHOT_MESSAGES_BASE_URL",
    "minimax": "ATLAS_MINIMAX_MESSAGES_BASE_URL",
    "alibaba": "ATLAS_ALIBABA_MESSAGES_BASE_URL",
}
KEY_FILES = {  # relative to ATLAS_DATA_DIR, mirrors proxy/providers.py
    "openrouter": "openrouter_data/openroute_keys.txt",
    "nvidia": "nvda_data/keys.txt",
    "dahl": "dahl_data/keys.txt",
    "inferaft": "inferaft_data/keys.txt",
}


def write_fake_data(data_dir: Path, keys_per_provider: int = 32,
                    runtime_provider: str = "openrouter",
                    runtime_model: str = "mock-model") -> None:
    """Fake keys (never real), runtime selection, prompt override off."""
    (data_dir / "proxy_data").mkdir(parents=True, exist_ok=True)
    (data_dir / "proxy_data" / "runtime_provider.json").write_text(
        json.dumps({"provider": runtime_provider, "model": runtime_model}))
    for name, (_env, _prefix, key_prefix) in PROVIDERS.items():
        rel = KEY_FILES.get(name, f"{name}_data/keys.txt")
        path = data_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(
            f"{key_prefix}parity-fake-{name}-{i:02d}\n"
            for i in range(keys_per_provider)))
        os.chmod(path, 0o600)
    local = data_dir / "local_data"
    local.mkdir(parents=True, exist_ok=True)
    (local / "config.json").write_text(json.dumps({
        "schema_version": 2, "active_source": "custom",
        "custom": {"base_url": "http://127.0.0.1:1/v1",
                   "model": "mock-model", "api_key": ""},
        "managed": {"base_url": "", "model": "",
                    "api_key_ref": "api_keys.txt", "runtime_version": ""}}))


def make_env(mock_port: int, listen_port: int, data_dir: Path,
             extra: dict | None = None) -> dict:
    env = dict(os.environ)
    # Hermetic: strip anything that could point at a real upstream/key.
    for key in list(env):
        if key.startswith(("ATLAS_", "OPENROUTER_", "FORCE_DEFAULT",
                           "SYSTEM_PROMPT_", "LISTEN_")) or key in (
                "KEY_FILE", "FALLBACK_KEY_FILE", "NO_PROXY", "no_proxy",
                "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            del env[key]
    env.update({
        "LISTEN_HOST": "127.0.0.1",
        "LISTEN_PORT": str(listen_port),
        "ATLAS_DATA_DIR": str(data_dir),
        "FORCE_DEFAULT_MODEL": "0",
        "SYSTEM_PROMPT_OVERRIDE_ENABLED": "false",
        "SYSTEM_PROMPT_REINFORCEMENT_ENABLED": "false",
        "LOG_LEVEL": "WARNING",
        "ATLAS_EMPTY_RETRY_BACKOFF_BASE_SECONDS": "0.01",
        "ATLAS_LOCAL_BASE_URL": f"http://127.0.0.1:{mock_port}/local/v1",
        "ATLAS_LOCAL_MODEL": "mock-model",
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    })
    for _name, (env_name, prefix, _kp) in PROVIDERS.items():
        env[env_name] = f"http://127.0.0.1:{mock_port}/{prefix}/v1"
    for name, env_name in MESSAGES_BASE_ENVS.items():
        prefix = PROVIDERS[name][1]
        env[env_name] = f"http://127.0.0.1:{mock_port}/{prefix}-msg"
    if extra:
        env.update(extra)
    return env


def wait_health(port: int, proc: subprocess.Popen, timeout: float = 30.0,
                log_path: Path | None = None) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            tail = ""
            if log_path and log_path.exists():
                tail = log_path.read_text(errors="replace")[-3000:]
            raise RuntimeError(
                f"target exited rc={proc.returncode}\n{tail}")
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/health", timeout=2) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError(f"target on :{port} not healthy in {timeout}s")


class Spawned:
    def __init__(self, name, cmd, env, cwd, port):
        self.name, self.port = name, port
        self.tmp = tempfile.mkdtemp(prefix=f"atlas-parity-{name}-")
        self.log_path = Path(self.tmp) / "target.log"
        self._log = open(self.log_path, "wb")
        self.proc = subprocess.Popen(
            cmd, env=env, cwd=cwd, stdout=self._log,
            stderr=subprocess.STDOUT)
        try:
            wait_health(port, self.proc, log_path=self.log_path)
        except Exception:
            self.stop()
            raise

    @property
    def pid(self):
        return self.proc.pid

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self._log.close()


def spawn_python(repo: Path, mock_port: int, port: int,
                 extra_env: dict | None = None,
                 runtime_provider: str = "openrouter",
                 runtime_model: str = "mock-model") -> Spawned:
    data_dir = Path(tempfile.mkdtemp(prefix="atlas-parity-data-"))
    write_fake_data(data_dir, runtime_provider=runtime_provider,
                    runtime_model=runtime_model)
    env = make_env(mock_port, port, data_dir, extra_env)
    venv_py = repo / ".venv" / "bin" / "python"
    python = str(venv_py) if venv_py.exists() else sys.executable
    return Spawned("python", [python, "-m", "proxy.main"], env, repo, port)


def spawn_rust(repo: Path, mock_port: int, port: int,
               rust_bin: str | None = None, rust_cmd: str | None = None,
               extra_env: dict | None = None,
               runtime_provider: str = "openrouter",
               runtime_model: str = "mock-model") -> Spawned:
    data_dir = Path(tempfile.mkdtemp(prefix="atlas-parity-data-"))
    write_fake_data(data_dir, runtime_provider=runtime_provider,
                    runtime_model=runtime_model)
    env = make_env(mock_port, port, data_dir, extra_env)
    if rust_cmd:
        cmd = shlex.split(rust_cmd.format(port=port, data_dir=data_dir))
    elif rust_bin:
        cmd = [rust_bin]
    else:
        raise ValueError("rust_bin or rust_cmd required")
    return Spawned("rust", cmd, env, repo, port)


def free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
