"""Responses-API SSE translation (extracted from responses_api.py)."""
from __future__ import annotations

import asyncio
import time

from .config import (
    PROXY_KEEPALIVE_SECONDS,
    STREAM_FIRST_BYTE_TIMEOUT,
    STREAM_IDLE_TIMEOUT,
    get_logger,
)
from .responses_tools import (
    _CUSTOM_TOOL_TYPES,
    _atlas_tool_call_info,
    _atlas_tool_call_item,
    _atlas_unwrap_custom_tool_args,
)
from .routes import _sse_event
from .translation import split_sse_frames
from .utils import PendingPull, discard_pending_chunk, is_openai_done_frame, loads, next_chunk_shielded

log = get_logger(__name__)


def _failed_event(response_id: str, model_name, message: str) -> bytes:
    return _sse_event("response.failed", {
        "type": "response.failed",
        "response": {
            "id": response_id,
            "object": "response",
            "status": "failed",
            "model": model_name,
            "error": {"type": "server_error", "message": message},
        },
    })


async def translate_response_stream(resp, *, response_id: str, item_id: str, model_name, rid: str, tool_meta: dict, original_custom_tools: dict):
    text_so_far = []
    started_item = False
    buf = b""
    tool_call_state = {}
    emitted_any = False
    next_output_index = 0
    message_output_index = None
    finish_reason = None
    usage = None

    yield _sse_event("response.created", {
        "type": "response.created",
        "response": {
            "id": response_id,
            "object": "response",
            "status": "in_progress",
            "model": model_name,
        },
    })

    # Pull-based read with keepalive + stall guards (mirrors
    # streaming.event_generator): without these a stalled upstream hangs
    # the client until the 600s httpx read timeout, and Responses SSE has
    # no comment-keepalive concept — so we either forward a downstream
    # keepalive or fail fast on the configured deadlines.
    aiter = resp.body_iterator.__aiter__()
    try:
        keepalive_interval = float(PROXY_KEEPALIVE_SECONDS) if PROXY_KEEPALIVE_SECONDS else 15.0
    except Exception:
        keepalive_interval = 15.0
    stream_started_at = time.monotonic()
    first_content_at = None
    last_content_at = stream_started_at
    frames_to_process: list[bytes] = []

    _holder = PendingPull()
    try:
        while True:
            try:
                raw, _timed_out = await next_chunk_shielded(aiter, _holder, timeout=keepalive_interval)
                if _timed_out:
                    raise TimeoutError
            except (asyncio.TimeoutError, TimeoutError):
                now = time.monotonic()
                fb = float(STREAM_FIRST_BYTE_TIMEOUT or 0)
                idle = float(STREAM_IDLE_TIMEOUT or 0)
                if first_content_at is None and fb > 0 and (now - stream_started_at) > fb:
                    log.warning("req=%s responses stream first-content timeout after %.0fs", rid, fb)
                    yield _failed_event(response_id, model_name, "Upstream produced no output; retry the turn")
                    return
                if first_content_at is not None and idle > 0 and (now - last_content_at) > idle:
                    log.warning("req=%s responses stream idle timeout after %.0fs", rid, idle)
                    yield _failed_event(response_id, model_name, "Upstream stream stalled; retry the turn")
                    return
                # No Responses-API keepalive event exists; an SSE comment is
                # ignored by strict parsers and keeps proxies/clients alive.
                yield b": keepalive\n\n"
                continue
            except StopAsyncIteration:
                break

            if not raw:
                continue
            chunk = raw if isinstance(raw, (bytes, bytearray)) else raw.encode("utf-8")
            buf += chunk

            # Split on SSE frame boundaries (LF or CRLF); keep remainder buffered
            frames_to_process, buf = split_sse_frames(buf)
            for frame in frames_to_process:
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
                except Exception as exc:
                    # A malformed frame mid-stream means the upstream wire is
                    # corrupt — surface it instead of silently dropping the
                    # chunk (which previously turned into a clean-but-truncated
                    # completion, or empty-output loops).
                    log.warning("req=%s responses stream malformed frame dropped: %s", rid, exc)
                    yield _failed_event(response_id, model_name, "Upstream stream failed; retry the turn")
                    return
                if not isinstance(data, dict):
                    log.warning("req=%s responses stream non-object frame dropped", rid)
                    yield _failed_event(response_id, model_name, "Upstream stream failed; retry the turn")
                    return

                upstream_error = data.get("error")
                if isinstance(upstream_error, dict):
                    message = str(
                        upstream_error.get("message")
                        or "Upstream stream failed; retry the turn"
                    )
                    yield _failed_event(response_id, model_name, message)
                    return

                if isinstance(data.get("usage"), dict):
                    usage = data["usage"]
                choices = data.get("choices") or []
                if not choices:
                    continue
                if choices[0].get("finish_reason"):
                    finish_reason = choices[0]["finish_reason"]
                delta = choices[0].get("delta", {}) or {}
                if not isinstance(delta, dict):
                    delta = {}

                # Reasoning-only deltas are still visible output — a turn
                # that produced only reasoning is not a failure.
                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(reasoning, str) and reasoning:
                    emitted_any = True
                    if first_content_at is None:
                        first_content_at = time.monotonic()
                    last_content_at = time.monotonic()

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
                                "synthetic_id": not call_id,
                                "name": "",
                                "upstream_name": "",
                                "namespace": None,
                                "args": "",
                                "custom_kind": None,
                                "output_index": None,
                            }

                        state = tool_call_state[idx]
                        if call_id and state.get("synthetic_id"):
                            state["id"] = call_id
                            state["synthetic_id"] = False

                        # Tool names may stream in fragments. Accumulate
                        # until the full name is known; emitting
                        # output_item.added with a partial/empty name makes
                        # Codex reject the call as an unknown tool.
                        if name:
                            prev = state["upstream_name"]
                            if not prev or name.startswith(prev):
                                state["upstream_name"] = name
                            elif not prev.startswith(name):
                                state["upstream_name"] = prev + name
                            disp, ns, kind = _atlas_tool_call_info(
                                state["upstream_name"], tool_meta,
                                original_custom_tools,
                            )
                            state["name"] = disp
                            state["namespace"] = ns
                            state["custom_kind"] = kind

                        if isinstance(args_piece, (dict, list)):
                            from .utils import dumps as _dumps
                            args_piece = _dumps(args_piece).decode(
                                "utf-8", "replace")
                        elif args_piece is not None and not isinstance(args_piece, str):
                            args_piece = str(args_piece)

                        if state["upstream_name"] and not state.get("added"):
                            state["added"] = True
                            state["output_index"] = next_output_index
                            next_output_index += 1
                            emitted_any = True
                            if first_content_at is None:
                                first_content_at = time.monotonic()
                            last_content_at = time.monotonic()
                            item = _atlas_tool_call_item(
                                state,
                                status="in_progress",
                                include_args=False,
                            )
                            yield _sse_event("response.output_item.added", {
                                "type": "response.output_item.added",
                                "output_index": state["output_index"],
                                "item": item,
                            })

                        if args_piece:
                            state["args"] += args_piece

                            if state.get("added") and state["custom_kind"] not in _CUSTOM_TOOL_TYPES:
                                yield _sse_event("response.function_call_arguments.delta", {
                                    "type": "response.function_call_arguments.delta",
                                    "item_id": state["id"],
                                    "output_index": state["output_index"],
                                    "delta": args_piece,
                                })

                content = delta.get("content")
                if isinstance(content, list):
                    content = "".join(
                        part.get("text", "") for part in content
                        if isinstance(part, dict)
                    )
                elif content is not None and not isinstance(content, str):
                    content = str(content)
                if content:
                    if not started_item:
                        message_output_index = next_output_index
                        next_output_index += 1
                        yield _sse_event("response.output_item.added", {
                            "type": "response.output_item.added",
                            "output_index": message_output_index,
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
                            "output_index": message_output_index,
                            "content_index": 0,
                            "part": {"type": "output_text", "text": ""},
                        })
                        started_item = True

                    emitted_any = True
                    if first_content_at is None:
                        first_content_at = time.monotonic()
                    last_content_at = time.monotonic()
                    text_so_far.append(content)
                    yield _sse_event("response.output_text.delta", {
                        "type": "response.output_text.delta",
                        "item_id": item_id,
                        "output_index": message_output_index,
                        "content_index": 0,
                        "delta": content,
                    })

        # Flush a trailing unterminated frame: some upstreams close without
        # the final blank-line separator, and split_sse_frames leaves it in
        # buf. Dropping it silently truncates the last delta/tool-call.
        if buf.strip() and not is_openai_done_frame(buf):
            _tail = buf.strip()
            buf = b""
            for _line in _tail.split(b"\n"):
                _line = _line.strip()
                if _line.startswith(b"data:"):
                    _dl = _line[5:].strip()
                    break
            else:
                _dl = None
            if _dl and _dl != b"[DONE]":
                try:
                    _data = loads(_dl)
                except Exception as exc:
                    log.warning("req=%s responses stream malformed trailing frame: %s", rid, exc)
                    yield _failed_event(response_id, model_name, "Upstream stream failed; retry the turn")
                    return
                if isinstance(_data, dict):
                    _delta = (_data.get("choices") or [{}])[0].get("delta", {}) or {} if _data.get("choices") else {}
                    _content = _delta.get("content") if isinstance(_delta, dict) else None
                    if isinstance(_content, list):
                        _content = "".join(
                            part.get("text", "") for part in _content
                            if isinstance(part, dict))
                    if _content:
                        if not started_item:
                            message_output_index = next_output_index
                            next_output_index += 1
                            yield _sse_event("response.output_item.added", {
                                "type": "response.output_item.added", "output_index": message_output_index,
                                "item": {"id": item_id, "type": "message", "role": "assistant", "status": "in_progress", "content": []},
                            })
                            yield _sse_event("response.content_part.added", {
                                "type": "response.content_part.added", "item_id": item_id, "output_index": message_output_index, "content_index": 0,
                                "part": {"type": "output_text", "text": ""},
                            })
                            started_item = True
                        emitted_any = True
                        text_so_far.append(_content)
                        yield _sse_event("response.output_text.delta", {
                            "type": "response.output_text.delta", "item_id": item_id, "output_index": message_output_index, "content_index": 0, "delta": _content,
                        })
                    _err = _data.get("error")
                    if isinstance(_err, dict):
                        yield _failed_event(response_id, model_name, str(_err.get("message") or "Upstream stream failed; retry the turn"))
                        return
                    for _tc in (_delta.get("tool_calls") or []) if isinstance(_delta, dict) else []:
                        _idx = _tc.get("index", 0)
                        _fn = _tc.get("function", {}) or {}
                        _st = tool_call_state.setdefault(_idx, {"id": _tc.get("id") or f"call_{rid}_{_idx}", "synthetic_id": not _tc.get("id"), "name": "", "upstream_name": "", "namespace": None, "args": "", "custom_kind": None, "output_index": None})
                        if _fn.get("name") and not _st["upstream_name"]:
                            _st["upstream_name"] = _fn["name"]
                        if _fn.get("name"):
                            _disp, _ns, _kind = _atlas_tool_call_info(_fn["name"], tool_meta, original_custom_tools)
                            _st["name"], _st["namespace"], _st["custom_kind"] = _disp, _ns, _kind
                        if _st["upstream_name"] and not _st.get("added"):
                            _st["added"] = True
                            _st["output_index"] = next_output_index
                            next_output_index += 1
                            emitted_any = True
                            yield _sse_event("response.output_item.added", {
                                "type": "response.output_item.added", "output_index": _st["output_index"],
                                "item": _atlas_tool_call_item(_st, status="in_progress", include_args=False),
                            })
                        if _fn.get("arguments"):
                            _args = _fn["arguments"]
                            if isinstance(_args, (dict, list)):
                                from .utils import dumps as _dumps
                                _args = _dumps(_args).decode("utf-8", "replace")
                            _st["args"] += str(_args)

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

        # Truncated/filtered upstream output must not be presented as a
        # clean completion: Codex would execute partial tool arguments.
        if finish_reason in ("length", "content_filter"):
            yield _failed_event(
                response_id, model_name,
                f"Upstream stopped early ({finish_reason}); retry the turn")
            return
        for _idx, tc in tool_call_state.items():
            if not tc.get("upstream_name"):
                yield _failed_event(
                    response_id, model_name,
                    "Upstream sent a tool call with no name; retry the turn")
                return
            if tc.get("output_index") is None:
                tc["output_index"] = next_output_index
                next_output_index += 1
                tc["added"] = True
                yield _sse_event("response.output_item.added", {
                    "type": "response.output_item.added",
                    "output_index": tc["output_index"],
                    "item": _atlas_tool_call_item(
                        tc, status="in_progress", include_args=False),
                })
            if tc.get("custom_kind") not in _CUSTOM_TOOL_TYPES and tc["args"]:
                try:
                    loads(tc["args"])
                except Exception:
                    yield _failed_event(
                        response_id, model_name,
                        "Upstream sent malformed tool arguments; retry the turn")
                    return

        for _idx, tc in sorted(tool_call_state.items(),
                                key=lambda kv: kv[1]["output_index"]):
            if tc.get("custom_kind") in _CUSTOM_TOOL_TYPES:
                custom_input = _atlas_tool_call_item(tc)["input"]

                yield _sse_event("response.custom_tool_call_arguments.done", {
                    "type": "response.custom_tool_call_arguments.done",
                    "item_id": tc["id"],
                    "output_index": tc["output_index"],
                    "input": custom_input,
                })

                yield _sse_event("response.output_item.done", {
                    "type": "response.output_item.done",
                    "output_index": tc["output_index"],
                    "item": _atlas_tool_call_item(tc),
                })
            else:
                yield _sse_event("response.function_call_arguments.done", {
                    "type": "response.function_call_arguments.done",
                    "item_id": tc["id"],
                    "output_index": tc["output_index"],
                    "arguments": tc["args"],
                })
                yield _sse_event("response.output_item.done", {
                    "type": "response.output_item.done",
                    "output_index": tc["output_index"],
                    "item": _atlas_tool_call_item(tc),
                })

        if started_item:
            yield _sse_event("response.output_text.done", {
                "type": "response.output_text.done",
                "item_id": item_id,
                "output_index": message_output_index,
                "content_index": 0,
                "text": full_text,
            })
            yield _sse_event("response.content_part.done", {
                "type": "response.content_part.done",
                "item_id": item_id,
                "output_index": message_output_index,
                "content_index": 0,
                "part": {"type": "output_text", "text": full_text},
            })
            yield _sse_event("response.output_item.done", {
                "type": "response.output_item.done",
                "output_index": message_output_index,
                "item": {
                    "id": item_id,
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": full_text}],
                },
            })

        _final = []
        for _idx, tc in tool_call_state.items():
            _final.append((tc["output_index"], _atlas_tool_call_item(tc)))
        if started_item:
            _final.append((message_output_index, {
                "id": item_id,
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": full_text}],
            }))
        final_output = [item for _, item in sorted(_final)]

        yield _sse_event("response.completed", {
            "type": "response.completed",
            "response": {
                "id": response_id,
                "object": "response",
                "status": "completed",
                "model": model_name,
                "output": final_output,
                **({"usage": {
                    "input_tokens": usage.get("prompt_tokens", 0),
                    "output_tokens": usage.get("completion_tokens", 0),
                    "total_tokens": usage.get("total_tokens", 0),
                }} if usage else {}),
            },
        })
    finally:
        # Yield-free cleanup (safe under GeneratorExit/aclose): drain
        # any in-flight shielded pull so the upstream generator is
        # closed instead of leaked, on EVERY exit path.
        await discard_pending_chunk(_holder)


