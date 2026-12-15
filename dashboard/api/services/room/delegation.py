"""Structured delegation envelope — validation, role contract, payloads.

Spec: atlas-multi-agent-room-design.md §2.1/§2.1.1 (roles), §2.5.1
(counters/budget clamping), §2.6 (delegation is a validated tool call,
never prose), §2.9 (hard-deny outranks modes), §2.12 (role prompts live
in adapters.py).

Pure module: no I/O beyond path resolution, no dispatcher state. The
dispatcher (and the ``atlas_delegate`` MCP server) call
:func:`validate_envelope` before anything reaches a worker. Invalid
envelopes are rejected with structured errors that go back to Hermes as
the tool result; nothing malformed is ever dispatched, and there is no
prose-parsing fallback (§2.6 fail-safe: see
:func:`delegation_unavailable_card` + :func:`manual_dispatch`).

Role contract (enforced here, not just prompted):

* ``claude`` — ``implement`` / ``fix`` only. Single writer.
* ``codex`` — ``review`` / ``investigate`` only. Read-only (§2.1.1).
* ``hermes`` — never a delegation assignee for code work; Hermes
  orchestrates. Delegating *to* hermes is rejected.
* ``from`` must be ``hermes`` (tool call) or ``dominic`` (manual
  dispatch). Workers cannot delegate (depth <= 2, §2.7).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

AGENTS = ("hermes", "claude", "codex")
TASK_TYPES = ("implement", "review", "investigate", "fix")

# Assignee role contract: task types each agent may be delegated.
ROLE_CONTRACT: dict[str, frozenset[str]] = {
    "claude": frozenset({"implement", "fix"}),
    "codex": frozenset({"review", "investigate"}),
    "hermes": frozenset(),  # orchestrator; no code, not an assignee
}
DELEGATORS = ("hermes", "dominic")

# Locked defaults (§0.1/§2.5.1/§2.7). The dispatcher passes live chain
# state in; these are only fallbacks.
SOFT_STEP_LIMIT = 12
HARD_STEP_LIMIT = 20
MAX_REVIEW_CYCLES = 3
DEFAULT_MAX_HARNESS_TURNS = 25
HARNESS_TURN_CEILING = 50
DEFAULT_DEADLINE_MIN = 15
DEADLINE_CEILING_MIN = 30
MAX_DELEGATIONS_PER_ACTIVATION = 2

_ENVELOPE_FIELDS = {
    "task_id", "type", "from", "to", "intent", "objective",
    "scope_files", "forbidden_paths", "acceptance_criteria",
    "context_refs", "output_format", "budget", "review",
    "idempotency_key", "state_version", "parent_task_id", "plan_id",
}
_BUDGET_FIELDS = {"max_harness_turns", "max_tokens", "deadline_min"}
_REVIEW_FIELDS = {"reviewer", "max_cycles"}
_CONTEXT_REF_PREFIXES = ("room_msg:", "diff:", "file:", "checkpoint:",
                         "digest:", "task:")

# Hard-deny path shapes (§2.9): a delegation scope may never include
# these, whatever the mode. Component / filename based, conservative.
_HARD_DENY_COMPONENTS = {".git", ".ssh", ".gnupg", ".aws"}
_HARD_DENY_FILENAMES = {"id_rsa", "id_ed25519", "id_ecdsa", ".netrc",
                        "credentials", "authorized_keys"}
_HARD_DENY_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
_SECRET_NAME_RE = re.compile(r"(^|[._-])(secret|credential|password|"
                             r"passwd|token)([._-]|$)", re.IGNORECASE)

_MAX_STR = 4000
_MAX_LIST = 100


@dataclass
class ChainBudget:
    """Live chain counters the envelope is validated against (§2.5.1)."""

    steps_used: int = 0
    soft_limit: int = SOFT_STEP_LIMIT
    hard_limit: int = HARD_STEP_LIMIT
    review_cycles_used: int = 0
    max_review_cycles: int = MAX_REVIEW_CYCLES
    delegations_this_activation: int = 0
    harness_turn_ceiling: int = HARNESS_TURN_CEILING
    deadline_ceiling_min: int = DEADLINE_CEILING_MIN

    @property
    def steps_remaining(self) -> int:
        return max(0, self.hard_limit - self.steps_used)

    @property
    def cycles_remaining(self) -> int:
        return max(0, self.max_review_cycles - self.review_cycles_used)


@dataclass
class ValidationResult:
    ok: bool
    envelope: dict[str, Any] | None = None   # normalised, clamped copy
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    clamped: list[str] = field(default_factory=list)

    def tool_result_text(self) -> str:
        """What Hermes sees as the atlas_delegate tool result."""
        if self.ok:
            env = self.envelope or {}
            lines = [f"Delegation accepted and queued: task "
                     f"{env.get('task_id')} -> {env.get('to')} "
                     f"({env.get('type')})."]
            lines += [f"clamped: {c}" for c in self.clamped]
            lines += [f"warning: {w}" for w in self.warnings]
            return "\n".join(lines)
        lines = ["Delegation REJECTED by Atlas validation. Nothing was "
                 "dispatched. Fix these and call atlas_delegate again:"]
        lines += [f"- {e}" for e in self.errors]
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "envelope": self.envelope,
                "errors": self.errors, "warnings": self.warnings,
                "clamped": self.clamped}


# ---------------------------------------------------------------------------
# Path safety
# ---------------------------------------------------------------------------
def _normalise_rel(path: Any) -> str | None:
    """Normalise a scope path to a clean relative POSIX path, or None."""
    if not isinstance(path, str) or not path.strip():
        return None
    p = path.strip().replace("\\", "/")
    if p.startswith("/") or p.startswith("~") or re.match(r"^[A-Za-z]:", p):
        return None  # absolute paths are never valid scope
    parts: list[str] = []
    for part in p.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return None  # escape attempt; reject, don't resolve away
        parts.append(part)
    if not parts:
        return None
    return "/".join(parts)


def _inside_room(room_cwd: str, rel: str) -> bool:
    """True when rel (already normalised) stays inside room_cwd,
    following symlinks on the existing prefix."""
    try:
        root = Path(room_cwd).resolve()
        target = (root / rel).resolve()
        return target == root or root in target.parents
    except (OSError, RuntimeError):
        return False


def hard_deny_reason(rel: str) -> str | None:
    """§2.9 hard-deny shapes: secrets/VCS internals are never in scope."""
    parts = rel.split("/")
    for part in parts:
        if part in _HARD_DENY_COMPONENTS:
            return f"{rel!r} is inside {part}/ (hard-deny)"
    name = parts[-1].lower()
    if name == ".env" or name.startswith(".env."):
        return f"{rel!r} is an env/secret file (hard-deny)"
    if name in _HARD_DENY_FILENAMES:
        return f"{rel!r} is a credential file (hard-deny)"
    if name.endswith(_HARD_DENY_SUFFIXES):
        return f"{rel!r} looks like a private key (hard-deny)"
    if _SECRET_NAME_RE.search(name):
        return f"{rel!r} looks like a secret file (hard-deny)"
    return None


def _overlaps(a: str, b: str) -> bool:
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def path_in_scope(rel: str, scope_files: list[str],
                  forbidden_paths: list[str]) -> bool:
    """Adapter-side approval check: is this write inside the task scope
    and outside every forbidden path?"""
    norm = _normalise_rel(rel)
    if norm is None or hard_deny_reason(norm):
        return False
    if any(_overlaps(norm, f) for f in forbidden_paths):
        return False
    return any(norm == s or norm.startswith(s + "/") for s in scope_files)


# ---------------------------------------------------------------------------
# Envelope validation
# ---------------------------------------------------------------------------
def _str_list(raw: Any, name: str, errors: list[str], *,
              required: bool = False) -> list[str]:
    if raw is None:
        if required:
            errors.append(f"{name} is required (list of strings)")
        return []
    if not isinstance(raw, list) or len(raw) > _MAX_LIST:
        errors.append(f"{name} must be a list of at most {_MAX_LIST} strings")
        return []
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip() \
                or len(item) > _MAX_STR:
            errors.append(f"{name} entries must be non-empty strings "
                          f"(<= {_MAX_STR} chars)")
            return []
        out.append(item.strip())
    if required and not out:
        errors.append(f"{name} must not be empty")
    return out


def _pos_int(raw: Any, name: str, errors: list[str]) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        errors.append(f"{name} must be a positive integer")
        return None
    return raw


def validate_envelope(raw: Any, *, room_cwd: str,
                      chain: ChainBudget | None = None,
                      delegator: str | None = None) -> ValidationResult:
    """Validate + normalise one delegation envelope (§2.6).

    ``delegator`` overrides/forces the ``from`` field (the MCP server
    passes ``hermes``; manual dispatch passes ``dominic``) so a model
    cannot forge who delegated. Budget values are clamped to the
    remaining chain (§2.5.1) with the clamp recorded, never silently
    honoured above the ceiling.
    """
    chain = chain or ChainBudget()
    errors: list[str] = []
    warnings: list[str] = []
    clamped: list[str] = []

    if not isinstance(raw, dict):
        return ValidationResult(False, errors=[
            "delegation must be an object with typed fields, not prose"])
    unknown = sorted(set(raw) - _ENVELOPE_FIELDS)
    if unknown:
        errors.append(f"unknown field(s): {', '.join(unknown)} "
                      f"(allowed: {', '.join(sorted(_ENVELOPE_FIELDS))})")
    if not room_cwd or not os.path.isdir(room_cwd):
        errors.append("room cwd does not exist; cannot validate scope")

    # -- identity / role contract -------------------------------------
    sender = delegator or raw.get("from") or "hermes"
    if sender not in DELEGATORS:
        errors.append(f"from must be one of {DELEGATORS}; workers cannot "
                      f"delegate (got {sender!r})")
    if delegator and raw.get("from") not in (None, delegator):
        errors.append(f"from is set by Atlas to {delegator!r}; "
                      f"do not supply a different value")
    assignee = raw.get("to")
    if assignee not in AGENTS:
        errors.append(f"to must be one of {AGENTS} (got {assignee!r})")
        assignee = None
    task_type = raw.get("type")
    if task_type not in TASK_TYPES:
        errors.append(f"type must be one of {TASK_TYPES} (got {task_type!r})")
        task_type = None
    if assignee and task_type:
        allowed = ROLE_CONTRACT[assignee]
        if task_type not in allowed:
            if assignee == "hermes":
                errors.append("hermes is the orchestrator and takes no "
                              "delegated code tasks; delegate coding to "
                              "claude and review to codex")
            elif assignee == "codex":
                errors.append(f"codex is read-only (§2.1.1): type must be "
                              f"review|investigate, not {task_type!r}; "
                              f"implementation goes to claude")
            else:
                errors.append(f"claude takes implement|fix, not "
                              f"{task_type!r}; review/investigate go to codex")

    # -- intent / objective / criteria --------------------------------
    intent = raw.get("intent")
    if not isinstance(intent, str) or not intent.strip() \
            or len(intent) > 300:
        errors.append("intent is required: one sentence, <= 300 chars")
        intent = ""
    objective = raw.get("objective")
    if not isinstance(objective, str) or not objective.strip() \
            or len(objective) > _MAX_STR:
        errors.append("objective is required: what done looks like")
        objective = ""
    criteria = _str_list(raw.get("acceptance_criteria"),
                         "acceptance_criteria", errors, required=True)
    output_format = raw.get("output_format") or \
        "summary + files changed + tests run + what was not verified"
    if not isinstance(output_format, str) or len(output_format) > 500:
        errors.append("output_format must be a string <= 500 chars")
        output_format = ""

    # -- scope / forbidden paths --------------------------------------
    raw_scope = _str_list(raw.get("scope_files"), "scope_files", errors,
                          required=(task_type in ("implement", "fix")))
    scope: list[str] = []
    for item in raw_scope:
        norm = _normalise_rel(item)
        if norm is None:
            errors.append(f"scope_files entry {item!r} must be a relative "
                          f"path inside the room folder (no absolute "
                          f"paths, no ..)")
            continue
        deny = hard_deny_reason(norm)
        if deny:
            errors.append(f"scope_files: {deny}")
            continue
        if room_cwd and not _inside_room(room_cwd, norm):
            errors.append(f"scope_files entry {item!r} resolves outside "
                          f"the room folder")
            continue
        if norm not in scope:
            scope.append(norm)
    raw_forbidden = _str_list(raw.get("forbidden_paths"),
                              "forbidden_paths", errors)
    forbidden: list[str] = []
    for item in raw_forbidden:
        norm = _normalise_rel(item)
        if norm is None:
            errors.append(f"forbidden_paths entry {item!r} must be a "
                          f"relative path inside the room folder")
            continue
        if norm not in forbidden:
            forbidden.append(norm)
    for s in scope:
        for f in forbidden:
            if _overlaps(s, f):
                errors.append(f"scope {s!r} overlaps forbidden path "
                              f"{f!r}; narrow one of them")

    # -- context refs ---------------------------------------------------
    refs = _str_list(raw.get("context_refs"), "context_refs", errors)
    for ref in refs:
        if not ref.startswith(_CONTEXT_REF_PREFIXES):
            errors.append(f"context_refs entry {ref!r} must start with "
                          f"one of {_CONTEXT_REF_PREFIXES}")
        elif ref.startswith("file:"):
            norm = _normalise_rel(ref[5:])
            if norm is None or hard_deny_reason(norm) or (
                    room_cwd and not _inside_room(room_cwd, norm)):
                errors.append(f"context_refs entry {ref!r} is not a "
                              f"readable path inside the room folder")

    # -- budget vs remaining chain (§2.5.1) -----------------------------
    if chain.steps_remaining <= 0:
        errors.append(f"room coordination hard limit reached "
                      f"({chain.steps_used}/{chain.hard_limit} steps); "
                      f"no further delegation this chain — escalate to "
                      f"Dominic")
    elif chain.steps_used >= chain.soft_limit:
        warnings.append(f"soft coordination limit passed "
                        f"({chain.steps_used}/{chain.soft_limit}); "
                        f"dispatcher will pause and ask Dominic")
    if chain.delegations_this_activation >= MAX_DELEGATIONS_PER_ACTIVATION:
        errors.append(f"fan-out cap: at most "
                      f"{MAX_DELEGATIONS_PER_ACTIVATION} delegations per "
                      f"Hermes activation (§2.7)")

    budget_raw = raw.get("budget") or {}
    if not isinstance(budget_raw, dict):
        errors.append("budget must be an object")
        budget_raw = {}
    unknown_b = sorted(set(budget_raw) - _BUDGET_FIELDS)
    if unknown_b:
        errors.append(f"unknown budget field(s): {', '.join(unknown_b)}")
    turns = budget_raw.get("max_harness_turns", DEFAULT_MAX_HARNESS_TURNS)
    turns = _pos_int(turns, "budget.max_harness_turns", errors)
    if turns is not None and turns > chain.harness_turn_ceiling:
        clamped.append(f"budget.max_harness_turns {turns} -> "
                       f"{chain.harness_turn_ceiling} (ceiling; a task "
                       f"budget never overrides the room chain)")
        turns = chain.harness_turn_ceiling
    deadline = budget_raw.get("deadline_min", DEFAULT_DEADLINE_MIN)
    deadline = _pos_int(deadline, "budget.deadline_min", errors)
    if deadline is not None and deadline > chain.deadline_ceiling_min:
        clamped.append(f"budget.deadline_min {deadline} -> "
                       f"{chain.deadline_ceiling_min} (ceiling)")
        deadline = chain.deadline_ceiling_min
    max_tokens = budget_raw.get("max_tokens")
    if max_tokens is not None:
        max_tokens = _pos_int(max_tokens, "budget.max_tokens", errors)
        if max_tokens is not None:
            # Token limits are warn-only in v1 (locked decision 3).
            warnings.append("budget.max_tokens is warn-only in v1; "
                            "ledger records usage, no hard token stop")

    # -- review block ---------------------------------------------------
    review_raw = raw.get("review")
    review: dict[str, Any] | None = None
    if review_raw is not None:
        if not isinstance(review_raw, dict):
            errors.append("review must be an object {reviewer, max_cycles}")
        else:
            unknown_r = sorted(set(review_raw) - _REVIEW_FIELDS)
            if unknown_r:
                errors.append(f"unknown review field(s): "
                              f"{', '.join(unknown_r)}")
            reviewer = review_raw.get("reviewer", "codex")
            if reviewer != "codex":
                errors.append("review.reviewer must be codex (the "
                              "read-only reviewer role)")
            if assignee != "claude":
                errors.append("review only applies to claude coding tasks")
            cycles = review_raw.get("max_cycles", MAX_REVIEW_CYCLES)
            cycles = _pos_int(cycles, "review.max_cycles", errors)
            if cycles is not None:
                if chain.cycles_remaining <= 0:
                    errors.append("review cycle budget exhausted "
                                  f"({chain.review_cycles_used}/"
                                  f"{chain.max_review_cycles}); escalate "
                                  f"instead of another cycle")
                elif cycles > chain.cycles_remaining:
                    clamped.append(f"review.max_cycles {cycles} -> "
                                   f"{chain.cycles_remaining} (remaining "
                                   f"cycles)")
                    cycles = chain.cycles_remaining
            review = {"reviewer": "codex", "max_cycles": cycles}

    if errors:
        return ValidationResult(False, errors=errors, warnings=warnings,
                                clamped=clamped)

    task_id = raw.get("task_id")
    if not isinstance(task_id, str) or not re.match(
            r"^t_[A-Za-z0-9_-]{4,64}$", task_id or ""):
        task_id = "t_" + uuid.uuid4().hex[:16]
    idem = raw.get("idempotency_key")
    if not isinstance(idem, str) or not idem.strip() or len(idem) > 200:
        idem = hashlib.sha256(json.dumps(
            {"task": task_id, "to": assignee, "intent": intent.strip(),
             "ts": int(time.time())}, sort_keys=True).encode()).hexdigest()[:32]

    envelope = {
        "task_id": task_id,
        "type": task_type,
        "from": sender,
        "to": assignee,
        "intent": intent.strip(),
        "objective": objective.strip(),
        "scope_files": scope,
        "forbidden_paths": forbidden,
        "acceptance_criteria": criteria,
        "context_refs": refs,
        "output_format": output_format.strip(),
        "budget": {"max_harness_turns": turns,
                   "max_tokens": max_tokens,
                   "deadline_min": deadline},
        "review": review,
        "idempotency_key": idem,
        "state_version": 0,
        "parent_task_id": raw.get("parent_task_id")
        if isinstance(raw.get("parent_task_id"), str) else None,
        "plan_id": raw.get("plan_id")
        if isinstance(raw.get("plan_id"), str) else None,
    }
    return ValidationResult(True, envelope=envelope, warnings=warnings,
                            clamped=clamped)


# ---------------------------------------------------------------------------
# Plan card (§2.6) — persists outside agent context
# ---------------------------------------------------------------------------
@dataclass
class PlanItem:
    id: str
    title: str
    owner: str
    kind: str = ""                 # optional task type for role check
    depends_on: list[str] = field(default_factory=list)
    status: str = "pending"        # pending|in_progress|done|blocked

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "title": self.title, "owner": self.owner,
                "kind": self.kind, "depends_on": list(self.depends_on),
                "status": self.status}


@dataclass
class PlanCard:
    plan_id: str
    title: str
    items: list[PlanItem]
    auto_proceed: bool = True      # locked decision 2; configurable
    created_by: str = "hermes"

    def to_card(self) -> dict[str, Any]:
        return {"kind": "plan", "plan_id": self.plan_id,
                "title": self.title, "auto_proceed": self.auto_proceed,
                "created_by": self.created_by,
                "items": [i.to_dict() for i in self.items]}


def validate_plan(raw: Any) -> tuple[PlanCard | None, list[str]]:
    """Validate a Hermes plan before it is posted/dispatches from it."""
    errors: list[str] = []
    if not isinstance(raw, dict):
        return None, ["plan must be an object {title, items[]}"]
    title = raw.get("title")
    if not isinstance(title, str) or not title.strip() or len(title) > 300:
        errors.append("plan.title is required (<= 300 chars)")
        title = ""
    raw_items = raw.get("items")
    if not isinstance(raw_items, list) or not raw_items \
            or len(raw_items) > 20:
        return None, errors + ["plan.items must be a list of 1-20 items"]
    items: list[PlanItem] = []
    ids: set[str] = set()
    for n, entry in enumerate(raw_items):
        if not isinstance(entry, dict):
            errors.append(f"plan.items[{n}] must be an object")
            continue
        item_id = entry.get("id") or f"p{n + 1}"
        if not isinstance(item_id, str) or item_id in ids:
            errors.append(f"plan.items[{n}].id must be unique")
            continue
        ids.add(item_id)
        owner = entry.get("owner")
        if owner not in AGENTS:
            errors.append(f"plan item {item_id!r}: owner must be one of "
                          f"{AGENTS}")
            owner = "hermes"
        kind = entry.get("kind") or ""
        if kind:
            if kind not in TASK_TYPES:
                errors.append(f"plan item {item_id!r}: kind must be one "
                              f"of {TASK_TYPES}")
            elif owner in ROLE_CONTRACT and \
                    kind not in ROLE_CONTRACT[owner] and owner != "hermes":
                errors.append(f"plan item {item_id!r}: {owner} cannot "
                              f"own a {kind} item (role contract)")
            elif owner == "hermes" and kind in TASK_TYPES:
                errors.append(f"plan item {item_id!r}: hermes does not "
                              f"do {kind} work; assign claude/codex")
        title_i = entry.get("title")
        if not isinstance(title_i, str) or not title_i.strip():
            errors.append(f"plan item {item_id!r}: title is required")
            title_i = ""
        deps = entry.get("depends_on") or []
        if not isinstance(deps, list) or not all(
                isinstance(d, str) for d in deps):
            errors.append(f"plan item {item_id!r}: depends_on must be "
                          f"a list of item ids")
            deps = []
        items.append(PlanItem(id=item_id, title=title_i.strip(),
                              owner=owner, kind=kind, depends_on=deps))
    for item in items:
        for dep in item.depends_on:
            if dep not in ids:
                errors.append(f"plan item {item.id!r} depends on unknown "
                              f"item {dep!r}")
            if dep == item.id:
                errors.append(f"plan item {item.id!r} depends on itself")
    # Cycle check (iterative DFS).
    graph = {i.id: i.depends_on for i in items}
    visiting, done = set(), set()

    def visit(node: str) -> bool:
        if node in done:
            return True
        if node in visiting:
            return False
        visiting.add(node)
        ok = all(visit(d) for d in graph.get(node, []) if d in graph)
        visiting.discard(node)
        done.add(node)
        return ok

    if not all(visit(i.id) for i in items):
        errors.append("plan dependencies contain a cycle")
    if errors:
        return None, errors
    plan_id = raw.get("plan_id")
    if not isinstance(plan_id, str) or not plan_id:
        plan_id = "plan_" + uuid.uuid4().hex[:12]
    return PlanCard(plan_id=plan_id, title=title.strip(), items=items,
                    auto_proceed=bool(raw.get("auto_proceed", True)),
                    created_by=str(raw.get("created_by") or "hermes")), []


# ---------------------------------------------------------------------------
# Worker payloads: accept-ack / blocked / done / verdict (§2.6)
# ---------------------------------------------------------------------------
def _payload_errors(raw: Any, required: dict[str, type]) -> list[str]:
    if not isinstance(raw, dict):
        return ["payload must be an object"]
    errors = []
    for name, typ in required.items():
        value = raw.get(name)
        if value is None or (typ is str and (not isinstance(value, str)
                                             or not value.strip())):
            errors.append(f"{name} is required")
        elif typ is list and not isinstance(value, list):
            errors.append(f"{name} must be a list")
    return errors


def validate_accept_ack(raw: Any) -> list[str]:
    """Worker's first output: confirms scope/budget or objects."""
    errors = _payload_errors(raw, {"task_id": str})
    if isinstance(raw, dict):
        if not isinstance(raw.get("accepted"), bool):
            errors.append("accepted must be true or false")
        if raw.get("accepted") is False and not str(
                raw.get("objection") or "").strip():
            errors.append("a refused ack must carry an objection "
                          "(what is wrong with scope/budget)")
    return errors


def validate_blocked(raw: Any) -> list[str]:
    return _payload_errors(raw, {"task_id": str, "blocker": str,
                                 "needs": str, "from_whom": str})


def validate_done(raw: Any) -> list[str]:
    """Done is a claim: summary, files, diff ref, tests, unverified."""
    errors = _payload_errors(raw, {
        "task_id": str, "summary": str, "files_changed": list,
        "tests_run": list, "not_verified": list})
    if isinstance(raw, dict):
        for entry in raw.get("tests_run") or []:
            if not isinstance(entry, dict) or not entry.get("command") \
                    or entry.get("result") not in ("pass", "fail",
                                                   "not_run"):
                errors.append("tests_run entries must be "
                              "{command, result: pass|fail|not_run}")
                break
    return errors


_SEVERITIES = ("critical", "high", "medium", "low")
_EVIDENCE_RE = re.compile(r"^[^:\s]+:\d+([:-]\d+)?$")


def validate_verdict(raw: Any) -> list[str]:
    """Codex verdict: pass|fail, findings by severity with file:line
    evidence; fail must be actionable (§2.6)."""
    errors = _payload_errors(raw, {"task_id": str, "verdict": str,
                                   "findings": list})
    if not isinstance(raw, dict):
        return errors
    verdict = raw.get("verdict")
    if verdict not in ("pass", "fail"):
        errors.append("verdict must be pass or fail")
    findings = raw.get("findings") or []
    if verdict == "fail" and not findings:
        errors.append("a fail verdict must carry at least one finding")
    for n, finding in enumerate(findings):
        if not isinstance(finding, dict):
            errors.append(f"findings[{n}] must be an object")
            continue
        if finding.get("severity") not in _SEVERITIES:
            errors.append(f"findings[{n}].severity must be one of "
                          f"{_SEVERITIES}")
        if not str(finding.get("summary") or "").strip():
            errors.append(f"findings[{n}].summary is required")
        evidence = str(finding.get("evidence") or "")
        if not _EVIDENCE_RE.match(evidence):
            errors.append(f"findings[{n}].evidence must be file:line "
                          f"(got {evidence!r})")
        if verdict == "fail" and not str(
                finding.get("fix") or "").strip():
            errors.append(f"findings[{n}].fix is required on fail "
                          f"(fail must be actionable)")
    return errors


# ---------------------------------------------------------------------------
# Fail-safe (§2.6): delegation tool unavailable -> card + manual dispatch.
# Never prose parsing.
# ---------------------------------------------------------------------------
def delegation_unavailable_card(reason: str,
                                plan_text: str = "") -> dict[str, Any]:
    return {
        "kind": "system_note",
        "subtype": "delegation_unavailable",
        "title": "Delegation unavailable",
        "body": ("Hermes could not issue a validated delegation "
                 f"({reason}). Nothing was dispatched from prose. "
                 "Dispatch manually or confirm a dispatcher-drafted "
                 "task."),
        "plan_text": plan_text[:_MAX_STR],
        "actions": ["manual_dispatch", "retry_hermes", "stop"],
        "needs_human": True,
    }


def manual_dispatch(raw: Any, *, room_cwd: str,
                    chain: ChainBudget | None = None) -> ValidationResult:
    """Dominic dispatching by hand (fail-safe path / direct @worker
    task). Same validation; ``from`` is forced to dominic."""
    return validate_envelope(raw, room_cwd=room_cwd, chain=chain,
                             delegator="dominic")


# ---------------------------------------------------------------------------
# atlas_delegate tool schema (typed arguments for the MCP surface)
# ---------------------------------------------------------------------------
ATLAS_DELEGATE_TOOL: dict[str, Any] = {
    "name": "atlas_delegate",
    "description": (
        "Delegate one structured task to a room worker. This tool call "
        "is the ONLY way work is dispatched: prose never dispatches. "
        "claude takes implement|fix (single writer); codex takes "
        "review|investigate (read-only). Atlas validates scope paths, "
        "role contract and budget before dispatch; a validation error "
        "comes back as the tool result and nothing is dispatched — "
        "fix the arguments and call again (bounded retries)."),
    "inputSchema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["to", "type", "intent", "objective",
                     "acceptance_criteria"],
        "properties": {
            "to": {"type": "string", "enum": ["claude", "codex"],
                   "description": "Assignee. claude=implement/fix, "
                                  "codex=review/investigate."},
            "type": {"type": "string", "enum": list(TASK_TYPES)},
            "intent": {"type": "string", "maxLength": 300,
                       "description": "One sentence."},
            "objective": {"type": "string",
                          "description": "What done looks like."},
            "scope_files": {
                "type": "array", "items": {"type": "string"},
                "description": "Relative paths inside the room folder "
                               "the worker may touch. Required for "
                               "implement/fix."},
            "forbidden_paths": {"type": "array",
                                "items": {"type": "string"}},
            "acceptance_criteria": {
                "type": "array", "items": {"type": "string"},
                "minItems": 1},
            "context_refs": {
                "type": "array", "items": {"type": "string"},
                "description": "room_msg:|diff:|file:|checkpoint:|"
                               "digest:|task: references."},
            "output_format": {"type": "string"},
            "budget": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "max_harness_turns": {"type": "integer",
                                          "minimum": 1},
                    "max_tokens": {"type": "integer", "minimum": 1},
                    "deadline_min": {"type": "integer", "minimum": 1},
                }},
            "review": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "reviewer": {"type": "string", "enum": ["codex"]},
                    "max_cycles": {"type": "integer", "minimum": 1,
                                   "maximum": MAX_REVIEW_CYCLES},
                }},
            "parent_task_id": {"type": "string"},
            "plan_id": {"type": "string"},
            "idempotency_key": {"type": "string"},
        },
    },
}
