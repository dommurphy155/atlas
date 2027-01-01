"""Smart brain router v1 — Auto-Free by default, never silently spend.

Hard gates, in order, for every candidate provider/model:

1. configured — enabled key, keyless provider, or reachable local model
2. chat-usable — catalogue tasks/modalities say ordinary chat
3. tool evidence — catalogue advertises tools, a cached probe passed,
   or evidence is *unknown* (probe-eligible, ranked below proven).
   Positive evidence AGAINST tools excludes the candidate outright.
4. context — a *known* context below the lane need excludes; unknown
   context is allowed but ranked down (several catalogues publish no
   context at all, and excluding them would kill local models).
5. cooldown — recent 429/failure cooldown from route telemetry
6. budget/policy — Auto-Free admits only verified-free/keyless/local.
   Unknown pricing is its own state and is NEVER treated as free.
   Paid candidates stop at the paid boundary: the chain reports them
   separately and the loop must ask (card) before spending. Auto-Best
   (explicit opt-in) admits paid only for allowlisted providers with
   live consent, inside per-turn and per-day caps.

Scoring is lexicographic: policy class → tool reliability → lane fit
(voice = fast/small, planner = capable/context) → latency telemetry →
context → quota pressure → cost. The catalogue's own rank order
(``score_hint``/list position) is the capability signal; we do not
invent a second quality model.
"""
from __future__ import annotations

import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import store as atlas_store

LANES = ("voice", "planner")

# Voice-lane exclusions (Dominic, dogfood 2026-12-30): GLM is 100%
# not the voice brain — it answered voice turns when the frontend
# never sent lane=voice, and it is a slow planner-class model. The
# same goes for other planner-class shapes: reasoning/thinking
# variants and >=100B models. These are hard gates for the voice
# lane only, and they beat a session pin (the pin is reported
# excluded, never silently swapped). Planner lane is untouched.
_VOICE_EXCLUDED_RE = re.compile(
    r"(glm|thinking|reasoner|deepseek-r1|-ultra\b|550b|405b)", re.I)
_VOICE_BIG_PARAMS_RE = re.compile(r"(\d{3,})b\b", re.I)
# Fast-lane name hints: small/fast variants rank ahead of generic
# models at equal reliability, before latency telemetry exists.
_VOICE_FAST_RE = re.compile(
    r"(lightning|flash|nemotron|mini|small|nano|turbo|instant|fast)",
    re.I)


def voice_excluded_reason(model: str) -> str:
    """Why ``model`` may not be the voice brain, or "" if allowed."""
    name = model or ""
    if _VOICE_EXCLUDED_RE.search(name):
        return ("excluded from voice lane: GLM/planner-class model "
                "(voice needs the fastest tool-capable free lane)")
    m = _VOICE_BIG_PARAMS_RE.search(name)
    if m and int(m.group(1)) >= 100:
        return (f"excluded from voice lane: {m.group(1)}B planner-class "
                "model is too slow for a call")
    return ""
# Minimum known context per lane. Voice turns are short; planner turns
# carry tool results + memory + history.
LANE_MIN_CONTEXT = {"voice": 8_000, "planner": 32_000}

# Provider preference inside a policy class when everything else ties:
# keyless first for voice (no quota burn), proven free lanes for
# planner, local always available offline. This is a tie-breaker only.
# Dahl/Inferaft are credits/plan (paid) lanes: they are deliberately
# absent here so Auto-Free never prefers them as free candidates.
# They still reach the paid boundary via their paid catalogue rows.
_PROVIDER_ORDER = {
    "voice": ("kilo", "groq", "openrouter", "nvidia", "local"),
    "planner": ("openrouter", "nvidia", "groq", "kilo", "local"),
}
# Paid-tier slugs for a pinned model absent from every catalogue:
# the credits lanes plus the model makers.
_PAID_TIER_PROVIDERS = frozenset({
    "dahl", "inferaft", "openai", "anthropic", "google", "xai",
    "deepseek", "zai", "moonshot", "minimax", "alibaba", "mistral",
    "cohere",
})


@dataclass
class Candidate:
    provider: str
    model: str
    tier: str = "free"            # free | no_api_key | paid | local
    cost_class: str = "free"      # free | keyless | local | paid | unknown
    prompt_price: float | None = None      # $/token, None = unknown
    completion_price: float | None = None
    context_length: int = 0                # 0 = unknown
    tool_evidence: str = "unknown"         # yes | no | unknown
    score_hint: float = 0.0
    catalogue_rank: int = 999
    modalities: list[str] = field(default_factory=list)
    reason: str = ""
    excluded: str = ""                     # gate that excluded it, if any

    @property
    def key(self) -> str:
        return f"{self.provider}/{self.model}"

    @property
    def cost_label(self) -> str:
        return {
            "free": "Free",
            "keyless": "Free · no key",
            "local": "Local · free",
            "paid": "Paid",
            "unknown": "Price unknown",
        }.get(self.cost_class, self.cost_class)

    @property
    def is_paid_boundary(self) -> bool:
        return self.cost_class in ("paid", "unknown")

    def estimate_cost(self, input_tokens: int, output_tokens: int) -> float | None:
        """USD estimate, or None when pricing is unknown (never fake $0
        for a paid/unknown candidate; verified-free is genuinely 0)."""
        if self.cost_class in ("free", "keyless", "local"):
            return 0.0
        if self.prompt_price is None or self.completion_price is None:
            return None
        return (input_tokens * self.prompt_price
                + output_tokens * self.completion_price)

    def public(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "tier": self.tier,
            "cost_class": self.cost_class,
            "cost_label": self.cost_label,
            "reason": self.reason or self.excluded,
            "available": not self.excluded,
            "context_length": self.context_length,
            "tool_evidence": self.tool_evidence,
        }


@dataclass
class BrainChoice:
    lane: str
    policy: str
    chain: list[Candidate] = field(default_factory=list)
    paid_boundary: Candidate | None = None
    excluded: list[Candidate] = field(default_factory=list)
    kill_switch: bool = False
    reason: str = ""

    @property
    def selected(self) -> Candidate | None:
        return self.chain[0] if self.chain else None

    def public(self) -> dict[str, Any]:
        sel = self.selected
        return {
            "provider": sel.provider if sel else "",
            "model": sel.model if sel else "",
            "tier": sel.tier if sel else "",
            "cost_label": sel.cost_label if sel else "",
            "cost_class": sel.cost_class if sel else "",
            "reason": (sel.reason if sel else self.reason),
            "available": sel is not None,
            "lane": self.lane,
            "policy": self.policy,
            "kill_switch": self.kill_switch,
            "chain": [c.public() for c in self.chain],
            "paid_boundary": (self.paid_boundary.public()
                              if self.paid_boundary else None),
        }


def _classify_cost(provider_tier: str, item: dict[str, Any]) -> tuple[str, float | None, float | None]:
    """(cost_class, prompt_price, completion_price).

    The catalogue's ``is_free`` is only trusted when pricing was
    actually published (``pricing_known``) — a missing price defaults
    to 0.0 upstream and must not read as free.
    """
    pricing_known = bool(item.get("pricing_known"))
    prompt = float(item.get("prompt_price") or 0.0) if pricing_known else None
    completion = float(item.get("completion_price") or 0.0) if pricing_known else None
    if provider_tier == "local":
        return "local", 0.0, 0.0
    if item.get("paid") or provider_tier == "paid":
        # A paid-tier provider is paid even when a model row claims $0
        # (free-quota paid providers bill beyond quota).
        return "paid", prompt, completion
    if pricing_known and prompt == 0.0 and completion == 0.0:
        return ("keyless" if provider_tier == "no_api_key" else "free"), 0.0, 0.0
    if pricing_known and (prompt or completion):
        # Priced model on a free-tier provider (e.g. OpenRouter
        # non-:free) counts as paid.
        return "paid", prompt, completion
    return "unknown", None, None


def _tool_evidence(item: dict[str, Any], provider: str, model: str) -> str:
    route = atlas_store.route_state(provider, model)
    probe_ok = int(route.get("probe_ok", -1))
    probe_at = int(route.get("probe_at", 0))
    if probe_ok >= 0 and time.time() - probe_at < 7 * 86400:
        return "yes" if probe_ok else "no"
    # Telemetry: a model that has actually completed tool turns for us
    # is proven; repeated tool-parse failures are evidence against.
    if int(route.get("successes", 0)) > 0 and int(route.get("tool_failures", 0)) == 0:
        return "yes"
    if int(route.get("tool_failures", 0)) >= 3:
        return "no"
    tc = item.get("tool_calling")
    if tc is True:
        return "yes"
    if tc is False:
        return "no"
    return "unknown"


def candidate_from_catalogue(provider: str, provider_tier: str,
                             item: dict[str, Any], rank: int) -> Candidate:
    model = str(item.get("id") or "")
    cost_class, prompt, completion = _classify_cost(provider_tier, item)
    return Candidate(
        provider=provider,
        model=model,
        tier=provider_tier,
        cost_class=cost_class,
        prompt_price=prompt,
        completion_price=completion,
        context_length=int(item.get("context_length") or 0),
        tool_evidence=_tool_evidence(item, provider, model),
        score_hint=float(item.get("score_hint") or 0.0),
        catalogue_rank=rank,
        modalities=[str(m).lower() for m in item.get("modalities") or []],
    )


def gather_candidates(
    *,
    provider_rows: list[dict[str, Any]] | None = None,
    catalogue_fn: Callable[[str], dict[str, Any]] | None = None,
    local_settings_fn: Callable[[], dict[str, Any]] | None = None,
) -> tuple[list[Candidate], list[Candidate]]:
    """(configured candidates, excluded-with-reason) from live services.

    Injectable seams keep tests off the network. Only providers passing
    the configured gate have their catalogue read at all — a paid
    provider with no key is never fetched, and an unconfigured free
    provider costs no request.
    """
    if provider_rows is None:
        from .. import key_service
        provider_rows = key_service.provider_catalogue()
    if catalogue_fn is None:
        from .. import model_service
        catalogue_fn = lambda p: model_service.catalogue(p, free_only=True)  # noqa: E731
    candidates: list[Candidate] = []
    excluded: list[Candidate] = []

    rows = list(provider_rows)
    # Local is not a keypool provider; synthesise its row from settings.
    local_row = {"key": "local", "tier": "local", "requires_key": False,
                 "enabled": 0}
    if not any(r.get("key") == "local" for r in rows):
        rows.append(local_row)

    for row in rows:
        provider = str(row.get("key") or "")
        tier = str(row.get("tier") or "free")
        if not provider:
            continue
        if provider == "local":
            if local_settings_fn is None:
                from .. import config_service
                local_settings_fn = config_service.local_settings
            try:
                local = local_settings_fn() or {}
            except Exception:  # noqa: BLE001
                local = {}
            if not (local.get("base_url") or local.get("model")):
                excluded.append(Candidate(
                    provider="local", model=str(local.get("model") or ""),
                    tier="local", cost_class="local",
                    excluded="no local model configured"))
                continue
            cat = catalogue_fn("local")
            items = cat.get("models") or []
            if not cat.get("ok") or not items:
                excluded.append(Candidate(
                    provider="local", model=str(local.get("model") or ""),
                    tier="local", cost_class="local",
                    excluded="local endpoint unreachable"))
                continue
            for rank, item in enumerate(items):
                candidates.append(candidate_from_catalogue(
                    "local", "local", item, rank))
            continue
        requires_key = bool(row.get("requires_key"))
        enabled = int(row.get("enabled") or 0)
        if requires_key and enabled <= 0:
            excluded.append(Candidate(
                provider=provider, model="", tier=tier,
                cost_class="paid" if tier == "paid" else "unknown",
                excluded="no enabled key configured"))
            continue
        cat = catalogue_fn(provider)
        items = cat.get("models") or []
        if not items:
            excluded.append(Candidate(
                provider=provider, model="", tier=tier,
                cost_class="paid" if tier == "paid" else "unknown",
                excluded="model catalogue empty or unavailable"))
            continue
        for rank, item in enumerate(items):
            if not item.get("id"):
                continue
            candidates.append(candidate_from_catalogue(
                provider, tier, item, rank))
    return candidates, excluded


def _gate(candidate: Candidate, lane: str, settings: dict[str, str],
          usage: dict[str, Any], now: float) -> str:
    """Exclusion reason, or "" when the candidate passes every hard gate
    that does not depend on the paid policy (handled by the caller)."""
    if not candidate.model:
        return "no model"
    modalities = set(candidate.modalities)
    if modalities and "text" not in modalities:
        return "not chat-usable (no text modality)"
    if modalities & {"embeddings", "audio", "speech", "rerank", "moderation"}:
        return "not chat-usable (non-chat modality)"
    if candidate.tool_evidence == "no":
        return "no tool-calling evidence (catalogue/probe says no)"
    if lane == "voice":
        excluded = voice_excluded_reason(candidate.model)
        if excluded:
            return excluded
    need = LANE_MIN_CONTEXT.get(lane, 32_000)
    if candidate.context_length and candidate.context_length < need:
        return f"context {candidate.context_length} below {lane} lane need {need}"
    route = atlas_store.route_state(candidate.provider, candidate.model)
    if int(route.get("cooldown_until") or 0) > now:
        return "in cooldown after recent failures/rate limit"
    token_cap = int(settings.get("atlas_daily_token_cap") or 0)
    if token_cap > 0 and int(usage.get("tokens") or 0) >= token_cap:
        return "operator daily token cap reached"
    return ""


def _score(candidate: Candidate, lane: str) -> tuple:
    """Lexicographic sort key (ascending = better)."""
    route = atlas_store.route_state(candidate.provider, candidate.model)
    successes = int(route.get("successes") or 0)
    failures = int(route.get("failures") or 0) + int(route.get("empty") or 0)
    tool_failures = int(route.get("tool_failures") or 0)
    reliability = (tool_failures * 3 + failures) / max(1, successes + failures)
    latency = float(route.get("ewma_latency_ms") or 0.0)
    order = _PROVIDER_ORDER.get(lane, _PROVIDER_ORDER["planner"])
    provider_rank = order.index(candidate.provider) \
        if candidate.provider in order else len(order)
    policy_class = {"free": 0, "keyless": 0, "local": 0,
                    "paid": 1, "unknown": 2}.get(candidate.cost_class, 2)
    evidence_rank = {"yes": 0, "unknown": 1, "no": 2}[candidate.tool_evidence]
    # Voice prefers proven-fast + keyless; planner prefers catalogue
    # capability + context. Unknown latency sorts mid-pack, not first.
    latency_rank = latency if latency > 0 else 4000.0
    if lane == "voice":
        fast_rank = 0 if _VOICE_FAST_RE.search(candidate.model) else 1
        return (policy_class, evidence_rank, reliability, fast_rank,
                latency_rank, provider_rank, candidate.catalogue_rank,
                -candidate.score_hint)
    return (policy_class, evidence_rank, reliability,
            candidate.catalogue_rank, -candidate.score_hint,
            -(candidate.context_length or 0), provider_rank, latency_rank)


def choose(
    lane: str = "planner",
    *,
    pin: str = "",
    candidates: list[Candidate] | None = None,
    excluded: list[Candidate] | None = None,
    settings: dict[str, str] | None = None,
    usage: dict[str, Any] | None = None,
    now: float | None = None,
) -> BrainChoice:
    """Rank the fallback chain for one turn.

    ``pin`` is a session-pinned ``provider/model``: it beats scoring
    but not safety/budget — a pinned paid model still stops at the
    paid boundary under Auto-Free, and a pinned model that fails a
    hard gate is reported excluded rather than silently swapped.
    """
    lane = lane if lane in LANES else "planner"
    settings = settings if settings is not None else atlas_store.get_settings()
    usage = usage if usage is not None else atlas_store.usage_today()
    now = time.time() if now is None else now
    policy = settings.get("atlas_brain_policy", "auto_free")
    kill, _forced = atlas_store.kill_switch_on()
    if candidates is None:
        candidates, gathered_excluded = gather_candidates()
        excluded = list(excluded or []) + gathered_excluded
    excluded = list(excluded or [])

    allowlist = {p.strip() for p in
                 settings.get("atlas_paid_allowlist", "").split(",") if p.strip()}
    per_turn_cap = float(settings.get("atlas_paid_per_turn_cap_usd") or 0)
    daily_cap = float(settings.get("atlas_paid_daily_cap_usd") or 0)
    spent_today = float(usage.get("cost_usd") or 0.0)

    chain: list[Candidate] = []
    boundary: Candidate | None = None
    for cand in candidates:
        gate = _gate(cand, lane, settings, usage, now)
        if gate:
            cand.excluded = gate
            excluded.append(cand)
            continue
        if cand.cost_class in ("free", "keyless", "local"):
            cand.reason = _reason(cand, lane, policy)
            chain.append(cand)
            continue
        # Paid or unknown pricing: the boundary — unless a live scoped
        # consent (recorded when the user approved the boundary card)
        # covers this provider within caps, in which case it joins the
        # chain after free brains instead of re-asking every turn.
        consent = atlas_store.consent_for(cand.provider)
        if consent is not None:
            est = cand.estimate_cost(4000, 1000)
            consent_cap = float(consent.get("cap_usd") or 0)
            cap = min([c for c in (per_turn_cap, consent_cap) if c > 0],
                      default=0)
            if (est is None or cap == 0 or est <= cap) and not (
                    daily_cap > 0 and spent_today >= daily_cap):
                cand.reason = "paid consent on file (scoped, revocable)"
                chain.append(cand)
                continue
        if policy == "auto_best" and cand.cost_class == "paid" \
                and cand.provider in allowlist:
            consent = atlas_store.consent_for(cand.provider)
            est = cand.estimate_cost(4000, 1000)
            if consent is None:
                cand.excluded = "paid: no live consent for this provider"
                excluded.append(cand)
                if boundary is None:
                    boundary = cand
                continue
            if est is not None and per_turn_cap > 0 and est > per_turn_cap:
                cand.excluded = "paid: estimated cost above per-turn cap"
                excluded.append(cand)
                continue
            if daily_cap > 0 and spent_today >= daily_cap:
                cand.excluded = "paid: daily spend cap reached"
                excluded.append(cand)
                continue
            cand.reason = "Auto-Best paid (allowlisted, consented, in caps)"
            chain.append(cand)
            continue
        cand.excluded = (
            "paid boundary: Auto-Free never spends without asking"
            if cand.cost_class == "paid" else
            "price unknown: never treated as free, ask before using")
        excluded.append(cand)
        if boundary is None or _score(cand, lane) < _score(boundary, lane):
            boundary = cand

    chain.sort(key=lambda c: _score(c, lane))
    # Bound the chain: a fallback walk beyond ~8 brains is quota burn,
    # not resilience.
    chain = chain[:8]

    if pin:
        from ..chat.agents import parse_atlas_pin
        parsed = parse_atlas_pin(pin)
        if parsed is not None:
            provider, model = parsed
            pinned = next((c for c in chain
                           if c.provider == provider and c.model == model),
                          None)
            if pinned is not None:
                pinned.reason = "pinned for this session"
                chain = [pinned] + [c for c in chain if c is not pinned]
            else:
                # Pinned brain is paid/unknown/excluded: surface it as
                # the boundary (ask) or the exclusion reason — never
                # silently answer from a different brain than pinned
                # without saying so. The chain keeps auto fallbacks
                # only when the pin is simply absent from catalogues.
                pin_excluded = next(
                    (c for c in excluded
                     if c.provider == provider and c.model == model), None)
                if pin_excluded is not None and pin_excluded.is_paid_boundary \
                        and pin_excluded.excluded.startswith(
                            ("paid boundary", "price unknown", "paid:")):
                    boundary = pin_excluded
                    chain = []
                elif pin_excluded is not None:
                    chain = []
                    boundary = None
                    return BrainChoice(
                        lane=lane, policy=policy, chain=[], excluded=excluded,
                        kill_switch=kill,
                        reason=f"pinned brain {pin} unavailable: "
                               f"{pin_excluded.excluded}")
                else:
                    # Not in any catalogue (custom local id, new model):
                    # honour the pin as an unknown-pricing candidate so
                    # the boundary ask still applies, unless the
                    # provider is local/keyless.
                    tier = "local" if provider == "local" else \
                        "no_api_key" if provider == "kilo" else \
                        "paid" if provider in _PAID_TIER_PROVIDERS \
                        else "free"
                    synth = Candidate(
                        provider=provider, model=model, tier=tier,
                        cost_class=("local" if provider == "local" else
                                    "keyless" if provider == "kilo"
                                    else "unknown"),
                        reason="pinned for this session (not in catalogue)")
                    if synth.cost_class in ("local", "keyless") or \
                            atlas_store.consent_for(provider) is not None:
                        synth.reason = ("pinned for this session"
                                        if synth.cost_class in
                                        ("local", "keyless") else
                                        "pinned, paid consent on file")
                        chain = [synth]
                    else:
                        boundary = synth
                        chain = []

    reason = ""
    if not chain:
        reason = ("no free/keyless/local brain available"
                  if boundary is not None else
                  "no configured brain available — add a provider key, "
                  "use the keyless lane, or start a local model")
    return BrainChoice(lane=lane, policy=policy, chain=chain,
                       paid_boundary=boundary, excluded=excluded,
                       kill_switch=kill, reason=reason)


def _reason(cand: Candidate, lane: str, policy: str) -> str:
    bits = [cand.cost_label]
    if cand.tool_evidence == "yes":
        bits.append("tool-calling proven")
    elif cand.tool_evidence == "unknown":
        bits.append("tool-calling unproven (probe/telemetry will tell)")
    if cand.context_length:
        bits.append(f"{cand.context_length // 1000}k context")
    bits.append(f"{lane} lane")
    if policy == "auto_best" and cand.cost_class != "paid":
        bits.append("free preferred over paid")
    return " · ".join(bits)


# ---------------------------------------------------------------------------
# Availability (cheap, for the /agents picker) + probe seam
# ---------------------------------------------------------------------------
def configured() -> bool:
    """Cheap configured check for discovery: keyless lane, any enabled
    key, or a configured local model. No catalogue fetch."""
    kill, _ = atlas_store.kill_switch_on()
    if kill:
        return False
    if os.environ.get("ATLAS_FAKE_BRAIN", "").strip() in ("1", "true"):
        return True
    try:
        from .. import key_service
        for row in key_service.provider_catalogue():
            if not row.get("requires_key"):
                return True
            if int(row.get("enabled") or 0) > 0:
                return True
    except Exception:  # noqa: BLE001
        pass
    try:
        from .. import config_service
        local = config_service.local_settings() or {}
        return bool(local.get("base_url") or local.get("model"))
    except Exception:  # noqa: BLE001
        return False


def probe_needed(candidate: Candidate, settings: dict[str, str] | None = None) -> bool:
    """Lazy probe: only for unknown-evidence candidates, only when
    enabled, never for paid under Auto-Free (the caller enforces the
    policy side; probing a paid model spends money)."""
    settings = settings if settings is not None else atlas_store.get_settings()
    if settings.get("atlas_probe_enabled") != "true":
        return False
    if os.environ.get("ATLAS_FAKE_BRAIN", "").strip() in ("1", "true"):
        return False
    return candidate.tool_evidence == "unknown"
