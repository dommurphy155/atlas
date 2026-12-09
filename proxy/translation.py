"""Compatibility shim — implementation lives in translation_pkg/.

Split from the former 2,480-line module (Stage 6.1) behind the same
public surface every importer already uses.
"""
from __future__ import annotations

from .translation_pkg import *  # noqa: F401,F403
from .translation_pkg.base import (  # noqa: F401  # noqa: F401
    _REASONING_MODE_CACHE,
    _apply_max_tokens_alias,
    _apply_nvidia_compat,
    _cache_reasoning_mode,
    _is_nvidia,
    _normalize_message_reasoning,
    _sanitize_body,
    note_reasoning_rejected,
)
from .translation_pkg.reasoning import (  # noqa: F401
    _messages_look_anthropic,
    _messages_look_openai_tools,
)
from .translation_pkg.responses import _anthropic_stop_reason  # noqa: F401
from .translation_pkg.trim import (  # noqa: F401
    _enforce_input_limit,
    _strip_private_keys,
)
