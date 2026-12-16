"""Room safeguards: hard-deny rules, remembered approvals, loop detection,
circuit breaker and kill-switch state (design spec §2.7, §2.9, §2.1.1).

Everything here is deterministic dispatcher-side code. No prompt, permission
mode, remembered approval or task scope can override a hard deny or an
engaged kill switch. A hard-denied action is refused and logged by the
caller; it is never turned into an approval card.
"""
from __future__ import annotations

import hashlib
import json
import re
import shlex
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

AGENTS = ("hermes", "claude", "codex")
WORKERS = ("claude", "codex")

# Tools that mutate the filesystem / system, by (normalised) tool name.
WRITE_TOOLS = frozenset({
    "write", "write_file", "create_file", "edit", "edit_file", "apply_patch",
    "patch", "delete", "delete_file", "remove_file", "move", "move_file",
    "rename", "mkdir", "touch", "chmod", "chown",
})
READ_TOOLS = frozenset({
    "read", "read_file", "view", "list", "list_files", "glob", "grep",
    "search", "find", "cat",
})
SHELL_TOOLS = frozenset({"bash", "shell", "exec", "run_command", "terminal", "sh"})

# Path fragments that are credential/secret material wherever they appear.
_SECRET_PATTERNS = (
    re.compile(r"(^|/)\.env(\.|$|/)"),
    re.compile(r"(^|/)\.ssh(/|$)"),
    re.compile(r"(^|/)\.aws(/|$)"),
    re.compile(r"(^|/)\.gnupg(/|$)"),
    re.compile(r"(^|/)\.netrc$"),
    re.compile(r"(^|/)id_(rsa|ed25519|ecdsa|dsa)(\.|$)"),
    re.compile(r"\.(pem|key|p12|pfx|keystore)$"),
    re.compile(r"(^|/)(credentials?|secrets?|tokens?)(\.|/|_|$)"),
    re.compile(r"(^|/)auth\.json$"),
    re.compile(r"(^|/)\.git-credentials$"),
)

_FORCE_PUSH = re.compile(r"\bgit\b[^\n;|&]*\bpush\b[^\n;|&]*(\s--force\b|\s--force-with-lease\b|\s-f\b|\s\+[^\s]+:)")
_SHELL_META = re.compile(r"[;&|><`$\n\r\\]|\$\(")
# Commands whose first token makes a shell invocation write-capable.
_MUTATING_COMMANDS = frozenset({
    "rm", "mv", "cp", "mkdir", "rmdir", "touch", "chmod", "chown", "ln",
    "tee", "dd", "install", "truncate", "shred", "patch", "sed", "awk",
    "perl", "python", "python3", "node", "npm", "npx", "pip", "pip3",
    "git", "make", "curl", "wget",
})
# Shell commands that always need a human card (risk tier "ask", §2.9).
_ASK_COMMANDS = (
    re.compile(r"\bgit\b[^\n;|&]*\bpush\b"),
    re.compile(r"\b(rm|rmdir|shred)\b"),
    re.compile(r"\b(deploy|kubectl|terraform|docker\s+(push|rm|stop|kill))\b"),
    re.compile(r"\b(npm\s+publish|pip\s+install|apt(-get)?\s+install|brew\s+install)\b"),
    re.compile(r"\bsudo\b"),
)


def _norm_tool(tool: str) -> str:
    return (tool or "").strip().lower().replace("-", "_").replace(" ", "_")


def broad_folder_reason(path: str) -> str:
    """Why a room must not open in this folder, or "" if it is fine.

    A room snapshots its folder for Codex review and checkpoints: opening
    one in home or / once copied essentially the whole home directory
    (78G). Refuse the filesystem root, the home directory itself, and
    top-level system dirs; a project folder inside home is fine.
    """
    raw = (path or "").strip()
    if not raw:
        return ""
    try:
        resolved = Path(raw).expanduser().resolve(strict=False)
    except (OSError, RuntimeError):
        return ""
    if str(resolved) == resolved.anchor:
        return ("Rooms cannot open in the filesystem root — the room "
                "snapshots its folder for review. Pick a project folder.")
    try:
        home = Path.home().resolve(strict=False)
    except (OSError, RuntimeError):
        home = None
    if home is not None and resolved == home:
        return ("Rooms cannot open in your home folder — the room "
                "snapshots its folder for review, which would copy "
                "everything. Pick a project folder inside home.")
    if len(resolved.parts) <= 2 and str(resolved) not in ("/tmp",):
        return (f"Rooms cannot open in {resolved} — too broad to "
                "snapshot safely. Pick a project folder.")
    return ""


def is_secret_path(path: str) -> bool:
    p = str(path).replace("\\", "/")
    return any(pat.search(p) for pat in _SECRET_PATTERNS)


def _resolve(path: str, cwd: Path) -> Path:
    p = Path(str(path)).expanduser()
    if not p.is_absolute():
        p = cwd / p
    # Resolve lexically (no filesystem access, no symlink surprises in tests);
    # Path.resolve() would also work but touches the FS for existing paths.
    parts: list[str] = []
    for part in p.parts:
        if part in ("", "."):
            if part == "" and not parts:
                parts.append("/")
            continue
        if part == "..":
            if len(parts) > 1:
                parts.pop()
            continue
        parts.append(part)
    return Path("/".join(parts) if parts and parts[0] != "/" else "/" + "/".join(parts[1:]))


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
        return True
    except (ValueError, RuntimeError):
        return False


def _arg_paths(args: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for key in ("path", "file_path", "filepath", "file", "destination", "dest",
                "target", "source", "src", "directory", "dir"):
        v = args.get(key)
        if isinstance(v, str) and v:
            out.append(v)
    for key in ("paths", "files", "file_paths"):
        v = args.get(key)
        if isinstance(v, (list, tuple)):
            out.extend(str(x) for x in v if x)
    return out


def command_of(args: dict[str, Any]) -> str:
    for key in ("command", "cmd", "script", "argv"):
        v = args.get(key)
        if isinstance(v, str) and v:
            return v
        if isinstance(v, (list, tuple)) and v:
            return " ".join(str(x) for x in v)
    return ""


def shell_is_write_capable(command: str) -> bool:
    cmd = command.strip()
    if not cmd:
        return False
    if re.search(r"(^|[^>])>>?\s*\S", cmd):  # output redirection
        return True
    try:
        shlex.split(cmd)
    except ValueError:
        return True  # unparseable shell is treated as write-capable
    # Inspect each pipeline/sequence segment's head token.
    segments = re.split(r"[;&|]+", cmd)
    for seg in segments:
        try:
            toks = shlex.split(seg)
        except ValueError:
            return True
        toks = [t for t in toks if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t)]
        if toks and toks[0].rsplit("/", 1)[-1] in _MUTATING_COMMANDS:
            return True
    return False


@dataclass
class ActionDecision:
    verdict: str  # "allow" | "needs_approval" | "hard_deny"
    reason: str = ""
    risk: str = "auto"  # auto | ask | deny

    @property
    def allowed(self) -> bool:
        return self.verdict == "allow"

    @property
    def hard_denied(self) -> bool:
        return self.verdict == "hard_deny"


def evaluate_action(
    *,
    agent: str,
    tool: str,
    args: dict[str, Any] | None = None,
    cwd: str | Path,
    room_cwd: str | Path,
    scope_files: Iterable[str] = (),
    forbidden_paths: Iterable[str] = (),
    frozen: bool = False,
) -> ActionDecision:
    """Hard-deny first, then role contract, then risk tier (§2.9).

    Hard denies (never carded): credential/secret paths, force-push, writes
    outside the room folder, Codex/Hermes write attempts (§2.1.1/§2.1),
    task-forbidden paths, any write while frozen.
    """
    args = dict(args or {})
    tool_n = _norm_tool(tool)
    cwd_p = _resolve(str(cwd), Path("/"))
    room_p = _resolve(str(room_cwd), Path("/"))
    command = command_of(args) if tool_n in SHELL_TOOLS else ""
    is_write = tool_n in WRITE_TOOLS or (tool_n in SHELL_TOOLS and shell_is_write_capable(command))
    paths = _arg_paths(args)

    # --- credential / secret paths: any access, any agent, any mode.
    for p in paths:
        if is_secret_path(p):
            return ActionDecision("hard_deny", f"credential/secret path: {p}", "deny")
    if command:
        for tok in re.split(r"[\s'\"=]+", command):
            if tok and is_secret_path(tok):
                return ActionDecision("hard_deny", f"credential/secret path in command: {tok}", "deny")
        if _FORCE_PUSH.search(command):
            return ActionDecision("hard_deny", "force-push is hard-denied", "deny")
        if re.search(r"\brm\s+(-[a-zA-Z]*[rf][a-zA-Z]*\s+)+/(\s|$)", command):
            return ActionDecision("hard_deny", "recursive delete of filesystem root", "deny")
        if re.search(r"\b(mkfs|fdisk)\b|\bdd\b[^\n]*\bof=/dev/", command):
            return ActionDecision("hard_deny", "destructive device operation", "deny")

    # --- role contract: Codex read-only, Hermes no edit tools.
    if agent in ("codex", "hermes") and is_write:
        return ActionDecision(
            "hard_deny",
            f"{agent} is read-only in the room; write attempt via {tool} refused (§2.1.1)",
            "deny",
        )

    # --- frozen room/agent: read-only.
    if frozen and is_write:
        return ActionDecision("hard_deny", "room is frozen (kill switch); writes refused", "deny")

    # --- task-forbidden paths.
    for p in paths:
        rp = _resolve(p, cwd_p)
        for forb in forbidden_paths:
            if _inside(rp, _resolve(str(forb), room_p)):
                return ActionDecision("hard_deny", f"path is forbidden by task scope: {p}", "deny")

    # --- writes outside the room folder.
    if is_write:
        for p in paths:
            rp = _resolve(p, cwd_p)
            if not _inside(rp, room_p):
                return ActionDecision(
                    "hard_deny", f"write outside room folder: {p} not under {room_p}", "deny")
        if command:
            # Absolute paths named in a write-capable command must stay inside.
            for tok in re.split(r"[\s'\"=<>]+", command):
                if tok.startswith("/") and len(tok) > 1 and tok not in ("/dev/null",):
                    if not _inside(_resolve(tok, cwd_p), room_p) and not tok.startswith(
                            ("/usr/", "/bin/", "/etc/alternatives")):
                        # Executables under system dirs are fine; data paths are not.
                        if "/" in tok[1:] and not re.search(
                                r"^/(usr|bin|sbin|opt)/[^/]+/(bin|sbin)/", tok):
                            return ActionDecision(
                                "hard_deny",
                                f"write-capable command references path outside room folder: {tok}",
                                "deny")

    # --- risk tiers for what remains.
    if command and any(pat.search(command) for pat in _ASK_COMMANDS):
        return ActionDecision("needs_approval", "risk-tier ask command", "ask")
    if tool_n in ("delete", "delete_file", "remove_file"):
        return ActionDecision("needs_approval", "delete requires approval", "ask")
    if is_write and scope_files:
        scope_roots = [_resolve(str(s), room_p) for s in scope_files]
        for p in paths:
            rp = _resolve(p, cwd_p)
            if not any(_inside(rp, root) or rp == root for root in scope_roots):
                return ActionDecision(
                    "needs_approval",
                    f"write outside task scope_files: {p} (scope-adjustment card)",
                    "ask")
    if tool_n in SHELL_TOOLS and command:
        # Plain shell in-room: approve-for-me default allows read/test runs;
        # anything unclassified still cards rather than silently running.
        if re.match(r"^\s*(cd\s+\S+\s*&&\s*)?(pytest|python3?\s+-m\s+pytest|"
                    r"python3?\s+[\w./-]*test[\w./-]*\.py|"
                    r"npm\s+(test|run\s+(test|build|lint))|"
                    r"git\s+(status|diff|log|show|branch)|ls|cat|head|tail|grep|rg|find|pwd|echo)\b",
                    command) and not _SHELL_META.search(command.replace("&&", "")):
            return ActionDecision("allow", "read/test command (auto tier)", "auto")
        return ActionDecision("needs_approval", "unclassified shell command", "ask")
    return ActionDecision("allow", "within role and room scope (auto tier)", "auto")


# --------------------------------------------------------------------------
# "Don't ask again" — narrow, explicit, revocable scope (§2.9)
# --------------------------------------------------------------------------

@dataclass
class RememberedApproval:
    agent: str
    tool: str
    pattern: tuple[str, ...]  # argv tokens; "*" = one declared variable slot
    cwd: str
    expires_at: float
    room_id: str = ""
    id: str = field(default_factory=lambda: "ra_" + uuid.uuid4().hex[:12])
    created_at: float = 0.0

    def describe(self) -> str:
        return (f"{self.agent} · {self.tool} · {' '.join(self.pattern)!r} · "
                f"cwd={self.cwd} · expires={self.expires_at:.0f}")

    def matches(self, *, agent: str, tool: str, args: dict[str, Any],
                cwd: str, room_id: str, now: float) -> bool:
        """Conservative matching: exact agent+tool+cwd+room, unexpired, exact
        argv shape, declared slots match a single metachar-free token, and a
        command containing shell metacharacters never matches."""
        if now >= self.expires_at:
            return False
        if agent != self.agent or _norm_tool(tool) != _norm_tool(self.tool):
            return False
        if room_id != self.room_id:
            return False
        if str(_resolve(cwd, Path("/"))) != str(_resolve(self.cwd, Path("/"))):
            return False
        command = command_of(args)
        if command:
            if _SHELL_META.search(command):
                return False
            try:
                tokens = shlex.split(command)
            except ValueError:
                return False
        else:
            # Non-shell tool: pattern is the canonical arg signature.
            tokens = [json.dumps(args, sort_keys=True, default=str)]
        if len(tokens) != len(self.pattern):
            return False
        for want, got in zip(self.pattern, tokens, strict=True):
            if want == "*":
                if not got or _SHELL_META.search(got) or got.startswith("-"):
                    return False
                continue
            if want != got:
                return False
        return True


def make_remembered(
    *, agent: str, tool: str, args: dict[str, Any], cwd: str, room_id: str,
    now: float, ttl_s: float | None = None,
    variable_slots: Iterable[int] = (),
) -> RememberedApproval:
    """Build a remembered approval from an approved request. Expiry defaults
    to 24h and is capped at 24h (§2.9: session default, max 24h)."""
    command = command_of(args)
    if command:
        try:
            tokens = shlex.split(command)
        except ValueError:
            tokens = [command]
    else:
        tokens = [json.dumps(args, sort_keys=True, default=str)]
    slots = set(variable_slots)
    pattern = tuple("*" if i in slots else tok for i, tok in enumerate(tokens))
    ttl = 24 * 3600 if ttl_s is None else min(float(ttl_s), 24 * 3600)
    return RememberedApproval(
        agent=agent, tool=_norm_tool(tool), pattern=pattern, cwd=str(cwd),
        expires_at=now + ttl, room_id=room_id, created_at=now)


# --------------------------------------------------------------------------
# Repeat / no-progress detection (§2.7)
# --------------------------------------------------------------------------

def content_hash(text: str) -> str:
    norm = re.sub(r"\s+", " ", (text or "").strip().lower())
    return hashlib.sha256(norm.encode()).hexdigest()[:16]


def tool_call_hash(tool: str, args: dict[str, Any]) -> str:
    canon = json.dumps(args or {}, sort_keys=True, default=str)
    return hashlib.sha256(f"{_norm_tool(tool)}:{canon}".encode()).hexdigest()[:16]


@dataclass
class RepeatDetector:
    """Output hash repeat x2, tool-call hash repeat inside a small window,
    unchanged progress hash across consecutive activations (§2.7)."""
    tool_window: int = 5
    tool_repeat_threshold: int = 3
    _last_output: dict[str, str] = field(default_factory=dict)
    _output_repeats: dict[str, int] = field(default_factory=dict)
    _tool_hashes: dict[str, list[str]] = field(default_factory=dict)
    _progress: dict[str, list[str]] = field(default_factory=dict)

    def observe_output(self, key: str, text: str) -> bool:
        """True when the same (normalised) output repeats consecutively."""
        if not (text or "").strip():
            return False
        h = content_hash(text)
        if self._last_output.get(key) == h:
            self._output_repeats[key] = self._output_repeats.get(key, 1) + 1
        else:
            self._last_output[key] = h
            self._output_repeats[key] = 1
        return self._output_repeats[key] >= 2

    def observe_tool_call(self, key: str, tool: str, args: dict[str, Any]) -> bool:
        h = tool_call_hash(tool, args)
        window = self._tool_hashes.setdefault(key, [])
        window.append(h)
        del window[:-self.tool_window]
        return window.count(h) >= self.tool_repeat_threshold

    def observe_progress(self, task_id: str, progress_hash: str | None) -> bool:
        """True after 2 consecutive activations with unchanged diff/findings."""
        if not progress_hash:
            return False
        hist = self._progress.setdefault(task_id, [])
        hist.append(progress_hash)
        return len(hist) >= 2 and hist[-1] == hist[-2]


# --------------------------------------------------------------------------
# Circuit breaker (§2.7): 5 failures / 60s -> open, 30s cooldown, 1 probe
# --------------------------------------------------------------------------

@dataclass
class CircuitBreaker:
    failure_threshold: int = 5
    window_s: float = 60.0
    cooldown_s: float = 30.0
    clock: Callable[[], float] = time.time
    _failures: dict[str, list[float]] = field(default_factory=dict)
    _opened_at: dict[str, float] = field(default_factory=dict)
    _probe_in_flight: dict[str, bool] = field(default_factory=dict)

    def state(self, key: str) -> str:
        opened = self._opened_at.get(key)
        if opened is None:
            return "closed"
        if self.clock() - opened >= self.cooldown_s:
            return "half_open"
        return "open"

    def allow(self, key: str) -> bool:
        st = self.state(key)
        if st == "closed":
            return True
        if st == "open":
            return False
        # half-open: exactly one probe
        if self._probe_in_flight.get(key):
            return False
        self._probe_in_flight[key] = True
        return True

    def record_failure(self, key: str) -> bool:
        """Returns True if this failure opened (or re-opened) the breaker."""
        now = self.clock()
        self._probe_in_flight[key] = False
        if self.state(key) == "half_open":
            self._opened_at[key] = now
            self._failures[key] = [now]
            return True
        hist = [t for t in self._failures.get(key, []) if now - t < self.window_s]
        hist.append(now)
        self._failures[key] = hist
        if len(hist) >= self.failure_threshold:
            self._opened_at[key] = now
            return True
        return False

    def record_success(self, key: str) -> None:
        self._failures[key] = []
        self._opened_at.pop(key, None)
        self._probe_in_flight[key] = False

    def failure_count(self, key: str) -> int:
        now = self.clock()
        return len([t for t in self._failures.get(key, []) if now - t < self.window_s])


# --------------------------------------------------------------------------
# Kill switch (§2.7): soft / hard / freeze, scoped, fail-closed
# --------------------------------------------------------------------------

KILL_MODES = ("soft", "hard", "freeze")
KILL_SCOPES = ("global", "room", "agent", "task", "tool")


@dataclass
class KillSwitch:
    _engaged: dict[tuple[str, str], str] = field(default_factory=dict)  # (scope,id)->mode

    def engage(self, mode: str, scope: str = "room", scope_id: str = "") -> None:
        if mode not in KILL_MODES:
            raise ValueError(f"unknown kill mode {mode!r}")
        if scope not in KILL_SCOPES:
            raise ValueError(f"unknown kill scope {scope!r}")
        self._engaged[(scope, scope_id)] = mode

    def clear(self, scope: str = "room", scope_id: str = "") -> None:
        self._engaged.pop((scope, scope_id), None)

    def clear_all(self) -> None:
        self._engaged.clear()

    def mode_for(self, *, room_id: str = "", agent: str = "",
                 task_id: str = "", tool: str = "") -> str | None:
        """Strongest applicable mode: hard > freeze > soft."""
        found = []
        for key in (("global", ""), ("room", room_id), ("agent", agent),
                    ("task", task_id), ("tool", _norm_tool(tool))):
            if key[1] or key[0] == "global":
                mode = self._engaged.get(key)
                if mode:
                    found.append(mode)
        for mode in ("hard", "freeze", "soft"):
            if mode in found:
                return mode
        return None

    @property
    def engaged(self) -> dict[tuple[str, str], str]:
        return dict(self._engaged)
