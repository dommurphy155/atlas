<div align="center">

![Atlas — 1 Proxy. All Harness.](assets/banner.png)

**One local endpoint between your AI coding agents and the models you want to use.**

[![Support Atlas on Ko-fi](https://img.shields.io/badge/%E2%98%95_Support_Atlas_on_Ko--fi-72a4f2?style=for-the-badge&logo=ko-fi&logoColor=white)](https://ko-fi.com/O5B82DCUO1)

Atlas is free. If it helps you, a coffee keeps it going.

[![License: MIT](https://img.shields.io/badge/License-MIT-black.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-black.svg)](pyproject.toml)
[![Platform](https://img.shields.io/badge/Platform-Linux%20%7C%20macOS%20%7C%20Windows-black.svg)](#installation)

</div>

Point Claude Code, Codex, Hermes, OpenCode, Pi — or any OpenAI/Anthropic-compatible agent — at Atlas once. Switch providers and models from one place, without editing every agent's config or juggling keys between tools.

```
Your agents  →  Atlas (127.0.0.1:8788)  →  Free · Paid · Local models
```

## Quickstart

```bash
npm install -g atlas-proxy
atlas install        # guided setup: provider, ports, agent wiring
atlas switch         # pick a provider/model (arrows + Enter)
atlas status         # is it running?
```

No key handy? Pick **Kilo** in the selector and start on free models immediately — no API key, no OAuth, no subscription.

## Provider selector

`atlas switch` is a clean interactive menu — arrow keys, Enter to select, Esc to go back:

```
Provider  ↑↓ move · Enter select · Esc back
FREE — API KEY REQUIRED
  OpenRouter       50 req/day per API key
  NVIDIA           generous free tier · slower
  Dahl             signup token grant
  Inferaft         DeepSeek V4.1 Flash · 5M tok/day
FREE — NO API KEY
❯ Kilo             200 req/hour per IP  ● current
PAID — BILLED TO YOUR ACCOUNT
  More providers…  OpenAI, Anthropic, Google +8
LOCAL MODELS
  Local model      run on your own hardware
```

## Providers

| Tier | Providers | Notes |
| --- | --- | --- |
| **Free — no key** | Kilo | 200 requests/hour per IP. Zero setup. |
| **Free — API key** | OpenRouter · NVIDIA · Dahl · Inferaft | Free tiers/allowances; limits vary by provider. |
| **Paid — billed to you** | OpenAI · Anthropic · Google · xAI · DeepSeek · Z.ai · Moonshot · MiniMax · Alibaba · Mistral · Cohere | Bring your own key. Atlas never marks up usage. |
| **Local models** | Your own hardware | Connect an existing server, or let Atlas discover, download and run a GGUF model for you. |

## Local models

Atlas can inspect your hardware (GPU/VRAM, RAM, disk, backends), recommend models that actually fit, and handle the rest:

- Browse **recommended / popular** models, search **Hugging Face**, or paste a **HF repo / GGUF URL / local path**
- Pick quantisation from files that actually exist, with size and memory estimates (labelled as estimates)
- Choose context length, GPU offload and other runtime options — or accept the defaults
- Download with progress, speed and resume; managed `llama.cpp` runtime, loopback-only
- Install several models and switch between them: `atlas models list|install|switch|remove`

Already running Ollama, LM Studio or `llama-server`? Connect it instead — Atlas detects and uses it.

## Supported agents

| Agent | Setup |
| --- | --- |
| **Claude Code** | `atlas setup claude` |
| **Codex** | `atlas setup codex` |
| **Hermes** | `atlas setup hermes` |
| **OpenCode** | Dashboard → Agent setup (config merged, backup kept) |
| **Pi** | `atlas setup pi` |
| **Anything compatible** | Point its base URL at Atlas with any dummy API key. |

Every automated config change is backed up first and can be rolled back. Your existing settings stay untouched.

## Dashboard

Optional, local, dark:

```bash
atlas dashboard start   # then open http://localhost:8080
```

Overview with provider/model switching, API keys for every provider, models, live requests, analytics, logs, services, security, appearance themes, and agent setup — bound to localhost, behind a password. No password prompts once you're logged in. Works on phone, tablet and desktop.

### Chat

A full chat workspace for every agent, in the dashboard:

- **Claude Code, Codex, Hermes, OpenCode and Pi** side by side — switch agent with one tap, logos and all
- **Multi-Chat** — one group thread where Hermes orchestrates, Claude writes and Codex reviews
- Real **terminals** in tabs, with a touch key bar (`^C` `^Z` `^D` Tab Esc arrows) on phone/tablet
- Live thinking stream, model + permission pickers in the composer, collapsible session history
- Starfield chat, full-bleed layout, keyboard-flush composer on iPad/phone

![Atlas chat — new session](assets/chat.png)

## Common commands

```bash
atlas status        # is it running?
atlas switch        # pick provider/model
atlas models        # manage local models
atlas setup claude  # connect an agent
atlas doctor        # diagnose a problem
atlas logs          # tail the log
atlas update        # update in place
atlas --help        # everything else
```

## Installation

**npm (recommended):**

```bash
npm install -g atlas-proxy
atlas install
```

**From source:**

```bash
git clone https://github.com/dommurphy155/atlas.git
cd atlas
./install.sh        # Windows: install.ps1
```

**Requirements:** Python 3.10+, Node.js 18+. Linux and macOS are the most tested; Windows is supported.

Ports are chosen during install (proxy default `8788`, dashboard default `8080`) and persist across restarts and updates. Change them any time with `atlas ports`.

## Good to know

- **Local-first.** Atlas listens on `127.0.0.1` by default. Nothing leaves your machine except the model requests you make.
- **Your keys stay local**, stored on your machine and masked in the dashboard.
- **Free means rate-limited.** Free tiers have real limits; Atlas shows them in the selector so there are no surprises.
- **Paid means billed.** Paid providers charge your own account at their rates. Atlas adds nothing.
- **Open source.** MIT licensed — read it, fork it, run it yourself.

## Support

Atlas is free. If it helps you, you can support it:

[![Support Atlas on Ko-fi](https://img.shields.io/badge/Support%20Atlas-Ko--fi-72a4f2.svg)](https://ko-fi.com/O5B82DCUO1)

- **Issues:** [GitHub Issues](https://github.com/dommurphy155/atlas/issues)
- **Security:** see [SECURITY.md](SECURITY.md)
- **Contributing:** see [CONTRIBUTING.md](CONTRIBUTING.md)

## License

MIT. See [LICENSE](LICENSE).

<div align="center">

**Atlas** — 1 Proxy. All Harness.

</div>
