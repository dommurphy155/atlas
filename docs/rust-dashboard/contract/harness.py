#!/usr/bin/env python3
"""Golden contract harness for the Rust dashboard daemon rewrite.

Phase 0 groundwork (see ../SPEC.md, ../PLAN.md). No server code lives here:
this records the Python dashboard's observable contract against a seeded,
fully isolated temp data dir, then replays the same cases against any
implementation (Python in-process today, the Rust daemon via --base-url
later) and diffs status, selected headers and body with volatile fields
masked.

Isolation rules (non-negotiable, see README.md):
  * Fresh temp seed dir per run: HOME, ATLAS_DATA_DIR, DASHBOARD_DATA_DIR,
    ATLAS_ENV_FILE, DASHBOARD_WEB_DIST and XDG dirs all point inside it.
  * ATLAS_PROXY_URL points at a dead loopback port: no live proxy, no keys.
  * The only account is a synthetic admin created in the temp DB; the only
    password/HMAC values are the fixed test strings below. Nothing reads
    the live data dir, live .env or live auth state.
  * Cases are curated in cases.json. Routes that read host/live state that
    cannot be seeded (overview, live/logs, system status, provider
    selection file under the repo data dir, ...) are deliberately NOT
    golden cases yet; they are listed in README.md as deferred.

Usage (from repo root, with the repo venv):
  .venv/bin/python docs/rust-dashboard/contract/harness.py inventory
  .venv/bin/python docs/rust-dashboard/contract/harness.py record
  .venv/bin/python docs/rust-dashboard/contract/harness.py check
  .venv/bin/python docs/rust-dashboard/contract/harness.py seed --dir /tmp/x
  .venv/bin/python docs/rust-dashboard/contract/harness.py check \
      --base-url http://127.0.0.1:18080 --seed-dir /tmp/x

record/check without --base-url run the Python app in-process via
TestClient (lifespan on, so chat/room/operator tables exist). With
--base-url they talk plain HTTP/WebSocket to an already-running server
that was launched against a seed dir from the `seed` subcommand; that is
how the Rust daemon gets checked. Cases are stateful and ordered (login,
create, read back, delete), so the seed must be fresh for every run.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import inspect
import json
import os
import re
import socket
import struct
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
CASES_FILE = HERE / "cases.json"
GOLDEN_FILE = HERE / "golden.json"
ROUTES_JSON = HERE / "routes.json"
ROUTES_MD = HERE / "routes.md"

# Synthetic credentials for the seeded temp DB only. Not secrets: they only
# ever exist inside a throwaway seed dir created by this harness.
TEST_USERNAME = "admin"
TEST_PASSWORD = "Golden-Test-Pw-1"
TEST_HMAC_KEY = "golden-test-hmac-key-not-a-secret"
HOST = "testserver.local"

# ---------------------------------------------------------------------------
# Seed dir
# ---------------------------------------------------------------------------

def seed_env(root: Path) -> dict[str, str]:
    """Environment that pins every dashboard path inside the seed dir."""
    return {
        "HOME": str(root / "home"),
        "XDG_DATA_HOME": str(root / "xdg-data"),
        "XDG_CONFIG_HOME": str(root / "xdg-config"),
        "XDG_CACHE_HOME": str(root / "xdg-cache"),
        "ATLAS_DATA_DIR": str(root / "atlas-data"),
        "DASHBOARD_DATA_DIR": str(root / "dashboard"),
        "ATLAS_ENV_FILE": str(root / ".env"),
        "DASHBOARD_WEB_DIST": str(root / "dist"),
        "DASHBOARD_ALLOWED_HOSTS": "localhost,127.0.0.1,::1,testserver,testserver.local",
        "DASHBOARD_PUBLIC_TLS": "0",
        # Dead port: proxy-backed fields must report unreachable, never
        # read the live proxy.
        "ATLAS_PROXY_URL": "http://127.0.0.1:9",
        "ATLAS_PROXY_LOG": str(root / "proxy.log"),
        "DASHBOARD_AUDIT_HMAC_KEY": TEST_HMAC_KEY,
        # No harness binaries on PATH: agent/harness detection is the
        # deterministic "not installed" shape.
        "PATH": "/usr/bin:/bin",
    }


def create_seed(root: Path, port: int | None = None) -> Path:
    """Create a fresh seed tree. Refuses a non-empty dir: cases are
    stateful, a reused seed would record yesterday's mutations."""
    if root.exists() and any(root.iterdir()):
        raise SystemExit(f"seed dir {root} is not empty; use a fresh dir")
    for rel in ("home/project", "atlas-data", "dashboard", "dist/assets",
                "xdg-data", "xdg-config", "xdg-cache"):
        (root / rel).mkdir(parents=True, exist_ok=True)
    # Synthetic frontend dist: pins SPA fallback + asset serving without
    # depending on the real build output.
    (root / "dist/index.html").write_text(
        "<!doctype html><title>Golden</title><div id=root></div>\n")
    (root / "dist/assets/app.js").write_text("console.log('golden');\n")
    env_lines = "LISTEN_HOST=127.0.0.1\nLISTEN_PORT=8788\n"
    if port is not None:
        # DASHBOARD_PORT must live in the seed .env: config.py reads the
        # env file (seed first, then repo .env) before the process env,
        # so an exported DASHBOARD_PORT alone loses to the repo .env.
        env_lines += f"DASHBOARD_PORT={port}\n"
    (root / ".env").write_text(env_lines)
    return root


def apply_seed_env(root: Path) -> None:
    if any(m == "dashboard" or m.startswith("dashboard.")
           for m in sys.modules):
        raise SystemExit("dashboard already imported before seed env applied")
    os.environ.update(seed_env(root))
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))


def init_seed_db() -> None:
    """Create schema + synthetic admin in the seeded DB.

    Chat/room/operator tables are created by the app lifespan, so the
    in-process transport just enters TestClient; the `seed` subcommand
    (external server) calls the same init functions the lifespan calls.
    The Rust daemon must open this exact DB: same schema is the contract.
    """
    from dashboard.api import db, security
    db.init_db()
    from dashboard.api.services.atlas import store as atlas_store
    from dashboard.api.services.chat import store as chat_store
    from dashboard.api.services.room import store as room_store
    chat_store.init_chat_tables()
    room_store.init_room_tables()
    atlas_store.ensure()
    security.create_admin(TEST_USERNAME, TEST_PASSWORD)


# ---------------------------------------------------------------------------
# Route inventory
# ---------------------------------------------------------------------------

def _walk_routes(routes, prefix=""):
    """Flatten FastAPI routes, expanding _IncludedRouter wrappers.

    Current FastAPI registers included routers lazily; app.routes alone
    shows 20 opaque wrappers. original_router + include_context.prefix
    is the expansion. Plain APIRoute/APIWebSocketRoute pass through, so
    older FastAPI shapes keep working too.
    """
    for route in routes:
        if type(route).__name__ == "_IncludedRouter":
            yield from _walk_routes(
                route.original_router.routes,
                prefix + (route.include_context.prefix or ""))
        else:
            yield prefix, route


# Auth is enforced inside endpoint bodies (require_session/require_csrf
# calls), not via FastAPI dependencies, so classification is derived from
# endpoint source. It is inventory metadata, not proof: the golden cases
# pin the actual 401/403 behaviour for representative routes.
_AUTH_MARKERS = ("require_session", "require_csrf", "rate_limit")


def collect_routes() -> list[dict]:
    from dashboard.api.main import app

    out = []
    for prefix, route in _walk_routes(app.routes):
        endpoint = getattr(route, "endpoint", None)
        path = prefix + getattr(route, "path", "")
        is_ws = "WebSocket" in type(route).__name__
        methods = ["WS"] if is_ws else sorted(getattr(route, "methods", []) or [])
        try:
            source = inspect.getsource(endpoint) if endpoint else ""
        except (OSError, TypeError):
            source = ""
        module = getattr(endpoint, "__module__", "") or ""
        out.append({
            "methods": methods,
            "path": path,
            "name": getattr(route, "name", None),
            "group": module.rsplit(".", 1)[-1] if module else "",
            "endpoint": f"{module}.{getattr(endpoint, '__qualname__', '')}",
            "path_params": re.findall(r"\{(\w+)(?::[^}]+)?\}", path),
            "auth": {m: (m in source) for m in _AUTH_MARKERS},
        })
    return out


def write_inventory(routes: list[dict]) -> None:
    ROUTES_JSON.write_text(json.dumps(
        {"route_count": len(routes), "routes": routes}, indent=2) + "\n")
    lines = [
        "# Dashboard route inventory",
        "",
        "Generated by `harness.py inventory` from the live FastAPI route",
        "table on this branch. Do not hand-edit; regenerate. Auth columns",
        "are derived from endpoint source (`require_session` /",
        "`require_csrf` / `rate_limit` calls), since auth is enforced in",
        "endpoint bodies rather than FastAPI dependencies.",
        "",
        f"Total routes: {len(routes)} "
        f"({sum(1 for r in routes if r['methods'] == ['WS'])} WebSocket).",
        "",
    ]
    groups: dict[str, list[dict]] = {}
    for r in routes:
        groups.setdefault(r["group"], []).append(r)
    for group in sorted(groups):
        lines += [f"## {group}", "",
                  "| Method | Path | Name | Session | CSRF | Rate limit |",
                  "|---|---|---|---|---|---|"]
        for r in groups[group]:
            a = r["auth"]
            lines.append(
                f"| {','.join(r['methods'])} | `{r['path']}` | {r['name']} "
                f"| {'yes' if a['require_session'] else '-'} "
                f"| {'yes' if a['require_csrf'] else '-'} "
                f"| {'yes' if a['rate_limit'] else '-'} |")
        lines.append("")
    ROUTES_MD.write_text("\n".join(lines))


# ---------------------------------------------------------------------------
# Masking volatile values
# ---------------------------------------------------------------------------

_VOLATILE_KEYS = {
    "csrf_token", "token", "session_id", "public_key", "x-request-id",
    "etag", "id_token", "access_token", "refresh_token", "hmac",
    "ip", "user_agent",
}
_TIME_KEYS = re.compile(
    r"(^|_)(at|ts|timestamp|expires|created|updated|selected|last_seen|"
    r"started|finished|retry_after|login_retry_after)($|_)")
_HEX_ID = re.compile(r"^[0-9a-f]{16,}$")
_UUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_PREFIXED_ID = re.compile(r"^(mem|att|room|ses|job)_[0-9a-f]{8,}$")
_ISO_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")


class Masker:
    def __init__(self, seed_root: Path):
        self.seed = str(seed_root)
        self.repo = str(REPO_ROOT)
        try:
            import getpass
            self.os_user = getpass.getuser()
        except Exception:
            self.os_user = ""

    def text(self, value: str) -> str:
        value = value.replace(self.seed, "$SEED").replace(self.repo, "$REPO")
        # Any other absolute temp path that leaked through.
        value = re.sub(r"/tmp/[^\"'\s]+", "$TMP", value)
        # Generated ids embedded in free text (audit detail strings).
        value = re.sub(r"\b[0-9a-f]{32}\b", "$ID", value)
        value = re.sub(r"\bmem_[0-9a-f]{8,}\b", "$ID", value)
        value = re.sub(
            r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
            "$ID", value, flags=re.I)
        # Room digest member order is unstable across runs (see members
        # list handling below); sort the "Members: a=idle, b=idle" line.
        def _sort_members(m):
            parts = sorted(p.strip() for p in m.group(1).split(","))
            return "Members: " + ", ".join(parts)
        value = re.sub(r"Members: ([a-z]+=[a-z]+(?:, [a-z]+=[a-z]+)+)",
                       _sort_members, value)
        return value

    def value(self, key: str, value):
        if isinstance(value, dict):
            return {k: self.value(k, v) for k, v in sorted(value.items())}
        if isinstance(value, list):
            items = [self.value(key, v) for v in value]
            # Room member order is not stable across runs (dict/set
            # iteration in the service); membership is the contract.
            if key == "members" and all(isinstance(i, dict) for i in items):
                items.sort(key=lambda i: json.dumps(i, sort_keys=True))
            return items
        if key in _VOLATILE_KEYS and value not in (None, ""):
            return "$MASKED"
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if _TIME_KEYS.search(key) and value > 1_000_000_000:
                return "$TIME"
            return value
        if isinstance(value, str):
            if key == "username" and self.os_user and value == self.os_user:
                return "$OS_USER"
            if key in ("id", "room_id", "session_id", "sid", "current") and (
                    _HEX_ID.match(value) or _UUID.match(value)
                    or _PREFIXED_ID.match(value)
                    or re.fullmatch(r"[0-9a-f]{8,}", value)):
                return "$ID"
            if _PREFIXED_ID.match(value):
                return "$ID"
            if _ISO_TIME.match(value) and key not in ("generated_at",):
                return "$TIME"
            return self.text(value)
        return value


_HEADER_KEEP = {
    "allow", "cache-control", "content-security-policy", "content-type",
    "cross-origin-embedder-policy", "cross-origin-opener-policy",
    "cross-origin-resource-policy", "etag", "location",
    "permissions-policy", "referrer-policy", "retry-after", "server",
    "vary", "www-authenticate", "x-content-type-options",
    "x-dns-prefetch-control", "x-download-options", "x-frame-options",
    "x-permitted-cross-domain-policies", "x-request-id", "x-xss-protection",
}


def mask_headers(headers, masker: Masker) -> dict:
    """Keep contract headers; drop transport noise (date, content-length,
    content-encoding). Cookie values masked, attributes kept: cookie
    name/flags are contract, the session value is not."""
    out: dict[str, object] = {}
    items = headers.items() if hasattr(headers, "items") else headers
    for name, value in items:
        lname = name.lower()
        if lname == "set-cookie":
            first, _, rest = value.partition(";")
            cookie_name = first.split("=", 1)[0].strip()
            attrs = "; ".join(
                re.sub(r"(?i)^expires=.*", "expires=$TIME", a.strip())
                for a in rest.split(";") if a.strip())
            out.setdefault("set-cookie", []).append(
                f"{cookie_name}=$MASKED" + (f"; {attrs}" if attrs else ""))
        elif lname in _HEADER_KEEP:
            out[lname] = "$MASKED" if lname in ("etag", "x-request-id") \
                else masker.text(value)
    if "set-cookie" in out:
        out["set-cookie"] = sorted(out["set-cookie"])
    return dict(sorted(out.items()))


# ---------------------------------------------------------------------------
# Transports: in-process TestClient, or plain HTTP/WS to a running server
# ---------------------------------------------------------------------------

class Response:
    def __init__(self, status, headers, body: bytes):
        self.status = status
        self.headers = headers  # list[(name, value)]
        self.body = body

    def header(self, name: str):
        for k, v in self.headers:
            if k.lower() == name.lower():
                return v
        return None

    def json(self):
        return json.loads(self.body.decode("utf-8"))


class InProcessTransport:
    """Python app via TestClient, lifespan on. Two cookie jars: anon/auth."""

    def __init__(self):
        from fastapi.testclient import TestClient
        from dashboard.api.main import app
        self._cls = TestClient
        self._app = app
        self.clients = {}
        self._ctx = None

    def __enter__(self):
        init_seed_db()
        for name in ("anon", "auth"):
            client = self._cls(self._app, base_url=f"http://{HOST}",
                               headers={"accept-encoding": "identity"},
                               raise_server_exceptions=False)
            self.clients[name] = client.__enter__()
        return self

    def __exit__(self, *exc):
        for client in self.clients.values():
            client.__exit__(*exc)

    def request(self, client, method, path, json_body=None, raw=None,
                headers=None):
        c = self.clients[client]
        kwargs = {"headers": headers or {}}
        if json_body is not None:
            kwargs["json"] = json_body
        elif raw is not None:
            kwargs["content"] = raw
        r = c.request(method, path, **kwargs)
        # headers.items() folds multiple Set-Cookie into one combined
        # value; get_list below is the authoritative per-cookie form.
        hdrs = [(k, v) for k, v in r.headers.items()
                if k.lower() != "set-cookie"]
        hdrs += [("set-cookie", v) for v in r.headers.get_list("set-cookie")]
        return Response(r.status_code, hdrs, r.content)

    def set_header(self, client, name, value):
        self.clients[client].headers[name] = value

    def websocket(self, client, path, send_frames):
        """Returns (close_code_or_None, [text frames])."""
        from starlette.websockets import WebSocketDisconnect
        c = self.clients[client]
        frames = []
        try:
            with c.websocket_connect(path) as ws:
                for frame in send_frames:
                    ws.send_text(frame)
                    frames.append(ws.receive_text())
            return None, frames
        except WebSocketDisconnect as e:
            return e.code, frames


class HttpTransport:
    """Plain HTTP + minimal stdlib WebSocket client for --base-url runs
    (the Rust daemon). Cookies tracked per jar, like the in-process one."""

    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")
        self.cookies: dict[str, dict[str, str]] = {"anon": {}, "auth": {}}
        self.extra_headers: dict[str, dict[str, str]] = {"anon": {}, "auth": {}}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def set_header(self, client, name, value):
        self.extra_headers[client][name] = value

    def request(self, client, method, path, json_body=None, raw=None,
                headers=None):
        url = self.base + path
        data = None
        hdrs = {"host": HOST, "accept-encoding": "identity",
                "user-agent": "testclient",
                **self.extra_headers[client], **(headers or {})}
        if json_body is not None:
            data = json.dumps(json_body).encode()
            hdrs.setdefault("content-type", "application/json")
        elif raw is not None:
            data = raw.encode() if isinstance(raw, str) else raw
        jar = self.cookies[client]
        if jar:
            hdrs["cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
        req = urllib.request.Request(url, data=data, headers=hdrs,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                status, resp_headers, body = r.status, list(r.headers.items()), r.read()
        except urllib.error.HTTPError as e:
            status, resp_headers, body = e.code, list(e.headers.items()), e.read()
        for name, value in resp_headers:
            if name.lower() == "set-cookie":
                first = value.split(";", 1)[0]
                if "=" in first:
                    k, v = first.split("=", 1)
                    if v:
                        jar[k.strip()] = v.strip()
                    else:
                        jar.pop(k.strip(), None)
        return Response(status, resp_headers, body)

    def websocket(self, client, path, send_frames):
        # Minimal RFC6455 client: handshake, masked text send, frame read.
        from urllib.parse import urlparse
        u = urlparse(self.base)
        sock = socket.create_connection((u.hostname, u.port or 80), timeout=15)
        key = base64.b64encode(os.urandom(16)).decode()
        jar = self.cookies[client]
        lines = [f"GET {path} HTTP/1.1", f"host: {HOST}",
                 "upgrade: websocket", "connection: Upgrade",
                 f"sec-websocket-key: {key}", "sec-websocket-version: 13"]
        if jar:
            lines.append("cookie: " + "; ".join(
                f"{k}={v}" for k, v in jar.items()))
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        head, _, buf = buf.partition(b"\r\n\r\n")
        status = int(head.split(b" ", 2)[1])
        if status != 101:
            sock.close()
            return status, []
        frames = []
        close_code = None

        def read_exact(n):
            nonlocal buf
            while len(buf) < n:
                chunk = sock.recv(4096)
                if not chunk:
                    raise ConnectionError("ws closed")
                buf += chunk
            out, buf = buf[:n], buf[n:]
            return out

        def read_frame():
            b1, b2 = read_exact(2)
            opcode, length = b1 & 0x0F, b2 & 0x7F
            if length == 126:
                length = struct.unpack(">H", read_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", read_exact(8))[0]
            payload = read_exact(length) if length else b""
            return opcode, payload

        try:
            for frame in send_frames:
                payload = frame.encode()
                mask = os.urandom(4)
                header = bytearray([0x81])
                if len(payload) < 126:
                    header.append(0x80 | len(payload))
                elif len(payload) < 65536:
                    header.append(0x80 | 126)
                    header += struct.pack(">H", len(payload))
                else:
                    header.append(0x80 | 127)
                    header += struct.pack(">Q", len(payload))
                masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
                sock.sendall(bytes(header) + mask + masked)
                opcode, payload = read_frame()
                if opcode == 8:
                    close_code = struct.unpack(">H", payload[:2])[0] \
                        if len(payload) >= 2 else 1005
                    break
                frames.append(payload.decode("utf-8", "replace"))
            if not send_frames:
                # Expect an immediate close (unauthenticated upgrade).
                opcode, payload = read_frame()
                if opcode == 8:
                    close_code = struct.unpack(">H", payload[:2])[0] \
                        if len(payload) >= 2 else 1005
        except (ConnectionError, socket.timeout):
            pass
        finally:
            sock.close()
        return close_code, frames


# ---------------------------------------------------------------------------
# Case runner
# ---------------------------------------------------------------------------

def load_cases() -> list[dict]:
    return json.loads(CASES_FILE.read_text())["cases"]


def _substitute(text: str, captures: dict) -> str:
    for name, value in captures.items():
        text = text.replace("{" + name + "}", str(value))
    return text


def _dig(obj, dotted: str):
    for part in dotted.split("."):
        obj = obj[int(part)] if part.isdigit() else obj[part]
    return obj


def diff(expected, actual, path="$") -> list[str]:
    out = []
    if type(expected) is not type(actual) and not (
            isinstance(expected, (int, float))
            and isinstance(actual, (int, float))):
        return [f"{path}: expected {expected!r:.200}, got {actual!r:.200}"]
    if isinstance(expected, dict):
        for key in sorted(set(expected) | set(actual)):
            if key not in expected:
                out.append(f"{path}.{key}: unexpected {actual[key]!r:.200}")
            elif key not in actual:
                out.append(f"{path}.{key}: missing, expected {expected[key]!r:.200}")
            else:
                out += diff(expected[key], actual[key], f"{path}.{key}")
    elif isinstance(expected, list):
        if len(expected) != len(actual):
            out.append(f"{path}: expected {len(expected)} items, "
                       f"got {len(actual)}")
        for i, (e, a) in enumerate(zip(expected, actual)):
            out += diff(e, a, f"{path}[{i}]")
    elif expected != actual:
        out.append(f"{path}: expected {expected!r:.200}, got {actual!r:.200}")
    return out


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def _fresh_seed(args) -> Path:
    if args.seed_dir:
        return create_seed(Path(args.seed_dir))
    return create_seed(Path(tempfile.mkdtemp(prefix="atlas-golden-seed-")))


def _run(args) -> dict:
    if args.base_url:
        if not args.server_seed_dir:
            raise SystemExit("--base-url needs --server-seed-dir (the seed "
                             "dir the server was launched against)")
        seed = Path(args.server_seed_dir)
        if not seed.is_dir():
            raise SystemExit(f"server seed dir {seed} does not exist")
    else:
        seed = _fresh_seed(args)
        apply_seed_env(seed)
    masker = Masker(seed)
    transport = HttpTransport(args.base_url) if args.base_url \
        else InProcessTransport()
    with transport:
        return run_cases(transport, masker, seed)




def run_cases(transport, masker, seed: Path):
    captures = {"seed_home_project": str(seed / "home/project")}
    results = {}
    for case in load_cases():
        cid = case["id"]
        client = case.get("client", "auth")
        if case.get("kind") == "ws":
            path = _substitute(case["path"], captures)
            send = [_substitute(f, captures) for f in case.get("send", [])]
            close_code, frames = transport.websocket(client, path, send)
            # A pre-accept close surfaces as 1008 via TestClient but as
            # an HTTP 403 handshake rejection from a real server
            # (uvicorn/axum). Pin the semantic, not the transport.
            if close_code == 403 and not frames:
                close_code = 1008
            masked = []
            for frame in frames:
                try:
                    masked.append(masker.value("", json.loads(frame)))
                except (ValueError, TypeError):
                    masked.append(masker.text(frame))
            results[cid] = {
                "request": {"kind": "ws", "client": client, "path": path,
                            "send": send},
                "response": {"close_code": close_code, "frames": masked}}
            continue
        path = _substitute(case["path"], captures)
        headers = {k: _substitute(v, captures)
                   for k, v in case.get("headers", {}).items()}
        json_body = case.get("json")
        if json_body is not None:
            json_body = json.loads(_substitute(json.dumps(json_body), captures))
        resp = transport.request(client, case["method"], path,
                                 json_body=json_body, raw=case.get("raw"),
                                 headers=headers)
        for name, dotted in case.get("capture", {}).items():
            captures[name] = _dig(resp.json(), dotted)
        for name, header in case.get("capture_header", {}).items():
            captures[name] = resp.header(header)
        if case.get("set_csrf_header"):
            transport.set_header(client, "x-csrf-token",
                                 captures[case["set_csrf_header"]])
        ctype = (resp.header("content-type") or "").split(";")[0].strip()
        if ctype == "application/json" and resp.body:
            body, body_kind = masker.value("", resp.json()), "json"
        elif ctype.startswith("text/") or ctype in (
                "application/javascript", ""):
            body = masker.text(resp.body.decode("utf-8", "replace"))
            body_kind = "text"
        else:
            body = {"sha256": hashlib.sha256(resp.body).hexdigest(),
                    "bytes": len(resp.body)}
            body_kind = "binary"
        recorded_request = {
            "method": case["method"], "client": client,
            "path": masker.text(path),
            "json": masker.value("", json_body) if json_body else None,
            "raw": case.get("raw"),
            # Captured etags are mtime-derived; pin presence, not value,
            # or every re-record churns golden.json spuriously.
            "headers": ({k: "$MASKED" if k.lower() == "if-none-match"
                         else v for k, v in headers.items()}
                        if headers else None)}
        results[cid] = {
            "request": recorded_request,
            "response": {"status": resp.status,
                         "headers": mask_headers(resp.headers, masker),
                         "body_kind": body_kind, "body": body}}
    return results


def cmd_inventory(args) -> int:
    seed = _fresh_seed(args)
    apply_seed_env(seed)
    routes = collect_routes()
    write_inventory(routes)
    print(f"inventory: {len(routes)} routes -> {ROUTES_JSON.name}, {ROUTES_MD.name}")
    return 0


def cmd_record(args) -> int:
    results = _run(args)
    golden = {
        "meta": {
            "description": "Golden contract responses recorded from the "
                           "Python dashboard against a seeded temp data "
                           "dir. Volatile fields masked ($MASKED/$ID/"
                           "$TIME/$SEED/$REPO/$OS_USER). Replay with "
                           "harness.py check [--base-url ...].",
            "case_count": len(results),
            "seed": "fresh temp dir; synthetic admin; dead proxy port; "
                    "synthetic dist; no harness binaries on PATH",
        },
        "cases": results,
    }
    GOLDEN_FILE.write_text(json.dumps(golden, indent=2, sort_keys=True) + "\n")
    print(f"record: {len(results)} cases -> {GOLDEN_FILE.name}")
    return 0


def cmd_check(args) -> int:
    golden = json.loads(GOLDEN_FILE.read_text())["cases"]
    results = _run(args)
    problems = []
    for cid in sorted(set(golden) | set(results)):
        if cid not in golden:
            problems.append(f"{cid}: not in golden (re-record)")
        elif cid not in results:
            problems.append(f"{cid}: case did not run")
        else:
            for line in diff(golden[cid]["response"],
                             results[cid]["response"]):
                problems.append(f"{cid} {line}")
    if problems:
        print(f"check: FAIL ({len(problems)} diffs)")
        for line in problems[:100]:
            print(" ", line)
        return 1
    print(f"check: OK ({len(results)} cases match golden)")
    return 0


def cmd_seed(args) -> int:
    root = create_seed(Path(args.dir), port=args.port)
    apply_seed_env(root)
    init_seed_db()
    print(f"# Seed ready at {root}")
    print("# Launch the dashboard (Python or Rust) with:")
    for key, value in seed_env(root).items():
        print(f"export {key}={value}")
    print(f"# Synthetic login: {TEST_USERNAME} / {TEST_PASSWORD} "
          "(temp DB only)")
    print("# Then: harness.py check --base-url http://127.0.0.1:<port> "
          f"--server-seed-dir {root}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("inventory", "record", "check"):
        p = sub.add_parser(name)
        p.add_argument("--seed-dir", help="fresh/empty dir to seed "
                                           "(default: temp dir)")
        p.add_argument("--base-url", help="check/record against a running "
                                          "server instead of in-process "
                                          "Python (server must already be "
                                          "launched on a seeded dir)")
        p.add_argument("--server-seed-dir", help="seed dir the --base-url "
                                                 "server was launched "
                                                 "against (from `seed`)")
    p = sub.add_parser("seed")
    p.add_argument("--dir", required=True)
    p.add_argument("--port", type=int, default=18099,
                   help="port written into the seed .env as "
                        "DASHBOARD_PORT (default 18099)")
    args = parser.parse_args(argv)
    return {"inventory": cmd_inventory, "record": cmd_record,
            "check": cmd_check, "seed": cmd_seed}[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
