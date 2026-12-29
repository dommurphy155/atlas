"""Key pool — lock-free atomic round-robin + health management."""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass
from enum import IntEnum
from typing import Any

from .config import (
    COOLDOWN_BASE_SECONDS,
    COOLDOWN_MAX_SECONDS,
    MAX_CONCURRENT_PER_KEY,
    MAX_CONSECUTIVE_ERRORS,
    NV_KEY_PREFIX,
    PROVIDERS,
    RETRY_STATUSES,
    STICKY_MAX_USES,
    SUSPEND_SECONDS,
    get_logger,
)

log = get_logger(__name__)


class KeyState(IntEnum):
    HEALTHY = 0
    COOLING = 1
    SUSPENDED = 2


@dataclass(slots=True)
class KeyInfo:
    key: str
    index: int
    state: KeyState = KeyState.HEALTHY
    cooldown_until: float = 0.0
    consecutive_errors: int = 0
    total_requests: int = 0
    total_errors: int = 0
    sticky_uses: int = 0
    last_status: int = 0
    last_latency_ms: float = 0.0
    in_flight: int = 0


class KeyPool:
    """
    Atomic round-robin key selector with per-key cooldown, exponential backoff,
    temporary suspension after repeated failures, and automatic recovery.

    Selection advances a monotonic index (GIL-safe for simple ints on CPython).
    Health mutations are protected by an asyncio.Lock.

    Selection is partial-sticky: stay on a healthy key while it is under
    the per-key concurrency cap and its sticky-use budget, then rotate to
    the least-loaded healthy key. (The former ``full_sticky``/retire mode
    was removed — it had no callers.)

    Keyless mode (``KeyPool.keyless()``) serves providers that need no API
    key at all (Kilo anonymous free tier). There is no pool entry and no
    key string: ``next_key()`` returns ``(None, -1, healthy)`` so callers
    can branch on ``requires_key`` instead of ever building a Bearer
    header. ``acquire``/``release`` are no-ops; ``mark_success`` clears
    the shared cooldown; ``mark_error`` applies the same exponential
    backoff to the single anonymous identity plus an optional
    ``retry_after`` floor (e.g. a provider 429 Retry-After) so keyless
    retries cannot storm one IP. Stats report ``keyless: True``.
    """

    # Identity returned by next_key() in keyless mode. -1 can never be a
    # real pool index (real indexes are >= 0), so a keyless request can
    # never accidentally address a pool slot.
    KEYLESS_INDEX = -1

    def __init__(self, keys: list[str], mode: str = "partial_sticky") -> None:
        self._factory_keyless: bool = False
        self._keyless_cooldown_until: float = 0.0
        self._keyless_consecutive_errors: int = 0
        self._keyless_total_requests: int = 0
        self._keyless_total_errors: int = 0
        self._keyless_in_flight: int = 0
        self.mode: str = mode
        self._sticky_idx: int | None = None
        if not keys:
            log.info("KeyPool initialized with 0 keys (will auto-load)")
            self._keys: list[KeyInfo] = []
            self._n = 0
            self._idx = 0
            self._by_id: dict[int, KeyInfo] = {}
            self._next_id = 0
            self._lock = asyncio.Lock()
            return
        # Deduplicate while preserving order
        seen: set[str] = set()
        unique: list[str] = []
        for k in keys:
            if k not in seen:
                seen.add(k)
                unique.append(k)
        self._keys = [
            KeyInfo(key=k, index=i) for i, k in enumerate(unique)
        ]
        self._n = len(self._keys)
        self._idx = 0
        self._by_id = {k.index: k for k in self._keys}
        self._next_id = self._n
        self._lock = asyncio.Lock()

    @classmethod
    def keyless(cls) -> KeyPool:
        """Pool for a provider that needs no API key (anonymous tier).

        ``next_key()`` never raises and never returns a credential; the
        shared anonymous identity carries one cooldown so provider 429s
        back off instead of storming. ``reload_keys`` is a no-op here —
        there is nothing to load.
        """
        pool = cls.__new__(cls)
        pool._factory_keyless = True
        pool._keyless_cooldown_until = 0.0
        pool._keyless_consecutive_errors = 0
        pool._keyless_total_requests = 0
        pool._keyless_total_errors = 0
        pool._keyless_in_flight = 0
        pool.mode = "keyless"
        pool._sticky_idx = None
        pool._keys = []
        pool._n = 0
        pool._idx = 0
        pool._by_id = {}
        pool._next_id = 0
        pool._lock = asyncio.Lock()
        return pool

    @property
    def keyless_mode(self) -> bool:
        return self._factory_keyless

    async def reload_keys(self, new_keys: list[str]) -> tuple[int, int, int]:
        """Reload keys from new list, preserving state of existing keys.

        Returns (added, removed, kept) counts.

        Key identity is tracked by *key string*, not index:
          - The sticky key is preserved only if the same key string is
            still present.
          - Reordering / insertion / removal of other keys cannot corrupt
            sticky state.

        Empty ``new_keys`` is a no-op: we never discard a healthy existing
        pool because of a transient empty read.
        """
        if self._factory_keyless:
            return (0, 0, 0)
        if not new_keys:
            log.warning("reload_keys called with empty list — keeping existing pool")
            return (0, 0, self._n)

        # Deduplicate while preserving order
        seen: set[str] = set()
        unique: list[str] = []
        for k in new_keys:
            if k not in seen:
                seen.add(k)
                unique.append(k)

        async with self._lock:
            # Snapshot current state keyed by string
            old_by_key: dict[str, KeyInfo] = {k.key: k for k in self._keys}
            old_sticky_key: str | None = None
            if self._sticky_idx is not None and 0 <= self._sticky_idx < self._n:
                old_sticky_key = self._keys[self._sticky_idx].key

            # Build new list, preserving KeyInfo for keys that remain
            new_key_info: list[KeyInfo] = []
            for key in unique:
                info = old_by_key.get(key)
                if info is None:
                    info = KeyInfo(key=key, index=self._next_id)
                    self._by_id[info.index] = info
                    self._next_id += 1
                new_key_info.append(info)

            # Restore sticky only if the same key string is still present
            self._sticky_idx = None
            if old_sticky_key is not None:
                for i, info in enumerate(new_key_info):
                    if info.key == old_sticky_key:
                        self._sticky_idx = i
                        break

            old_n = self._n
            self._keys = new_key_info
            self._n = len(self._keys)
            # Prune _by_id orphans: removed keys' KeyInfo objects must not
            # linger (unbounded growth across reloads, and stale indexes
            # stayed acquirable via acquire(index) long after removal).
            # In-flight requests holding a removed index release() into
            # a missing entry — release/acquire already tolerate that
            # via .get() guards below... they index directly, so rebuild
            # keeps every live index resolvable and orphans unresolvable.
            self._by_id = {info.index: info for info in new_key_info}
            # Clamp ring position
            if self._idx >= self._n:
                self._idx = 0

            added = sum(1 for k in unique if k not in old_by_key)
            removed = old_n - sum(1 for k in old_by_key if k in seen)
            kept = self._n - added
            return (added, removed, kept)

    def swap_provider(self, keys: list[str], *, keyless: bool) -> None:
        """Replace the whole pool for a provider hot-switch. Synchronous.

        Called from the reload loop in the same no-await block that flips
        config.PROVIDER and ProxyCore.provider, so no request can pair a
        key from one provider with another provider's upstream. Fresh
        KeyInfo state (cooldowns from the old provider must not follow),
        index ids keep advancing so an in-flight release/mark for an old
        key can never land on a new key that reused its index.
        """
        self._factory_keyless = keyless
        self._keyless_cooldown_until = 0.0
        self._keyless_consecutive_errors = 0
        self._keyless_total_requests = 0
        self._keyless_total_errors = 0
        self._keyless_in_flight = 0
        self.mode = "keyless" if keyless else "partial_sticky"
        self._sticky_idx = None
        self._idx = 0
        seen: set[str] = set()
        unique: list[str] = []
        if not keyless:
            for k in keys:
                if k not in seen:
                    seen.add(k)
                    unique.append(k)
        self._keys = []
        for k in unique:
            self._keys.append(KeyInfo(key=k, index=self._next_id))
            self._next_id += 1
        self._n = len(self._keys)
        self._by_id = {info.index: info for info in self._keys}

    @property
    def total(self) -> int:
        return self._n

    def next_key(self) -> tuple[str | None, int, bool]:
        """
        Return the next key for a request — partial-sticky + round-robin.

        Returns (key, index, is_healthy):
        - key: the API key string
        - index: the key's position in the pool (for in-flight accounting)
        - is_healthy: True if the key was selected as healthy (normal path).
          False if this is a Phase-3 fallback (all keys cooling/suspended) —
          the caller should consider fast-failing rather than burning retries
          against a key that will almost certainly fail.

        Selection strategy:
        - If a "sticky" key is set and still healthy and under the per-key
          concurrency cap, return it (stays pinned for up to
          MAX_CONCURRENT_PER_KEY in-flight requests).
        - Otherwise, advance the sticky pointer via round-robin among healthy
          keys that have capacity (< cap in-flight).
        - If no healthy key has capacity, still return the next healthy key
          (its in-flight may exceed the cap, but we must not block the request).
        - If no healthy keys exist at all, return the next key anyway with
          is_healthy=False so the caller can fast-fail.

        Selection never blocks waiting for a slot — the caller's in_flight
        accounting + cooldown handles backpressure at a higher level.

        Keyless mode: returns ``(None, KEYLESS_INDEX, healthy)`` where
        ``healthy`` is False only while the shared anonymous identity is
        inside a cooldown window (callers fast-fail with 503 instead of
        storming a rate-limited IP).
        """
        if self._factory_keyless:
            now = time.monotonic()
            healthy = self._keyless_cooldown_until <= now
            return None, self.KEYLESS_INDEX, healthy
        if self._n == 0:
            raise ValueError("No keys available in pool")

        # --- Partial-sticky / round-robin selection ---
        now = time.monotonic()
        start = self._idx

        # --- Auto-recover cooling/suspended keys whose timers expired ---
        for info in self._keys:
            if (
                info.state in (KeyState.COOLING, KeyState.SUSPENDED)
                and info.cooldown_until <= now
            ):
                info.state = KeyState.HEALTHY
                info.consecutive_errors = 0

        # --- Phase 1: stickiness check ---
        # If we have a sticky key, try to keep using it while it's healthy
        # and below the concurrency cap.
        if self._sticky_idx is not None:
            sticky_info = self._keys[self._sticky_idx]
            if (
                sticky_info.state == KeyState.HEALTHY
                and sticky_info.in_flight < MAX_CONCURRENT_PER_KEY
                and sticky_info.sticky_uses < STICKY_MAX_USES
            ):
                return sticky_info.key, sticky_info.index, True
            # Sticky key is unhealthy, at capacity, or worn out its welcome —
            # fall through to rotation (a little push to the next key).

        # --- Phase 2: round-robin rotation ---
        # Walk the ring starting from _idx, preferring healthy keys with capacity.
        # If none have capacity, prefer healthy keys regardless of capacity.
        # If none healthy, fall back to the plain round-robin next key.
        best_i: int | None = None
        best_inflight = 10**9
        capacity_found = False

        for _ in range(self._n):
            i = self._idx % self._n
            self._idx = i + 1
            info = self._keys[i]

            if info.state == KeyState.HEALTHY:
                if info.in_flight < MAX_CONCURRENT_PER_KEY:
                    # Has capacity — prefer this over at-capacity keys
                    capacity_found = True
                    if info.in_flight < best_inflight:
                        best_inflight = info.in_flight
                        best_i = i
                        if best_inflight == 0:
                            break  # perfect candidate
                elif not capacity_found and info.in_flight < best_inflight:
                    # At capacity but no capacity-bearing key found yet — fallback
                    best_inflight = info.in_flight
                    best_i = i

        if best_i is not None:
            self._sticky_idx = best_i
            self._keys[best_i].sticky_uses = 0  # fresh lease on the new sticky key
            return self._keys[best_i].key, self._keys[best_i].index, True

        # --- Phase 3: fallback — all keys cooling/suspended ---
        i = start % self._n
        self._idx = i + 1
        if self._sticky_idx != i:
            self._keys[i].sticky_uses = 0
        self._sticky_idx = i
        return self._keys[i].key, self._keys[i].index, False

    async def acquire(self, index: int) -> None:
        """Increment in-flight count when a request starts using this key."""
        if self._factory_keyless:
            self._keyless_in_flight += 1
            return
        async with self._lock:
            info = self._by_id.get(index)
            if info is not None:
                info.in_flight += 1

    async def release(self, index: int) -> None:
        """Decrement in-flight count when a request finishes (success or fail)."""
        if self._factory_keyless:
            self._keyless_in_flight = max(0, self._keyless_in_flight - 1)
            return
        async with self._lock:
            info = self._by_id.get(index)
            if info is not None:
                info.in_flight = max(0, info.in_flight - 1)

    async def mark_success(self, index: int, latency_ms: float = 0.0) -> None:
        if self._factory_keyless:
            self._keyless_cooldown_until = 0.0
            self._keyless_consecutive_errors = 0
            self._keyless_total_requests += 1
            return
        async with self._lock:
            info = self._by_id.get(index)
            if info is None:
                return
            info.state = KeyState.HEALTHY
            info.consecutive_errors = 0
            info.cooldown_until = 0.0
            info.total_requests += 1
            if self._sticky_idx is not None and info is self._keys[self._sticky_idx]:
                info.sticky_uses += 1
            info.last_status = 200
            info.last_latency_ms = latency_ms

    async def mark_error(
        self, index: int, status: int, *, count: bool | str = False,
        retry_after: float | None = None,
    ) -> None:
        # Keyless mode: one shared anonymous identity. Request faults
        # (400/404/422, and non-retryable 4xx without an auth count) never
        # cool it — same carve-out as the pooled path below. Retryable
        # statuses apply exponential backoff; an explicit retry_after
        # (e.g. provider 429 Retry-After) is a floor, never shortened.
        if self._factory_keyless:
            self._keyless_total_requests += 1
            if status in (400, 404, 422):
                return
            if not count and status not in RETRY_STATUSES and status != 401:
                return
            self._keyless_total_errors += 1
            self._keyless_consecutive_errors += 1
            backoff = min(
                COOLDOWN_BASE_SECONDS * (2 ** (self._keyless_consecutive_errors - 1)),
                COOLDOWN_MAX_SECONDS,
            )
            if retry_after is not None and retry_after > 0:
                backoff = max(backoff, min(float(retry_after), COOLDOWN_MAX_SECONDS))
            until = time.monotonic() + backoff
            if until > self._keyless_cooldown_until:
                self._keyless_cooldown_until = until
            log.warning(
                "Keyless identity cooldown %.0fs (status=%s, consecutive=%d)",
                backoff, status, self._keyless_consecutive_errors,
            )
            return
        # count=False (default): only 401 / RETRY_STATUSES / 5xx count.
        # count=True: full auth counting (cooldown + suspension) — for
        #   caller-classified credential failures where suspension is
        #   the intended outcome.
        # count="auth": short COOLING only; never increments toward
        #   SUSPENDED. Used for structured-token-classified 403-auth,
        #   whose classification (even structured) must not be able to
        #   exhaust the pool if a provider shape is misread. May
        #   extend an existing COOLING deadline (never shorten it,
        #   never downgrade SUSPENDED).
        # count="auth-exact": weakest signal (exact-phrase fallback).
        #   Sets COOLING only from HEALTHY; never extends an existing
        #   COOLING/SUSPENDED deadline, so repeated entitlement-echo
        #   403s cannot keep a key perpetually cooled.
        auth_only = count == "auth"
        auth_exact = count == "auth-exact"
        async with self._lock:
            info = self._by_id.get(index)
            if info is None:
                return
            info.total_requests += 1
            info.last_status = status

            # Deterministic client/request validation failures are NOT
            # key faults. A malformed payload 400s identically on every
            # key in the pool; counting it toward suspension burns the
            # whole pool for a translation bug (observed: 8x400 ->
            # 600s suspension of otherwise healthy NVIDIA keys).
            # 400/404/422 never increment consecutive_errors and never
            # cool or suspend the key. The same carve-out applies to
            # any status outside RETRY_STATUSES that is not a genuine
            # auth failure (401) — see below.
            if status in (400, 404, 422):
                return
            if not count and status not in RETRY_STATUSES and status != 401:
                # Other 4xx (403 permission/gate, 413, ...) are request
                # or account-scope problems, not evidence this key is
                # bad by default. 403 needs structured classification:
                # the caller passes count="auth" ONLY when it has
                # already classified the 403 from structured error
                # fields as a credential failure (auth) — a bare
                # mark_error(idx, 403) stays a no-op so a
                # permission/gate 403 can never cool a healthy key.
                # Previously that call silently no-oped even for the
                # classified-auth path, so a genuinely dead key never
                # cooled. The pool counts auth (401, or count) and
                # retryable/transient statuses toward key health.
                return

            if auth_exact:
                info.total_errors += 1
                # Weakest signal: cool only from HEALTHY. Never extend
                # an existing COOLING deadline, never touch SUSPENDED.
                if info.state != KeyState.HEALTHY:
                    log.warning(
                        "Key idx=%d status=%s exact-phrase-auth — "
                        "already %s, deadline left untouched",
                        index, status, info.state.name,
                    )
                    return
                backoff = min(COOLDOWN_BASE_SECONDS, COOLDOWN_MAX_SECONDS)
                info.state = KeyState.COOLING
                info.cooldown_until = time.monotonic() + backoff
                log.warning(
                    "Key idx=%d cooldown %.0fs (status=%s, "
                    "exact-phrase-auth, no suspension credit)",
                    index, backoff, status,
                )
                return

            if auth_only:
                info.total_errors += 1
                # Never downgrade: a classified-auth 403 must not
                # shorten an existing suspension or move SUSPENDED
                # back to COOLING. Only extend the deadline.
                if info.state == KeyState.SUSPENDED:
                    log.warning(
                        "Key idx=%d status=%s classified-auth — already "
                        "suspended until +%.0fs, left untouched",
                        index,
                        status,
                        max(0.0, info.cooldown_until - time.monotonic()),
                    )
                    return
                backoff = min(
                    COOLDOWN_BASE_SECONDS, COOLDOWN_MAX_SECONDS
                )
                info.state = KeyState.COOLING
                info.cooldown_until = max(
                    info.cooldown_until, time.monotonic() + backoff
                )
                log.warning(
                    "Key idx=%d cooldown %.0fs (status=%s, classified-auth, "
                    "no suspension credit)",
                    index,
                    backoff,
                    status,
                )
                return

            info.consecutive_errors += 1
            info.total_errors += 1

            if info.consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                info.state = KeyState.SUSPENDED
                info.cooldown_until = time.monotonic() + SUSPEND_SECONDS
                log.warning(
                    "Key idx=%d suspended for %.0fs after %d consecutive errors (status=%s)",
                    index,
                    SUSPEND_SECONDS,
                    info.consecutive_errors,
                    status,
                )
            elif status in RETRY_STATUSES or status == 401 or count or status >= 500:
                backoff = min(
                    COOLDOWN_BASE_SECONDS * (2 ** (info.consecutive_errors - 1)),
                    COOLDOWN_MAX_SECONDS,
                )
                info.state = KeyState.COOLING
                info.cooldown_until = time.monotonic() + backoff
                log.warning(
                    "Key idx=%d cooldown %.0fs (status=%s, consecutive=%d)",
                    index,
                    backoff,
                    status,
                    info.consecutive_errors,
                )

    def stats(self) -> dict[str, Any]:
        if self._factory_keyless:
            now = time.monotonic()
            cooling = 1 if self._keyless_cooldown_until > now else 0
            return {
                "total": 1,
                "healthy": 1 - cooling,
                "cooling": cooling,
                "suspended": 0,
                "in_flight": self._keyless_in_flight,
                "keyless": True,
                "mode": self.mode,
            }
        now = time.monotonic()
        healthy = cooling = suspended = 0
        in_flight = 0
        for info in self._keys:
            in_flight += info.in_flight
            if info.state == KeyState.HEALTHY or (
                info.state in (KeyState.COOLING, KeyState.SUSPENDED)
                and info.cooldown_until <= now
            ):
                healthy += 1
            elif info.state == KeyState.COOLING:
                cooling += 1
            else:
                suspended += 1
        return {
            "total": self._n,
            "healthy": healthy,
            "cooling": cooling,
            "suspended": suspended,
            "in_flight": in_flight,
        }

    def detailed_stats(self) -> list[dict[str, Any]]:
        if self._factory_keyless:
            now = time.monotonic()
            cooling = self._keyless_cooldown_until > now
            return [{
                "index": self.KEYLESS_INDEX,
                "state": "COOLING" if cooling else "HEALTHY",
                "in_flight": self._keyless_in_flight,
                "consecutive_errors": self._keyless_consecutive_errors,
                "total_requests": self._keyless_total_requests,
                "total_errors": self._keyless_total_errors,
                "last_status": 0,
                "last_latency_ms": 0.0,
                "cooldown_remaining_s": max(
                    0.0, round(self._keyless_cooldown_until - now, 1)
                ),
                "keyless": True,
            }]
        now = time.monotonic()
        out: list[dict[str, Any]] = []
        for pos, info in enumerate(self._keys):
            state = info.state.name
            if info.state != KeyState.HEALTHY and info.cooldown_until <= now:
                state = "HEALTHY (recovered)"
            out.append(
                {
                    "index": pos,
                    "state": state,
                    "in_flight": info.in_flight,
                    "consecutive_errors": info.consecutive_errors,
                    "total_requests": info.total_requests,
                    "total_errors": info.total_errors,
                    "last_status": info.last_status,
                    "last_latency_ms": round(info.last_latency_ms, 1),
                    "cooldown_remaining_s": max(
                        0.0, round(info.cooldown_until - now, 1)
                    ),
                }
            )
        return out


_KEY_PREFIXES = (
    "sk-", "sk-ant-", "sk-proj-", "sk-openai-", NV_KEY_PREFIX,
    *(cfg.key_prefix for cfg in PROVIDERS.values() if cfg.key_prefix),
)


def load_keys(path: str, provider: str | None = None) -> list[str]:
    """Load API keys from a text file.

    Recognizes lines starting with any known key prefix (sk-, sk-ant-, sk-proj-,
    sk-openai-). Ignores blanks, comments, and non-key lines.
    Tolerates "KEY=sk-…" or plain key formats.
    """
    if not os.path.isfile(path):
        return []
    keys: list[str] = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            # tolerate "KEY=sk-…" or plain key
            if "=" in line and not line.startswith(_KEY_PREFIXES):
                line = line.split("=", 1)[-1].strip()
            if line.startswith(_KEY_PREFIXES):
                keys.append(line)
            elif provider and provider in PROVIDERS and not PROVIDERS[provider].key_prefix:
                # Google/Z.ai/MiniMax/Mistral/Cohere keys have no stable
                # documented prefix; the provider's own key file is the
                # scope, so accept a plausible single-token secret.
                if len(line) >= 8 and not any(c.isspace() for c in line):
                    keys.append(line)
    return keys
