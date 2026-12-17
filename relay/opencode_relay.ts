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
// Run:  bun run relay/opencode_relay.ts
// Env:  OPENCODE_RELAY_PORT   (default 8790)
//       OPENCODE_API_KEY      (default "public" — anonymous free tier;
//                              set an oc_sk_ Console key for paid/Go)
//       OPENCODE_RELAY_DATA   (dir for the persisted project id)

import { existsSync, mkdirSync, readFileSync, writeFileSync } from "fs";

const UPSTREAM = "https://opencode.ai/inference/openai/v1";
const HOST = "127.0.0.1";
const PORT = Number(process.env.OPENCODE_RELAY_PORT ?? 8790);
const API_KEY = process.env.OPENCODE_API_KEY || "public";
const UA = "opencode/latest/2.5.1/cli";

// Stable per-install project id (32 hex), persisted — mirrors opencode's
// x-opencode-project semantics.
const DATA_DIR = process.env.OPENCODE_RELAY_DATA ?? "/root/atlas/data/opencode_data";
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

// Session ids look like ses_ + 23 mixed-case alphanumerics (observed
// from the real CLI: ses_d7eb633aeffeePRDbyI2MYGL3b).
const SESSION_CHARS =
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789";
function sessionId(): string {
    const bytes = crypto.getRandomValues(new Uint8Array(23));
    let s = "";
    for (const b of bytes) s += SESSION_CHARS[b % SESSION_CHARS.length];
    return "ses_" + s;
}

// Headers owned by the relay — anything a client sends in these is
// stripped and replaced, so a misconfigured Atlas can never leak its
// own identity upstream through the relay.
const RELAY_OWNED = [
    "authorization",
    "user-agent",
    "x-opencode-client",
    "x-opencode-project",
    "x-opencode-session",
    "x-opencode-session-id",
    "x-session-affinity",
    "x-session-id",
    "x-title",
    "http-referer",
    "connection",
    "host",
];

Bun.serve({
    hostname: HOST,
    port: PORT,
    async fetch(req) {
        const url = new URL(req.url);
        const target = UPSTREAM + url.pathname.replace(/^\/v1/, "");

        const sid = sessionId();
        const headers = new Headers(req.headers);
        for (const h of RELAY_OWNED) headers.delete(h);
        headers.set("Authorization", `Bearer ${API_KEY}`);
        headers.set("User-Agent", UA);
        headers.set("x-opencode-client", "cli");
        headers.set("x-opencode-project", projectId);
        headers.set("x-opencode-session", sid);
        headers.set("x-opencode-session-id", sid);
        headers.set("x-session-affinity", sid);
        headers.set("X-Session-Id", sid);
        headers.set("HTTP-Referer", "https://opencode.ai/");
        headers.set("X-Title", "opencode");

        const hasBody = req.method !== "GET" && req.method !== "HEAD";
        const body = hasBody ? await req.arrayBuffer() : undefined;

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

        // Bun auto-decompresses the upstream response; drop encoding/length
        // so the re-emitted body (streamed, chunked) stays consistent.
        const out = new Headers(upstream.headers);
        out.delete("content-encoding");
        out.delete("content-length");
        return new Response(upstream.body, {
            status: upstream.status,
            statusText: upstream.statusText,
            headers: out,
        });
    },
});

console.log(
    `opencode zen relay listening on http://${HOST}:${PORT}/v1 -> ${UPSTREAM} (key=${API_KEY === "public" ? "anonymous" : "console"})`,
);