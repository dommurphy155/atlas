"""Custom/freeform tool adaptation helpers for the Responses API."""
from __future__ import annotations

from typing import Any

from .utils import loads

# Generic custom/freeform tool adaptation
# ---------------------------------------------------------------------------

_CUSTOM_TOOL_TYPES = frozenset({"custom", "freeform"})


def _atlas_custom_tool_map(tools):
    """Return request-local metadata for Codex custom/freeform tools."""
    result: dict[str, Any] = {}
    if not isinstance(tools, list):
        return result

    for tool in tools:
        if not isinstance(tool, dict):
            continue

        name = tool.get("name")
        tool_type = tool.get("type")

        if name and tool_type in _CUSTOM_TOOL_TYPES:
            result[name] = {
                "type": tool_type,
                "name": name,
            }

        # Some Codex/OpenAI hosted-tool payloads use a bare type without name.
        if tool_type == "apply_patch" and not name:
            result["apply_patch"] = {
                "type": "custom",
                "name": "apply_patch",
            }

    return result


def _atlas_unwrap_custom_tool_args(raw):
    """Undo Atlas' internal JSON transport wrapper for custom/freeform tools."""
    if not isinstance(raw, str):
        return raw or ""

    try:
        parsed = loads(raw)
    except Exception:
        return raw

    if isinstance(parsed, dict) and "input" in parsed:
        value = parsed["input"]
        return value if isinstance(value, str) else str(value)

    return raw


def _atlas_custom_tool_kind(name, custom_tools):
    """Return original tool type, or None for an ordinary function tool."""
    meta = custom_tools.get(name)
    if isinstance(meta, dict):
        return meta.get("type")
    return None


# ---------------------------------------------------------------------------
# Responses API `additional_tools` namespace groups
# ---------------------------------------------------------------------------

_ATLAS_DEFAULT_NAMESPACE = "functions"


def _atlas_flatten_namespace_tools(items, existing_names=None):
    """Flatten Responses API `additional_tools` namespace groups.

    Codex's newer model families (gpt-6 and the *-sol variants) declare
    their tool catalogue inside an `additional_tools` input item, using
    namespace groups, instead of a top-level `tools` array:

        {"type": "additional_tools", "role": "developer",
         "tools": [{"type": "namespace", "name": "functions",
                    "tools": [{"type": "custom", "name": "exec", ...}]}]}

    The upstream chat/completions endpoint has no notion of namespaces, so
    every child tool is hoisted into a flat tool definition. The namespace
    is remembered so the response can be tagged the way Codex expects
    (Codex resolves `ToolName::new(namespace, name)` against its registry).

    Returns (tools, meta) where `tools` is a list of tool definitions in
    the same shape Codex uses for top-level tools and `meta` maps the
    upstream tool name to {"name": original name, "namespace": namespace}.
    """
    groups = []
    for item in items or []:
        if not isinstance(item, dict) or item.get("type") != "additional_tools":
            continue
        declared = item.get("tools")
        if not isinstance(declared, list):
            continue
        def _collect(entries, namespace):
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                if entry.get("type") == "namespace":
                    ns = entry.get("name") or namespace
                    children = entry.get("tools")
                    if isinstance(children, list):
                        _collect(children, ns)
                elif entry.get("name"):
                    # Direct tool declaration inside additional_tools,
                    # not wrapped in a namespace group.
                    groups.append((namespace, entry))

        _collect(declared, _ATLAS_DEFAULT_NAMESPACE)

    if not groups:
        return [], {}

    # The same bare name may be reused by more than one namespace. The
    # upstream request needs unique function names, so qualify the
    # non-default namespaces whenever that happens.
    name_namespaces: dict[str, set[str]] = {}
    for namespace, child in groups:
        name_namespaces.setdefault(child["name"], set()).add(namespace)

    taken = set(existing_names or ())
    tools = []
    meta = {}
    for namespace, child in groups:
        name = child["name"]
        upstream = name
        if len(name_namespaces[name]) > 1 and namespace != _ATLAS_DEFAULT_NAMESPACE:
            upstream = f"{namespace}__{name}"
        suffix = 2
        while upstream in taken:
            upstream = f"{namespace}__{name}__{suffix}"
            suffix += 1
        taken.add(upstream)

        tool = dict(child)
        tool["name"] = upstream
        tools.append(tool)
        meta[upstream] = {
            "name": name,
            "namespace": namespace,
            "type": child.get("type"),
        }

    return tools, meta


def _atlas_tool_meta(tools, namespace_meta=None):
    """Request-local metadata for every tool we advertise upstream.

    Maps the upstream tool name to {"name", "namespace", "type"} so the
    Responses API response can be tagged the way Codex expects.
    """
    meta = {}
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        if not name:
            continue
        meta[name] = {"name": name, "namespace": None, "type": tool.get("type")}

    for upstream, info in (namespace_meta or {}).items():
        meta[upstream] = info

    return meta


def _atlas_upstream_tool_name(name, namespace, meta):
    """Map a replayed tool name/namespace back to the upstream tool name.

    Codex replays prior assistant tool calls in the next request using the
    name and namespace we returned. The upstream tool name is usually the
    same, but it differs when two namespaces share a bare tool name.
    """
    if not name:
        return name

    if namespace:
        for upstream, info in meta.items():
            if info.get("namespace") == namespace and info.get("name") == name:
                return upstream

    matches = [up for up, info in meta.items() if info.get("name") == name]
    if len(matches) == 1:
        return matches[0]
    if name in meta:
        return name

    return name


def _atlas_tool_call_info(name, tool_meta, custom_tools):
    """Resolve an upstream tool call into (display name, namespace, kind).

    The Responses API response must carry the tool name Codex advertised
    (not the flattened upstream name) plus the namespace it advertised it
    under, otherwise Codex cannot resolve the call in its registry.

    `kind` is the original tool type: "custom"/"freeform" for freeform
    tools (which Codex expects as `custom_tool_call` with a raw string
    `input`), None for ordinary function tools.
    """
    info = (tool_meta or {}).get(name)
    if isinstance(info, dict):
        display = info.get("name") or name
        namespace = info.get("namespace")
        kind = info.get("type")
        if kind in _CUSTOM_TOOL_TYPES:
            return display, namespace, kind
        return display, namespace, _atlas_custom_tool_kind(name, custom_tools)

    return name, None, _atlas_custom_tool_kind(name, custom_tools)



_JS_MARKERS = ("tools.", "await ", "const ", "let ", "var ", "function",
               "=>", "text(", "exit(", "// @exec", "ALL_TOOLS")


def _repair_exec_input(raw: str) -> str:
    """Repair a plain-shell ``exec`` input into the JS Codex expects.

    Codex's ``exec`` custom tool evaluates JavaScript; nested tools live
    on the global ``tools`` object. Weaker models routinely send raw
    shell (``cat file.txt``), which dies with a JS SyntaxError and loops.
    When the input has no JS markers at all, wrap it as an
    ``exec_command`` call so the intent still executes.
    """
    text = (raw or "").strip()
    if not text or any(marker in text for marker in _JS_MARKERS):
        return raw
    import json as _json
    return (
        "const r = await tools.exec_command({cmd: "
        + _json.dumps(text)
        + "}); text(r.output);"
    )

def _atlas_tool_call_item(state, status="completed", include_args=True):
    """Build a Responses API output item for a tool call.

    Freeform ("custom") tools must be emitted as `custom_tool_call` with a
    raw string `input`; ordinary tools are emitted as `function_call` with
    JSON `arguments`. Codex rejects a mismatched pair ("tool exec invoked
    with incompatible payload"), so the original tool type decides.

    The `namespace` field is only meaningful for tools Codex advertised in
    an `additional_tools` namespace group; it is what Codex resolves the
    call against (`ToolName::new(namespace, name)`).
    """
    custom = state.get("custom_kind") in _CUSTOM_TOOL_TYPES
    name = state.get("name") or state.get("upstream_name") or ""
    namespace = state.get("namespace")

    item: dict[str, Any] = {
        "id": f"{'ctc' if custom else 'fc'}_{state['id']}",
        "call_id": state["id"],
        "type": "custom_tool_call" if custom else "function_call",
        "status": status,
        "name": name,
    }

    if namespace:
        item["namespace"] = namespace

    if custom:
        raw_input = (
            _atlas_unwrap_custom_tool_args(state.get("args", ""))
            if include_args
            else ""
        )
        # Only Codex >=0.177's JS exec (functions namespace) needs the
        # repair; older shell-style exec tools take raw shell.
        if name == "exec" and include_args and namespace in (None, "functions"):
            raw_input = _repair_exec_input(raw_input)
        item["input"] = raw_input
    else:
        item["arguments"] = state.get("args", "") if include_args else ""

    return item




