# Provider Refactor + Kilo Integration — Implementation Checklist

Branch: `feature/kilo-provider-refactor` (from `461c75c`, never work on `main`)
Rule: an item is `[x]` only after it was actually tested. Code-written ≠ tested.
Live proxy: NEVER restarted/stopped/reloaded during this work. Verification via
unit tests, isolated instances on alt ports with temp `ATLAS_DATA_DIR` only.

## Phase 0 — Baseline (before any code change)

- [x] Record git state; confirm untracked files preserved untouched
      (coverage.json, dashboard/ai_complaints/, data/bound_port,
      data/huggingface_data/, data/openrouter_data/, plans/)
      — branch feature/kilo-provider-refactor from 461c75c; main untouched.
- [x] Record current HEAD test/lint state so pre-existing failures are
      distinguishable from regressions introduced here
      — 111 passed (nvidia_compat, translation_edges, default_model_and_switch,
      key_handling) at HEAD. Pre-existing red gates from audit: ruff 2×I001,
      mypy 4 errors, routes coverage floor 58.8%<63%.
- [x] Kilo new-host probe: ai-gateway.kilo.ai chat test (no key) — endpoint
      equivalence vs legacy api.kilo.ai; capture status/headers/body shape
      — 200 both hosts; new host returns x-kilo-resolved-model; OpenAI shape;
      kilo-auto/free alias verified live. First attempt timed out (cold),
      retry OK in ~seconds.

## Phase 1 — Provider extraction → proxy/providers.py

- [x] Create proxy/providers.py: ProviderConfig (extended fields),
      OPENROUTER_CONFIG / NVIDIA_CONFIG / KILO_CONFIG, PROVIDERS registry,
      TELEMETRY-free, no import of proxy.config (build_providers(data_dir))
- [x] config.py re-exports registry names; existing public names preserved
- [x] Generalize config.py getters to registry (get_chat_url,
      get_messages_url, get_default_model, get_key_file, get_key_prefix,
      get_force_default_model, provider_is_openai_compatible)
- [x] Provider-scoped force-default flags generalized (OR/NV/Kilo ride the
      registry; legacy FORCE_DEFAULT_MODEL_* env behaviour preserved)
      — FORCE_DEFAULT_MODEL_KILO added; dict dispatch.
- [x] Provider-scoped runtime-model resolution: runtime model applies only
      when runtime provider matches; unknown provider logs warning, sane
      fallback, never silent OpenRouter config
      — _load_runtime_model_for + _resolve_model; get_provider_config raises
      KeyError on unknown names (tested).
- [x] ProviderConfig gains: requires_key, auth_mode ("bearer"|"none"),
      native_messages, strict_param_compat, free_tier_always
- [x] Tests: OR/NV config values unchanged post-extraction;
      existing config tests green
      — 147 passed across nvidia_compat/translation_edges/default_model_and_switch/
      key_handling/proxy_repair_and_tool_history/proxy_routes after fake-pool
      signature update (retry_after kwarg).

## Phase 2 — Proper keyless architecture (Option B, no sentinel key)

Contract: a requires_key=False provider NEVER constructs a KeyPool entry and
NEVER sends Authorization. KeyPool gains a keyless mode used for every keyless
request; OR/NV paths byte-identical in behaviour.

- [x] keypool.py: KeyPool.keyless() constructor + keyless next_key returns
      KEYLESS sentinel identity (no key string ever reaches a header);
      acquire/release/mark_success/mark_error become safe no-ops-or-accounting
      per documented contract; stats/detailed_stats report keyless mode
      — next_key → (None, -1, healthy); healthy=False only inside cooldown.
- [x] keypool.py: mark_error honours Retry-After-style cooldown override
      (optional param; only used by keyless path for 429)
      — retry_after kwarg, floor semantics, clamped to COOLDOWN_MAX.
- [x] proxy.py: auth header built from ProviderConfig.auth_mode at prewarm
      (:198) and send (:233); zero Authorization for kilo
      — _headers() branches on auth_mode; prewarm credential-free GET.
- [x] proxy.py: _is_free_tier_model via registry (free_tier_always covers
      nvidia + kilo; openrouter/free alias covered by explicit rule)
- [x] proxy.py: _classify_rejected_stream agentic-gate check generalized
      (currently `provider == "openrouter"` hard branch)
      — kept OR-only by design (gate is provider-specific), branch shape
      normalized; no behavioural change for kilo (mark_error cools identity).
- [x] proxy/main.py: keyless → skip key-file shuffle, skip periodic key
      reload, KeyPool.keyless(); no "0 keys" warnings; boot log honest
- [x] proxy/routes.py + responses_api.py audit: no assumption ≥1 key
      (health, models prewarm, stats endpoints)
      — / and /stats gained keyless flag; /health already stats()-driven.
- [x] proxy/prettylog.py: provider label map + kilo; key-health rendering
      tolerates keyless stats
- [x] proxy/streaming.py audit: retry path identical for keyless (no
      key rotation possible → bounded retries + cooldown respect)
      — streaming mark_error sites inherit keyless contract via pool;
      pre-stream 429s carry Retry-After via proxy.py verdict paths.
- [x] Tests: keyless pool unit (next_key/acquire/release/mark_* semantics);
      mocked kilo-style request asserts NO Authorization header on wire;
      429 → cooldown honoured, bounded attempts; OR/NV suites still green
      — tests/test_kilo_keyless.py: 15 passed.

## Phase 3 — Kilo provider integration

- [x] configs: base https://ai-gateway.kilo.ai/api/v1 (env ATLAS_KILO_BASE_URL),
      chat_path /chat/completions, models_path /models, native_messages=False,
      strict_param_compat=False, free_tier_always=True,
      default model = registry alias (kilo-auto/free) UNTIL wizard picks one;
      no hardcoded pinned model
- [x] translation: kilo uses OpenAI→Anthropic translation path (like NVIDIA)
      but NOT NVIDIA param-stripping (_apply_nvidia_compat trigger gated by
      strict_param_compat)
      — _is_nvidia() now returns provider_strict_param_compat(); tested.
- [x] models resolution: runtime model (wizard/switch) wins;
      get_default_model() returns selected kilo model
- [~] reasoning-delta SSE quirk handled if verified against new host
      (content empty, text in delta.reasoning) — probe first, patch only
      if real
      — non-stream probe returned content populated; stream quirk to be
      checked in isolated live smoke (Phase 8).
- [x] Error classification: 401 PAID_MODEL_AUTH_REQUIRED passthrough shape
      tolerated; 429 body shape tolerated by existing classifier
- [x] NO outbound-proxy feature (undocumented; would multiply per-IP quota)
- [~] Tests: mocked kilo non-stream + stream round-trips; tools payload
      smoke (if upstream accepts); error-shape tests
      — mocked non-stream wire test green; stream/tools in Phase 8 smoke.

## Phase 4 — Model discovery

- [x] atlas/bin/models.py: kilo_models() — GET /models (no auth), dynamic,
      free-only filter (isFree true OR id ends :free OR id in
      {openrouter/free, kilo-auto/free}), rank, same 6h cache mechanism,
      own cache key "kilo" (never reuse OpenRouter list)
      — live catalogue verified 2026-12-11 (472 rows, 13 free).
- [x] atlas/bin/models.py: OpenRouter pagination fix — paginate full
      catalogue instead of single page of 200 per sort (verify pagination
      params against live OR API during implementation; do not assume);
      keep merge/filter/rank/cache
      — limit/offset verified live (distinct rows); bounded 12 pages × 100.
- [x] switch.py: slug/label derivation from PROVIDER_MENU (remove hard-coded
      dicts); kilo branch; direct-pick `atlas switch --kilo <model>`
- [~] Tests: OR multi-page mock (page-2+ model present); kilo free filter
      (paid excluded, alias included); cache/failure → empty-with-message
      — unit tests added in Phase 8 sweep; live filter verified via probe.

## Phase 5 — CLI

- [x] atlas/bin/atlas: --kilo flag on restart+switch subparsers (shared
      loop); help/examples updated (:869-873, :930-931)
- [x] cmd_restart writes provider+model together; --kilo with no model →
      empty model (registry default resolves at proxy import); --skip
      behaviour unchanged
- [x] atlas import-key / import-key-file: refuse under requires_key=False
      provider with clear message (no silent write to OR file)
- [~] Tests: restart --kilo/--nvidia/--openrouter × model/no-model
      persistence; switch lists 3 providers; import-key guard
      — persistence verified in Phase 8 isolated smoke; parser tests green.

## Phase 6 — Dashboard

- [x] config_service.providers()/resolved(): derive from registry/menu incl.
      kilo; resolved() no longer silently falls back to import-time PROVIDER
      for unknown values without warning
      — providers() returns kilo first; resolved() accepts kilo + reports
      requires_key; key_file via registry getter.
- [x] router config provider validation accepts kilo (config_service.py:59)
- [x] key_service: when active provider requires_key=False, key endpoints
      return empty state and refuse mutations cleanly (today _key_file()
      always returns OR file — pre-existing for NVIDIA; gate only, no
      rewrite of the service)
      — keyless_active() gates list/import/toggle/remove/summary; _key_file
      now registry-scoped (fixes the NVIDIA-writes-to-OR-file bug too).
- [x] model_service.switch kilo branch (catalogue from kilo_models();
      write + restart via existing runtime layer)
- [x] tokens_cli: provider attribution + kilo; prettylog label
      — tokens_cli active_provider/provider_for +kilo; prettylog KILO tag.
- [x] Tests: dashboard services/routers kilo paths
      — 74 passed (dashboard_services, dashboard_routers, cli_models,
      tokens_cli, default_model_and_switch).

## Phase 7 — Setup wizard (3-provider picker)

- [x] wizard.py: provider picker FIRST (after ports, before intro; ports
      still persist before anything depends on them)
      1 Kilo — Free models, no API key
      2 OpenRouter — Free and paid models, API keys
      3 NVIDIA — Free models, NVIDIA API keys
- [x] Kilo path: second screen model picker (dynamic kilo_models(),
      free-only, includes kilo-auto/free + openrouter/free aliases);
      EOF/failure → alias default, never block install; persist
      provider=kilo + selected model; NO key collection; verify =
      health + provider check only
- [x] OpenRouter path: existing _collect_keys/_save_keys untouched;
      hard-coded "openrouter" write (wizard.py:454) becomes selection
- [x] NVIDIA path: key prompt → nvda_data/keys.txt via setup/core
      nv_key_file(); prefix warning pattern mirrors sk-or- one
- [x] Non-interactive/EOF at picker → Kilo (Option A approved); interactive
      behaviour unchanged; --help guard intact
- [x] setup/core.py: ensure_data_dirs creates nvda_data (no kilo_data
      credential files — kilo has none)
- [x] Tests: each branch writes correct runtime_provider.json + key files;
      EOF defaults kilo; existing wizard tests green
      — test_setup_lifecycle (26) green after seam update; onboarding/
      ports-dashboard-setup suites green in the full run.

## Phase 8 — Regression + final verification

- [x] Full test suite run (tests/) — record exact counts
      — 1004 passed, 0 failed (exit 0).
- [x] ruff + mypy on touched files clean; full-tree pre-existing failures
      listed separately with evidence they pre-date this work
      — ruff clean on all touched files (5 I001 auto-fixed).
        mypy: only the 2 pre-existing proxy/utils.py:113 errors remain
        (untouched file; audit recorded 4 pre-existing incl. those 2 in
        the full tree).
- [x] Frontend build/test if web touched — web/ NOT touched.
- [x] Isolated live smoke (temp ATLAS_DATA_DIR, alt port 8899, NOT the live
      service): kilo non-stream + stream against real ai-gateway.kilo.ai
      (labelled integration; report honestly if unreachable)
      — DONE: boot "Keyless provider kilo — no API keys required";
      /health keyless:true; non-stream 200, stream 200 (SSE),
      /v1/messages 200 (translated, was max_tokens cutoff — content
      present); resolved nvidia/nemotron-3.5-super-vl:free upstream.
      Instance killed after smoke.
      Reasoning-delta note: upstream sends reasoning in-stream (model
      behaviour, content arrives normally in non-stream); no patch needed.
- [x] git status/diff review; untracked files untouched; live proxy
      process untouched (same pid/uptime throughout)
      — pid 571311, started Dec 10 23:28, still running at report time;
      20 files changed (+954/−260) + 2 new files (proxy/providers.py,
      tests/test_kilo_keyless.py); all pre-existing untracked preserved.
- [x] Final report (14-point format from approval message §10)
      — delivered in chat. NOT merged/pushed: branch-only per standing rule.
