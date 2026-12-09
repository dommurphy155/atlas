"""Translation subpackage (split from the former 2,480-line translation.py).

  base       — shared constants, NVIDIA compat, reasoning-mode cache,
               body sanitization
  reasoning  — effort/budget parsing, reasoning normalization, emission
  tools      — tool schemas + tool_choice conversion
  messages   — message-list conversion (Anthropic <-> OpenAI)
  trim       — token estimation/trimming, private-key stripping
  responses  — finish-reason/usage, SSE framing, response translation,
               prepare_chat_body/prepare_messages_body

``proxy/translation.py`` re-exports this surface for existing importers.
"""
from __future__ import annotations

from .base import *  # noqa: F401,F403
from .messages import anthropic_messages_to_openai, openai_messages_to_anthropic
from .responses import (
    _anthropic_stop_reason,
    map_finish_reason_anthropic_to_openai,
    map_finish_reason_openai_to_anthropic,
    openai_response_to_anthropic,
    openai_sse_to_anthropic_sse,
    prepare_chat_body,
    prepare_messages_body,
    split_sse_frames,
    translate_usage_anthropic_to_openai,
    translate_usage_openai_to_anthropic,
)
from .tools import (
    anthropic_tools_to_openai,
    convert_tool_choice_anthropic_to_openai,
    convert_tool_choice_openai_to_anthropic,
    openai_tools_to_anthropic,
)
