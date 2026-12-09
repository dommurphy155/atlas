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
from .messages import anthropic_messages_to_openai as anthropic_messages_to_openai
from .messages import openai_messages_to_anthropic as openai_messages_to_anthropic
from .responses import (
    _anthropic_stop_reason as _anthropic_stop_reason,
)
from .responses import (
    map_finish_reason_anthropic_to_openai as map_finish_reason_anthropic_to_openai,
)
from .responses import (
    map_finish_reason_openai_to_anthropic as map_finish_reason_openai_to_anthropic,
)
from .responses import (
    openai_response_to_anthropic as openai_response_to_anthropic,
)
from .responses import (
    openai_sse_to_anthropic_sse as openai_sse_to_anthropic_sse,
)
from .responses import (
    prepare_chat_body as prepare_chat_body,
)
from .responses import (
    prepare_messages_body as prepare_messages_body,
)
from .responses import (
    split_sse_frames as split_sse_frames,
)
from .responses import (
    translate_usage_anthropic_to_openai as translate_usage_anthropic_to_openai,
)
from .responses import (
    translate_usage_openai_to_anthropic as translate_usage_openai_to_anthropic,
)
from .tools import (
    anthropic_tools_to_openai as anthropic_tools_to_openai,
)
from .tools import (
    convert_tool_choice_anthropic_to_openai as convert_tool_choice_anthropic_to_openai,
)
from .tools import (
    convert_tool_choice_openai_to_anthropic as convert_tool_choice_openai_to_anthropic,
)
from .tools import (
    openai_tools_to_anthropic as openai_tools_to_anthropic,
)
