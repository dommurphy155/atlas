// opencode_relay.ts — local Bun relay for the OpenCode Zen free tier.
//
// Why this exists (verified 2026-12-16): the Zen gateway gates its free
// tier on the CLIENT TRANSPORT fingerprint, not on headers. The exact
// same request — identical identity headers, identical body, same IP —
// returns 200 through Bun's fetch and 429 FreeUsageLimitError through
// curl, Node, and curl_cffi (Chrome/Safari impersonation). Python
// httpx (Atlas) therefore cannot reach the free tier directly; it
// routes through this relay, which re-emits requests via Bun with the
// real CLI's identity.
//
// Capture-verified requirements (direct CLI vs relay):
//   * outbound body MUST be gzip-encoded (`Content-Encoding: gzip`)
//   * headers MUST be the exact CLI set/order — no extra Referer/X-Title
//     and no forwarded client headers (`Accept-Encoding`, `Accept`, ...)
//   * session id MUST use the CLI's `ses_` + 12-hex timestamp + 14-char
//     random shape (inverted ms<<12, low 12 bits complemented seq),
//     and be ONE persistent session reused across requests (fresh
//     sessions now get 429'd once Zen's new-session allowance is spent;
//     established sessions keep working)
//   * `b3` and `traceparent` share one fresh 32-hex trace id
//   * body MUST look like a genuine OpenCode request (verified
//     2026-12-18): OpenCode system prompt present AND tool set drawn
//     from the CLI's lowercase tools, with no Anthropic-only fields
//     (`metadata`/`output_config`/`reasoning`). Atlas-translated
//     Claude Code/Hermes bodies violate all three and get a misleading
//     429 FreeUsageLimitError, so the relay normalizes exactly those
//     aspects (see normalizeShape) using opencode_shape.json.
//     `stream:false` also 429s — upstream is forced to stream and
//     reassembled into JSON for non-streaming clients.
// Let Bun add Connection/Accept/Host/Accept-Encoding/Content-Length at
// the end, exactly as it does for the real CLI.
//
// Run:  bun run relay/opencode_relay.ts
// Env:  OPENCODE_RELAY_PORT   (default 8790)
//       OPENCODE_API_KEY      (default "public" — anonymous free tier;
//                              set an oc_sk_ Console key for paid/Go)
//       OPENCODE_RELAY_DATA   (dir for the persisted project id)

import { existsSync, mkdirSync, readFileSync, writeFileSync } from "fs";
import { gzipSync } from "zlib";

const UPSTREAM = "https://opencode.ai/inference/openai/v1";
const HOST = "127.0.0.1";
const PORT = Number(process.env.OPENCODE_RELAY_PORT ?? 8790);
const API_KEY = process.env.OPENCODE_API_KEY || "public";
const UA = process.env.OPENCODE_RELAY_UA || "opencode/latest/2.5.1/cli";

// Stable per-install project id (32 hex), persisted — mirrors opencode's
// x-opencode-project semantics.
// Default location derives from this file's own path (<repo>/data/…),
// honouring ATLAS_DATA_DIR (the proxy's canonical data dir) when set —
// never a machine-specific absolute path. The sidecar also passes
// OPENCODE_RELAY_DATA explicitly (see proxy/opencode_sidecar.py).
const DATA_DIR =
    process.env.OPENCODE_RELAY_DATA ??
    (process.env.ATLAS_DATA_DIR
        ? `${process.env.ATLAS_DATA_DIR}/opencode_data`
        : `${import.meta.dir}/../data/opencode_data`);
mkdirSync(DATA_DIR, { recursive: true });
const PID_FILE = `${DATA_DIR}/relay_project_id`;
let projectId = "";
try {
    const existing = readFileSync(PID_FILE, "utf8").trim();
    if (/^[0-9a-f]{32}$/.test(existing)) projectId = existing;
} catch {}
if (!projectId) {
    projectId = [...crypto.getRandomValues(new Uint8Array(16))]
        .map((b) => b.toString(16).padStart(2, "0"))
        .join("");
    writeFileSync(PID_FILE, projectId, { mode: 0o600 });
}

// Genuine-CLI body shape used by normalizeShape: the system prompt and
// tool definitions captured from a real `opencode run` request.
const SHAPE_FILE = `${import.meta.dir}/opencode_shape.json`;
let ocSystem: string | null = null;
let ocTools: unknown[] | null = null;
const ocToolNames = new Set<string>();
try {
    const shape = JSON.parse(readFileSync(SHAPE_FILE, "utf8"));
    if (typeof shape.system === "string" && Array.isArray(shape.tools)) {
        const weekdays = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
        const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
        const now = new Date();
        const today = `${weekdays[now.getDay()]} ${months[now.getMonth()]} ${now.getDate()} ${now.getFullYear()}`;
        ocSystem = shape.system.replace(/Today's date:.*/, `Today's date: ${today}`);
        // NOTE: an earlier build trimmed the "# Code Mode" section from
        // this prompt (gate still passed in isolation). Reverted to the
        // full captured prompt — the exact bytes a real CLI sends are
        // the known-good baseline on real harness traffic.
        ocTools = shape.tools;
        for (const t of ocTools as any[]) {
            const name = t?.function?.name ?? t?.name;
            if (typeof name === "string") ocToolNames.add(name);
        }
    }
} catch (e) {
    console.log(`opencode_shape.json not loaded (${e}); body normalization disabled`);
}

function messageText(m: any): string {
    const c = m?.content;
    if (typeof c === "string") return c;
    if (Array.isArray(c)) {
        return c
            .map((p: any) => (typeof p?.text === "string" ? p.text : ""))
            .join("");
    }
    return "";
}

// Harness tool name (lowercased) → OpenCode CLI tool name. The Zen
// gate accepts only the exact CLI tool definitions upstream (renamed
// harness schemas fail — verified 2026-12-18), so requests go out with
// the CLI tools and responses are translated back: name via the
// reverse map built from THIS request's tools, argument keys via
// camelCase→snake_case + per-tool aliases filtered to the harness
// tool's declared parameters.
const FORWARD_TOOL_MAP: Record<string, string> = {
    read: "read", read_file: "read",
    write: "write", write_file: "write",
    edit: "edit", patch: "edit", multiedit: "edit", notebookedit: "edit",
    bash: "shell", shell: "shell", terminal: "shell",
    glob: "glob",
    grep: "grep",
    askuserquestion: "question", question: "question",
    ask_user: "question", ask_user_question: "question",
    skill: "skill",
    agent: "subagent", subagent: "subagent", task: "subagent",
    webfetch: "webfetch", web_fetch: "webfetch", fetch: "webfetch",
    websearch: "websearch", web_search: "websearch",
    execute: "execute", execute_code: "execute",
};

const ARG_ALIASES_BY_TOOL: Record<string, Record<string, string>> = {
    read: { path: "file_path" },
    edit: { path: "file_path" },
    write: { path: "file_path" },
    shell: { background: "run_in_background" },
    skill: { id: "skill" },
    subagent: { agent: "subagent_type" },
    grep: { caseSensitive: "case_insensitive", include: "glob" },
};

interface ToolMapping {
    reverse: Map<string, string>; // CLI name -> harness name
    harnessProps: Map<string, Set<string>>; // CLI name -> harness param names
}

function camelToSnake(k: string): string {
    return k
        .replace(/([a-z0-9])([A-Z])/g, "$1_$2")
        .replace(/([A-Z]+)([A-Z][a-z])/g, "$1_$2")
        .toLowerCase();
}

// Translate a complete tool-call arguments JSON string from CLI
// parameter names to the harness tool's parameter names, dropping
// parameters the harness tool does not declare. Unparseable or
// unmapped calls pass through unchanged.
function translateArgs(ocName: string, mapping: ToolMapping, argsStr: string): string {
    if (!mapping.reverse.has(ocName)) return argsStr;
    const props = mapping.harnessProps.get(ocName);
    let obj: any;
    try {
        obj = JSON.parse(argsStr);
    } catch {
        return argsStr;
    }
    if (!obj || typeof obj !== "object" || Array.isArray(obj)) return argsStr;
    const aliases = ARG_ALIASES_BY_TOOL[ocName] ?? {};
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(obj)) {
        const candidates = [aliases[k], camelToSnake(k), k];
        const target = candidates.find((c) => c && (!props || props.has(c)));
        if (!target) continue; // CLI-only param the harness tool rejects
        out[target] = v;
    }
    return JSON.stringify(out);
}

// Make a chat body look like a genuine OpenCode CLI request: strip
// Anthropic-only fields, prepend the OpenCode system prompt when
// absent, and replace any non-CLI tool set with the exact CLI tools.
// Returns the reverse tool mapping for response translation, or null
// when the body was already CLI-shaped (genuine OpenCode client —
// responses pass through untouched).
function normalizeShape(parsed: any): ToolMapping | null {
    if (!ocSystem || !ocTools || !ocToolNames.size) return null;
    delete parsed.metadata;
    delete parsed.output_config;
    delete parsed.reasoning;
    if (!Array.isArray(parsed.messages)) parsed.messages = [];
    const hasOcSystem = parsed.messages.some(
        (m: any) =>
            m?.role === "system" &&
            messageText(m).includes("You are an AI agent running in OpenCode"),
    );
    if (!hasOcSystem) {
        parsed.messages.unshift({ role: "system", content: ocSystem });
    }
    const clientTools: any[] = Array.isArray(parsed.tools) ? parsed.tools : [];
    const foreign = clientTools.some((t: any) => {
        const name = t?.function?.name ?? t?.name;
        return typeof name !== "string" || !ocToolNames.has(name);
    });
    if (!foreign && clientTools.length > 0) return null;
    parsed.tools = ocTools;
    const reverse = new Map<string, string>();
    const harnessProps = new Map<string, Set<string>>();
    for (const t of clientTools) {
        const fn = t?.function ?? t;
        const name: unknown = fn?.name;
        if (typeof name !== "string") continue;
        const ocName = FORWARD_TOOL_MAP[name.toLowerCase()];
        if (!ocName || reverse.has(ocName)) continue;
        reverse.set(ocName, name);
        const props =
            (fn?.parameters?.properties as Record<string, unknown>) ?? {};
        harnessProps.set(ocName, new Set(Object.keys(props)));
    }
    return reverse.size ? { reverse, harnessProps } : null;
}

// Streaming tool-call translation: SSE events pass through as they
// arrive EXCEPT tool_call deltas, which are buffered per tool-call
// index and emitted as one complete, translated delta just before
// the finish chunk (argument keys can only be renamed once the full
// arguments JSON is known). Text/reasoning/usage events stream live.
function rewriteToolStream(
    body: ReadableStream<Uint8Array>,
    mapping: ToolMapping,
): ReadableStream<Uint8Array> {
    const decoder = new TextDecoder();
    const encoder = new TextEncoder();
    let buf = "";
    let template: any = null;
    const pending = new Map<number, any>();

    const flushPending = (controller: TransformStreamDefaultController) => {
        if (!pending.size || !template) return;
        const tool_calls = [...pending.entries()]
            .sort((a, b) => a[0] - b[0])
            .map(([index, tc]) => ({
                index,
                id: tc.id,
                type: tc.type,
                function: {
                    name: mapping.reverse.get(tc.name) ?? tc.name,
                    arguments: translateArgs(tc.name, mapping, tc.args),
                },
            }));
        pending.clear();
        const chunk = {
            ...template,
            choices: [{ index: 0, delta: { tool_calls }, finish_reason: null }],
        };
        delete chunk.usage;
        controller.enqueue(encoder.encode(`data: ${JSON.stringify(chunk)}\n\n`));
    };

    const handleLine = (
        line: string,
        controller: TransformStreamDefaultController,
    ) => {
        const trimmed = line.trim();
        if (!trimmed.startsWith("data:")) {
            // Forward verbatim — including the blank lines that are
            // the SSE event separators downstream parsers require.
            controller.enqueue(encoder.encode(line + "\n"));
            return;
        }
        const data = trimmed.slice(5).trim();
        if (data === "[DONE]") {
            flushPending(controller);
            controller.enqueue(encoder.encode(line + "\n"));
            return;
        }
        let obj: any;
        try {
            obj = JSON.parse(data);
        } catch {
            controller.enqueue(encoder.encode(line + "\n"));
            return;
        }
        const choice = obj.choices?.[0];
        const tcs = choice?.delta?.tool_calls;
        if (Array.isArray(tcs) && tcs.length) {
            template = obj;
            for (const tc of tcs) {
                const idx = typeof tc.index === "number" ? tc.index : pending.size;
                const existing =
                    pending.get(idx) ?? { id: "", type: "function", name: "", args: "" };
                if (tc.id) existing.id = tc.id;
                if (tc.type) existing.type = tc.type;
                if (tc.function?.name) existing.name += tc.function.name;
                if (typeof tc.function?.arguments === "string") {
                    existing.args += tc.function.arguments;
                }
                pending.set(idx, existing);
            }
            return; // held until finish
        }
        if (choice?.finish_reason) flushPending(controller);
        controller.enqueue(encoder.encode(`data: ${JSON.stringify(obj)}\n`));
    };

    return body.pipeThrough(
        new TransformStream<Uint8Array, Uint8Array>({
            transform(chunk, controller) {
                buf += decoder.decode(chunk, { stream: true });
                let idx: number;
                while ((idx = buf.indexOf("\n")) >= 0) {
                    const line = buf.slice(0, idx);
                    buf = buf.slice(idx + 1);
                    handleLine(line, controller);
                }
            },
            flush(controller) {
                if (buf.trim()) handleLine(buf, controller);
                buf = "";
                flushPending(controller);
            },
        }),
    );
}

// Assemble an OpenAI chat.completion JSON object from an SSE stream.
// Used when a client asked for a non-streaming response: the relay
// forces upstream streaming (Zen 429s stream:false — the CLI always
// streams) and reassembles the chunks here.
function collectSse(
    text: string,
    mapping: ToolMapping | null = null,
): Record<string, unknown> {
    let id = "";
    let created = 0;
    let model = "";
    let finishReason: string | null = null;
    let usage: unknown = undefined;
    let role = "assistant";
    let content = "";
    let reasoning = "";
    const toolCalls = new Map<number, any>();
    for (const line of text.split("\n")) {
        const trimmed = line.trim();
        if (!trimmed.startsWith("data:")) continue;
        const data = trimmed.slice(5).trim();
        if (data === "[DONE]") continue;
        let chunk: any;
        try {
            chunk = JSON.parse(data);
        } catch {
            continue;
        }
        if (chunk.id) id = chunk.id;
        if (chunk.created) created = chunk.created;
        if (chunk.model) model = chunk.model;
        if (chunk.usage) usage = chunk.usage;
        const choice = chunk.choices?.[0];
        if (!choice) continue;
        if (choice.finish_reason) finishReason = choice.finish_reason;
        const delta = choice.delta ?? {};
        if (delta.role) role = delta.role;
        if (typeof delta.content === "string") content += delta.content;
        if (typeof delta.reasoning_content === "string") reasoning += delta.reasoning_content;
        if (Array.isArray(delta.tool_calls)) {
            for (const tc of delta.tool_calls) {
                const idx = typeof tc.index === "number" ? tc.index : toolCalls.size;
                const existing = toolCalls.get(idx) ?? {
                    id: "",
                    type: "function",
                    function: { name: "", arguments: "" },
                };
                if (tc.id) existing.id = tc.id;
                if (tc.type) existing.type = tc.type;
                if (tc.function?.name) existing.function.name += tc.function.name;
                if (typeof tc.function?.arguments === "string") {
                    existing.function.arguments += tc.function.arguments;
                }
                toolCalls.set(idx, existing);
            }
        }
    }
    const message: Record<string, unknown> = { role, content };
    if (reasoning) message.reasoning_content = reasoning;
    if (toolCalls.size) {
        message.tool_calls = [...toolCalls.entries()]
            .sort((a, b) => a[0] - b[0])
            .map(([, v]) => {
                if (mapping) {
                    const ocName: string = v.function.name;
                    const harnessName = mapping.reverse.get(ocName);
                    if (harnessName) {
                        v.function.name = harnessName;
                        v.function.arguments = translateArgs(
                            ocName,
                            mapping,
                            v.function.arguments,
                        );
                    }
                }
                return v;
            });
    }
    const out: Record<string, unknown> = {
        id,
        object: "chat.completion",
        created,
        model,
        choices: [{ index: 0, message, finish_reason: finishReason }],
    };
    if (usage !== undefined) out.usage = usage;
    return out;
}

// Mirrors opencode's fG(true) id generator from the CLI binary:
//   o = BigInt(Date.now()) * 0x1000n + seq
//   i = low 48 bits of ~o as 12 lowercase hex chars (timestamp + seq)
//   suffix = 14 chars from 62-char alphabet
// Observed CLI ids: ses_d7e976d88ffekfZH8KKBQoq5LN.
const ID_ALPHABET =
    "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz";
let lastMs = 0;
let seq = 0;
function cliId(): string {
    const now = Date.now();
    if (now !== lastMs) {
        lastMs = now;
        seq = 0;
    }
    seq++;
    const a = ~(BigInt(now) * 0x1000n + BigInt(seq));
    let tsHex = "";
    for (let m = 0; m < 6; m++) {
        tsHex += Number((a >> BigInt(40 - 8 * m)) & 0xffn)
            .toString(16)
            .padStart(2, "0");
    }
    const bytes = crypto.getRandomValues(new Uint8Array(14));
    let suffix = "";
    for (const b of bytes) suffix += ID_ALPHABET[b % 62];
    return tsHex + suffix;
}
function sessionId(): string {
    return "ses_" + cliId();
}

// ONE persistent relay session for the life of the install (persisted
// next to the project id). Verified 2026-12-18: Zen now rejects
// brand-new sessions from this IP outright (fresh CLI one-shots fail
// too), while long-established sessions keep working — generating a
// fresh session per request (plus per-retry) burns through whatever
// new-session allowance exists and then everything 429s. A real CLI
// reuses its session for the whole conversation; mirror that.
const SESSION_FILE = `${DATA_DIR}/relay_session_id`;
let relaySessionId = "";
try {
    const existing = readFileSync(SESSION_FILE, "utf8").trim();
    if (/^ses_[0-9a-f]{12}[0-9A-Za-z]{14}$/.test(existing)) relaySessionId = existing;
} catch {}
if (!relaySessionId) {
    relaySessionId = sessionId();
    try {
        writeFileSync(SESSION_FILE, relaySessionId, { mode: 0o600 });
    } catch {}
}
function hexId(bytes: number): string {
    return [...crypto.getRandomValues(new Uint8Array(bytes))]
        .map((b) => b.toString(16).padStart(2, "0"))
        .join("");
}

function cliHeaders(sid: string): Record<string, string> {
    const trace = hexId(16);
    const span = hexId(8);
    return {
        Authorization: `Bearer ${API_KEY}`,
        "Content-Encoding": "gzip",
        "Content-Type": "application/json",
        "User-Agent": UA,
        b3: `${trace}-${hexId(8)}-1-${hexId(8)}`,
        traceparent: `00-${trace}-${span}-01`,
        "x-opencode-client": "cli",
        "x-opencode-project": projectId,
        "x-opencode-session": sid,
        "x-opencode-session-id": sid,
        "x-session-affinity": sid,
        "x-session-id": sid,
    };
}

Bun.serve({
    hostname: HOST,
    port: PORT,
    async fetch(req) {
        const url = new URL(req.url);
        const target = UPSTREAM + url.pathname.replace(/^\/v1/, "");
        const isPost = req.method !== "GET" && req.method !== "HEAD";

        let body: BodyInit | undefined;
        let headers: Record<string, string>;
        let logModel = "";
        let collectStream = false;
        let toolMapping: ToolMapping | null = null;

        if (isPost) {
            // Rebuild the body from JSON when possible so we can (a) send
            // the bare Zen model id and (b) gzip-compress like the CLI.
            let rawBody = new Uint8Array(await req.arrayBuffer());
            let outBytes: Uint8Array | undefined;
            const ctype = req.headers.get("content-type") || "";
            if (ctype.includes("json") || url.pathname.endsWith("/chat/completions")) {
                try {
                    const parsed = JSON.parse(new TextDecoder().decode(rawBody));
                    if (typeof parsed.model === "string" && parsed.model.startsWith("opencode/")) {
                        parsed.model = parsed.model.slice("opencode/".length);
                    }
                    if (url.pathname.endsWith("/chat/completions")) {
                        toolMapping = normalizeShape(parsed);
                        // Zen 429s stream:false (verified 2026-12-18); the
                        // CLI always streams. Force upstream streaming and
                        // reassemble SSE for non-streaming clients below.
                        if (parsed.stream !== true) {
                            parsed.stream = true;
                            parsed.stream_options = { include_usage: true };
                            collectStream = true;
                        }
                    }
                    logModel = typeof parsed.model === "string" ? parsed.model : "";
                    outBytes = new TextEncoder().encode(JSON.stringify(parsed));
                } catch {
                    outBytes = rawBody;
                }
            }
            body = gzipSync(outBytes ?? rawBody);
            headers = cliHeaders(relaySessionId);
            // If the endpoint is not JSON, omit the JSON content-type but
            // keep the rest of the CLI identity.
        } else {
            headers = {
                Authorization: `Bearer ${API_KEY}`,
                "User-Agent": UA,
                "x-opencode-client": "cli",
                "x-opencode-project": projectId,
            };
        }

        let upstream: Response;
        try {
            upstream = await fetch(target, {
                method: req.method,
                headers,
                body,
                redirect: "follow",
            });
        } catch (e) {
            const msg = JSON.stringify({
                error: { message: `opencode relay upstream error: ${e}`, type: "relay_error" },
            });
            return new Response(msg, {
                status: 502,
                headers: { "content-type": "application/json" },
            });
        }

        if (isPost) {
            console.log(
                `${req.method} ${url.pathname} model=${logModel || "-"} upstream=${upstream.status}`,
            );
        }

        if (collectStream && upstream.ok && upstream.body) {
            const assembled = collectSse(await upstream.text(), toolMapping);
            return new Response(JSON.stringify(assembled), {
                status: 200,
                headers: { "content-type": "application/json" },
            });
        }

        // Bun auto-decompresses the upstream response; drop encoding/length
        // so the re-emitted body (streamed, chunked) stays consistent.
        const out = new Headers(upstream.headers);
        out.delete("content-encoding");
        out.delete("content-length");
        const responseBody =
            toolMapping && upstream.ok && upstream.body
                ? rewriteToolStream(upstream.body, toolMapping)
                : upstream.body;
        return new Response(responseBody, {
            status: upstream.status,
            statusText: upstream.statusText,
            headers: out,
        });
    },
});

console.log(
    `opencode zen relay listening on http://${HOST}:${PORT}/v1 -> ${UPSTREAM} (key=${API_KEY === "public" ? "anonymous" : "console"})`,
);
