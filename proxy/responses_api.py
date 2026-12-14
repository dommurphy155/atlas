"""OpenAI Responses API endpoint: request conversion + upstream dispatch.

Stream translation lives in responses_stream.py; tool adaptation helpers
in responses_tools.py (extracted in the hardening pass).
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from . import prettylog as pl
from .config import get_chat_url, get_logger
from .responses_stream import translate_response_stream
from .responses_tools import (
    _atlas_custom_tool_map,
    _atlas_tool_call_info,
    _atlas_tool_call_item,
    _atlas_flatten_namespace_tools,
    _atlas_tool_meta,
    _atlas_upstream_tool_name,
)
from .routes import _dump_payload, _openrouter_attribution_headers, get_proxy
from .system_prompt import detect_harness
from .translation import prepare_chat_body
from .utils import dumps, loads, request_id

log = get_logger(__name__)

router = APIRouter()

def _flatten_tool_output(output) -> str:
    """Responses tool output -> chat-completions tool message content.

    Codex returns output as a list of content blocks
    (``[{"type": "input_text", "text": ...}]``). Chat-completions tool
    messages must carry a plain string; forwarding the block list makes
    strict upstreams 400 on the turn after any tool call.
    """
    if output is None:
        return ""
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        parts = []
        for block in output:
            if isinstance(block, dict):
                if isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif block.get("type") in ("input_image", "image_url"):
                    parts.append("[image output omitted]")
                else:
                    parts.append(dumps(block).decode("utf-8", "replace"))
            elif block is not None:
                parts.append(str(block))
        return "\n".join(parts)
    if isinstance(output, dict):
        if isinstance(output.get("text"), str):
            return output["text"]
        return dumps(output).decode("utf-8", "replace")
    return str(output)


def _message_content(parts):
    """Responses message content parts -> chat message content.

    Text-only messages stay plain strings. Images are preserved as
    ``image_url`` parts instead of being silently dropped.
    """
    if isinstance(parts, str):
        return parts
    if not isinstance(parts, list):
        return ""
    texts = []
    multimodal = []
    has_image = False
    for part in parts:
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype in ("input_text", "output_text", "text") and part.get("text"):
            texts.append(part["text"])
            multimodal.append({"type": "text", "text": part["text"]})
        elif ptype in ("input_image", "image_url"):
            url = part.get("image_url") or part.get("url")
            if isinstance(url, dict):
                url = url.get("url")
            if url:
                has_image = True
                multimodal.append({"type": "image_url", "image_url": {"url": url}})
        elif ptype == "input_file":
            name = part.get("filename") or "file"
            texts.append(f"[attached file: {name}]")
            multimodal.append({"type": "text", "text": f"[attached file: {name}]"})
    if has_image:
        return multimodal
    return "\n".join(texts)



@router.post("/v1/responses")
async def responses_api(request: Request) -> Response:
    """OpenAI Responses API endpoint - translates chat/completions SSE into
    proper Responses API SSE events (response.created / output_item /
    content_part / output_text.delta / .done / response.completed)."""
    proxy = get_proxy(request)
    rid = request_id(request)
    try:
        body = loads(await request.body())
    except Exception:
        return JSONResponse(
            {"error": {"message": "invalid json", "type": "invalid_request_error"}},
            status_code=400,
            headers={"x-request-id": rid},
        )

    if not isinstance(body, dict):
        return JSONResponse(
            {"error": {"message": "body must be object", "type": "invalid_request_error"}},
            status_code=400,
            headers={"x-request-id": rid},
        )


    # Tool metadata for the Responses API response side. Codex advertises
    # tools either as a top-level `tools` array (GPT-5 family) or inside
    # `additional_tools` namespace groups (GPT-6 / *-sol family). Both are
    # flattened into a single upstream tool list, and this map remembers the
    # original name/namespace/type so the response can be tagged the way
    # Codex expects to resolve it.
    tool_meta: dict[str, Any] = {}
    namespace_meta: dict[str, Any] = {}

    # Convert Responses API shape (input/instructions) to chat messages
    if "input" in body or "instructions" in body:
        msgs = []
        instructions = body.pop("instructions", None)
        if instructions:
            msgs.append({"role": "system", "content": instructions})
        raw_input = body.pop("input", []) or []
        # The Responses API allows `input` to be a bare string as well as a
        # list of items. Iterating a string yields characters, and the item
        # loop below calls .get() on each — so normalise to one shape first
        # or a plain "hello" returns 500.
        if not isinstance(raw_input, list):
            # Non-string scalar input (e.g. a number): coerce to one user
            # message rather than iterating (ints aren't iterable -> 500).
            raw_input = str(raw_input)
        if isinstance(raw_input, str):
            raw_input = [{
                "type": "message",
                "role": "user",
                "content": raw_input,
            }]

        # Codex's newer model families (gpt-6 / *-sol) declare their tool
        # catalogue inside an `additional_tools` input item using namespace
        # groups instead of a top-level `tools` array. The upstream
        # chat/completions endpoint knows nothing about namespaces, so the
        # children are flattened into plain function tools here and the
        # namespace is remembered for the response side.
        existing_tools = body.get("tools")
        if not isinstance(existing_tools, list):
            existing_tools = []
        existing_names = {
            t.get("name")
            for t in existing_tools
            if isinstance(t, dict) and t.get("name")
        }
        namespace_tools, namespace_meta = _atlas_flatten_namespace_tools(
            raw_input, existing_names
        )
        if namespace_tools:
            body["tools"] = existing_tools + namespace_tools
        tool_meta = _atlas_tool_meta(body.get("tools"), namespace_meta)

        for item in raw_input:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")

            if itype == "additional_tools":
                # Tool catalogue, not conversation content. Already
                # flattened into body["tools"] above.
                continue

            if itype == "function_call":
                msgs.append({
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": item.get("call_id"),
                        "type": "function",
                        "function": {
                            "name": _atlas_upstream_tool_name(
                                item.get("name"),
                                item.get("namespace"),
                                tool_meta,
                            ),
                            "arguments": item.get("arguments", ""),
                        },
                    }],
                })
                continue

            if itype == "function_call_output":
                msgs.append({
                    "role": "tool",
                    "tool_call_id": item.get("call_id"),
                    "content": _flatten_tool_output(item.get("output", "")),
                })
                continue

            # Codex uses custom_tool_call (freeform tools, e.g. apply_patch).
            #
            # The synthesized tool schema in translation.py declares a single
            # `input` field, so arguments MUST be a JSON-encoded object like
            # {"input": "<patch text>"} when the round-tripped assistant
            # message reaches OpenRouter. Codex stores the raw patch in
            # item["input"] -- we wrap it in the schema-shaped object and
            # JSON-encode the whole thing so chat/completions parses it.
            #
            # If the stored input already looks like a JSON object (legacy
            # function-style custom tools), pass it through JSON-encoded as-is.
            if itype == "custom_tool_call":
                import json as _json
                raw_input = item.get("input", "")
                if isinstance(raw_input, str) and raw_input.strip().startswith("{"):
                    try:
                        parsed = _json.loads(raw_input)
                        if isinstance(parsed, dict):
                            args_str = raw_input
                        else:
                            args_str = _json.dumps({"input": raw_input})
                    except Exception:
                        args_str = _json.dumps({"input": raw_input})
                else:
                    args_str = _json.dumps({"input": raw_input})
                msgs.append({
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": item.get("call_id"),
                        "type": "function",
                        "function": {
                            "name": _atlas_upstream_tool_name(
                                item.get("name"),
                                item.get("namespace"),
                                tool_meta,
                            ),
                            "arguments": args_str,
                        },
                    }],
                })
                continue

            if itype == "custom_tool_call_output":
                msgs.append({
                    "role": "tool",
                    "tool_call_id": item.get("call_id"),
                    "content": _flatten_tool_output(item.get("output", "")),
                })
                continue

            # OpenAI hosted apply_patch tool wire format.
            # The diff payload lives at item["input"] on the Responses API.
            # Older payloads (and some forks) used item["operation"]["diff"];
            # fall back to that so we do not break previously-recorded
            # conversation history.
            #
            # arguments must be a JSON-encoded object {"input": "<diff>"} to
            # match the synthesized schema in translation.py. If the stored
            # payload already looks like a JSON object, pass it through as-is.
            if itype == "apply_patch_call":
                import json as _json
                raw = item.get("input")
                if raw is None:
                    raw = item.get("operation", {}).get("diff", "")
                if isinstance(raw, str) and raw.strip().startswith("{"):
                    args_str = raw  # already a JSON object string
                else:
                    args_str = _json.dumps({"input": raw})
                msgs.append({
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": item.get("call_id"),
                        "type": "function",
                        "function": {
                            "name": "apply_patch",
                            "arguments": args_str,
                        },
                    }],
                })
                continue

            if itype == "apply_patch_call_output":
                msgs.append({
                    "role": "tool",
                    "tool_call_id": item.get("call_id"),
                    "content": _flatten_tool_output(item.get("output", "")),
                })
                continue

            role = item.get("role", "user")
            if role == "developer":
                role = "system"
            if role not in ("system", "user", "assistant"):
                continue
            content = _message_content(item.get("content", []))
            if content:
                msgs.append({"role": role, "content": content})
        if msgs:
            body["messages"] = msgs

    # Responses-only structured output (title gen etc) - drop, chat/completions
    # doesn't support text.format json_schema the same way
    body.pop("text", None)
    body.pop("store", None)
    body.pop("include", None)

    # Capture the original Codex tool kinds BEFORE prepare_chat_body()
    # converts custom/freeform tools into OpenAI function tools.
    original_custom_tools = _atlas_custom_tool_map(body.get("tools"))

    _harness = detect_harness(dict(request.headers))
    body = prepare_chat_body(body, harness=_harness)
    stream = bool(body.get("stream", False))
    payload = dumps(body)
    _payload_path = _dump_payload(rid, "", body)

    tr = pl.trace(rid)
    tr.start("openai", body.get("model"), "responses", stream)

    resp = await proxy.forward(
        "POST",
        get_chat_url(),
        body=payload,
        extra_headers=_openrouter_attribution_headers(request, body.get("model", "")),
        stream=stream,
        request_id=rid,
    )

    if not stream or not hasattr(resp, "body_iterator"):
        # Non-streaming callers still expect a Responses object, not the
        # upstream chat-completions JSON. Translate message + tool calls;
        # pass upstream errors through untouched.
        try:
            payload_out = loads(resp.body) if getattr(resp, "body", None) else None
        except Exception:
            payload_out = None
        if (
            resp.status_code != 200
            or not isinstance(payload_out, dict)
            or payload_out.get("error")
            or not payload_out.get("choices")
        ):
            return resp
        choice = payload_out["choices"][0] or {}
        message = choice.get("message") or {}
        output = []
        content = message.get("content")
        if isinstance(content, list):
            content = "".join(
                part.get("text", "") for part in content
                if isinstance(part, dict))
        if content:
            output.append({
                "id": f"msg_{rid}",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": str(content)}],
            })
        for i, tc in enumerate(message.get("tool_calls") or []):
            fn = tc.get("function") or {}
            name = fn.get("name") or ""
            disp, ns, kind = _atlas_tool_call_info(
                name, tool_meta, original_custom_tools)
            args = fn.get("arguments") or ""
            if isinstance(args, (dict, list)):
                args = dumps(args).decode("utf-8", "replace")
            output.append(_atlas_tool_call_item({
                "id": tc.get("id") or f"call_{rid}_{i}",
                "name": disp,
                "upstream_name": name,
                "namespace": ns,
                "custom_kind": kind,
                "args": str(args),
            }))
        usage = payload_out.get("usage") or {}
        return JSONResponse(
            content={
                "id": f"resp_{rid}",
                "object": "response",
                "status": "completed",
                "model": body.get("model"),
                "output": output,
                "usage": {
                    "input_tokens": usage.get("prompt_tokens", 0),
                    "output_tokens": usage.get("completion_tokens", 0),
                    "total_tokens": usage.get("total_tokens", 0),
                },
            },
            headers={"x-request-id": rid},
        )

    response_id = f"resp_{rid}"
    item_id = f"msg_{rid}"
    model_name = body.get("model")

    return StreamingResponse(
        translate_response_stream(
            resp, response_id=response_id, item_id=item_id,
            model_name=model_name, rid=rid, tool_meta=tool_meta,
            original_custom_tools=original_custom_tools,
        ),
        media_type="text/event-stream",
    )



