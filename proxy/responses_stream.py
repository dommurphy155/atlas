"""Responses-API SSE translation (extracted from responses_api.py)."""
from __future__ import annotations

from .responses_tools import (
    _CUSTOM_TOOL_TYPES,
    _atlas_tool_call_info,
    _atlas_tool_call_item,
    _atlas_unwrap_custom_tool_args,
)
from .routes import _sse_event
from .translation import split_sse_frames
from .utils import loads


async def translate_response_stream(resp, *, response_id: str, item_id: str, model_name, rid: str, tool_meta: dict, original_custom_tools: dict):
    text_so_far = []
    started_item = False
    buf = b""
    tool_call_state = {}
    emitted_any = False

    yield _sse_event("response.created", {
        "type": "response.created",
        "response": {
            "id": response_id,
            "object": "response",
            "status": "in_progress",
            "model": model_name,
        },
    })

    async for raw in resp.body_iterator:
        if not raw:
            continue
        chunk = raw if isinstance(raw, (bytes, bytearray)) else raw.encode("utf-8")
        buf += chunk

        # Split on SSE frame boundaries (LF or CRLF); keep remainder buffered
        frames, buf = split_sse_frames(buf)
        for frame in frames:
            data_line = None
            for line in frame.split(b"\n"):
                line = line.strip()
                if line.startswith(b"data:"):
                    data_line = line[5:].strip()
                    break
            if data_line is None:
                continue
            if data_line == b"[DONE]":
                continue
            try:
                data = loads(data_line)
            except Exception:
                continue

            upstream_error = data.get("error")
            if isinstance(upstream_error, dict):
                message = str(
                    upstream_error.get("message")
                    or "Upstream stream failed; retry the turn"
                )
                yield _sse_event("response.failed", {
                    "type": "response.failed",
                    "response": {
                        "id": response_id,
                        "object": "response",
                        "status": "failed",
                        "model": model_name,
                        "error": {
                            "type": "server_error",
                            "message": message,
                        },
                    },
                })
                return

            choices = data.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta", {}) or {}

            # Reasoning-only deltas are still visible output — a turn
            # that produced only reasoning is not a failure.
            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(reasoning, str) and reasoning:
                emitted_any = True

            tool_calls = delta.get("tool_calls")
            if tool_calls:
                for tc in tool_calls:
                    idx = tc.get("index", 0)
                    call_id = tc.get("id")
                    fn = tc.get("function", {}) or {}
                    name = fn.get("name")
                    args_piece = fn.get("arguments", "")

                    if idx not in tool_call_state:
                        tool_call_state[idx] = {
                            "id": call_id or f"call_{rid}_{idx}",
                            "name": "",
                            "upstream_name": name or "",
                            "namespace": None,
                            "args": "",
                            "custom_kind": None,
                        }

                    state = tool_call_state[idx]

                    # The upstream tool name may be a flattened
                    # namespace-qualified name. Remember the original
                    # name/namespace/type so the Responses API response
                    # can be tagged the way Codex resolves it.
                    if name and not state["upstream_name"]:
                        state["upstream_name"] = name
                    if name:
                        disp, ns, kind = _atlas_tool_call_info(
                            name, tool_meta, original_custom_tools
                        )
                        state["name"] = disp
                        state["namespace"] = ns
                        state["custom_kind"] = kind

                    if not state.get("added"):
                        state["added"] = True
                        emitted_any = True
                        item = _atlas_tool_call_item(
                            state,
                            status="in_progress",
                            include_args=False,
                        )
                        yield _sse_event("response.output_item.added", {
                            "type": "response.output_item.added",
                            "output_index": idx + 1,
                            "item": item,
                        })

                    if args_piece:
                        state["args"] += args_piece

                        if state["custom_kind"] not in _CUSTOM_TOOL_TYPES:
                            yield _sse_event("response.function_call_arguments.delta", {
                                "type": "response.function_call_arguments.delta",
                                "item_id": state["id"],
                                "output_index": idx + 1,
                                "delta": args_piece,
                            })

            content = delta.get("content")
            if content:
                if not started_item:
                    yield _sse_event("response.output_item.added", {
                        "type": "response.output_item.added",
                        "output_index": 0,
                        "item": {
                            "id": item_id,
                            "type": "message",
                            "role": "assistant",
                            "status": "in_progress",
                            "content": [],
                        },
                    })
                    yield _sse_event("response.content_part.added", {
                        "type": "response.content_part.added",
                        "item_id": item_id,
                        "output_index": 0,
                        "content_index": 0,
                        "part": {"type": "output_text", "text": ""},
                    })
                    started_item = True

                emitted_any = True
                text_so_far.append(content)
                yield _sse_event("response.output_text.delta", {
                    "type": "response.output_text.delta",
                    "item_id": item_id,
                    "output_index": 0,
                    "content_index": 0,
                    "delta": content,
                })

    full_text = "".join(text_so_far)

    if not emitted_any:
        # Upstream produced zero visible output. Surface an explicit
        # failure instead of a clean empty completion — an empty turn
        # makes the client synthesize a "no visible output" nudge,
        # which then loops through every later turn.
        yield _sse_event("response.failed", {
            "type": "response.failed",
            "response": {
                "id": response_id,
                "object": "response",
                "status": "failed",
                "model": model_name,
                "error": {
                    "type": "server_error",
                    "message": "Upstream produced no output; retry the turn",
                },
            },
        })
        return

    for _idx, tc in tool_call_state.items():
        if tc.get("custom_kind") in _CUSTOM_TOOL_TYPES:
            custom_input = _atlas_unwrap_custom_tool_args(tc["args"])

            yield _sse_event("response.custom_tool_call_arguments.done", {
                "type": "response.custom_tool_call_arguments.done",
                "item_id": tc["id"],
                "output_index": idx + 1,
                "input": custom_input,
            })

            yield _sse_event("response.output_item.done", {
                "type": "response.output_item.done",
                "output_index": idx + 1,
                "item": _atlas_tool_call_item(tc),
            })
        else:
            yield _sse_event("response.function_call_arguments.done", {
                "type": "response.function_call_arguments.done",
                "item_id": tc["id"],
                "output_index": idx + 1,
                "arguments": tc["args"],
            })
            yield _sse_event("response.output_item.done", {
                "type": "response.output_item.done",
                "output_index": idx + 1,
                "item": _atlas_tool_call_item(tc),
            })

    if started_item:
        yield _sse_event("response.output_text.done", {
            "type": "response.output_text.done",
            "item_id": item_id,
            "output_index": 0,
            "content_index": 0,
            "text": full_text,
        })
        yield _sse_event("response.content_part.done", {
            "type": "response.content_part.done",
            "item_id": item_id,
            "output_index": 0,
            "content_index": 0,
            "part": {"type": "output_text", "text": full_text},
        })
        yield _sse_event("response.output_item.done", {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "id": item_id,
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": full_text}],
            },
        })

    final_output = []
    for _idx, tc in tool_call_state.items():
        final_output.append(_atlas_tool_call_item(tc))
    if started_item:
        final_output.append({
            "id": item_id,
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": full_text}],
        })

    yield _sse_event("response.completed", {
        "type": "response.completed",
        "response": {
            "id": response_id,
            "object": "response",
            "status": "completed",
            "model": model_name,
            "output": final_output,
        },
    })

