<div align="center">

# Atlas

### 1 Proxy. All Harness.

**One connection between your AI coding agents and the models you want to use.**

Dark by design. Open source. Yours to run.

</div>

---

## The problem

**You're spending $20–$200 a month on Claude Code.** Then there's Codex. Then you want to try Hermes, OpenCode or another coding agent, and suddenly you're paying for another subscription, buying more API credits and juggling even more keys.

Before you know it, you're spending **hundreds of dollars a month just to use AI coding tools**. And that's before the headache of moving API keys between agents, editing configuration files and fixing things every time something breaks.

> **It doesn't have to be this way.**

---

## The solution

**Use them all for free.**

Atlas connects all your AI coding agents through one proxy, giving you access to **free AI models across your entire setup**.

Claude Code, Codex, Hermes, OpenCode — use them all through Atlas. Switch between agents, experiment with different models and run your entire workflow **without paying for multiple subscriptions or buying separate credits**.

Bring your own API keys if you want premium models, or use free model providers when available.

> **One proxy. Every agent. Free models. No juggling keys.**

---

## What Atlas does

**Atlas sits in the middle.**

```
Your agents  →  Atlas  →  Your models
```

Point your agents at Atlas once. From there, manage your providers, API keys and models from **one central place**.

**Want to get started without configuring anything?** Use the **Kilo** provider to access free models straight away. **No API keys. No OAuth. No subscriptions required.**

Switch between free and premium models without touching a configuration file. Add a key without restarting anything. See exactly what's running, what's connected and what's being used, all from your browser.

---

## Why use it?

### **One setup. Every agent.**

Configure Claude Code, Codex, Hermes, OpenCode or any compatible coding agent once. Atlas handles the routing.

### **Free AI. No keys required.**

Connect through Kilo and start using free models immediately. **No API keys, no OAuth authentication and no provider setup required.**

### **All your providers in one place.**

Connect Kilo, OpenRouter, NVIDIA and other supported providers side by side. Switch between them without reconfiguring every agent.

### **Your keys. Your control.**

Add API keys in bulk, monitor their health and let Atlas rotate between available keys when others hit rate limits or run out of credits.

### **Freedom to choose your models.**

Use free models, premium models or switch between them whenever you want. **You choose the model. Atlas routes to it.** No lock-in. No prescribed defaults.

### **Less configuration.**

**One base URL. One dummy API key.** Every compatible agent connected.

### **Open source.**

MIT licensed. Read the code, fork it, modify it and run it yourself. No black boxes. No restrictions on how you use your own installation.

---

## Supported agents

**Works with your agents. Not just the ones listed here.**

| Agent | What Atlas does |
| --- | --- |
| **Claude Code** | Instant setup with `atlas setup claude` or through the setup wizard. Your settings, permissions and preferences stay untouched. |
| **Codex** | Instant setup with `atlas setup codex` or through the setup wizard. Your existing config is preserved. |
| **Hermes** | Instant setup with `atlas setup hermes` or through the setup wizard. Everything else stays as it was. |
| **Any other agent** | OpenCode, Kilo Code, Pi or any compatible agent. Simply point it at your Atlas proxy and you're connected. |

> Every automated configuration change is **backed up first and can be rolled back**.

**One proxy. Any compatible coding agent.**

---

## Supported providers

| Provider | What you get | Issues & limitations |
| --- | --- | --- |
| **Kilo** | Free model access without API keys or OAuth. | 200 requests per hour per IP address. Add 5 good IPs to a proxy list and get 10,000 requests an hour to never run out of usage. |
| **OpenRouter** | 400+ models, including a free tier. | Free keys are limited to 50 requests per day each. Use a paid API key for higher limits, or bulk add free OpenRouter keys for more usage. |
| **NVIDIA** | Access to NVIDIA NIM inference endpoints and capable models like DeepSeek or Kimi. | Shared infrastructure can experience heavy interference and slow response times. No direct fix; use another provider as a fallback. |

More providers are on the way.

---

## How it works

1. **Install Atlas** — one command.
2. **Choose your provider** — use free Kilo models or add your own API keys.
3. **Connect your agent** — use the setup wizard or run an instant setup command.
4. **You're done** — your agent now runs through Atlas.

That's it.

---

## Installation

### Using npm

```bash
npm install -g atlas-proxy
atlas install
```

### From source

```bash
git clone https://github.com/dommurphy155/atlas.git
cd atlas
./install.sh
```

**Requirements:** Node.js 18+ and Python 3.10+.

The setup wizard handles provider configuration, starts Atlas and offers to connect your agents. It takes about a minute.

---

## Dashboard

Optional, local, and rather good.

```bash
atlas dashboard start
```

Then open **http://localhost:8080** (or whatever dashboard port you selected during installation).

**Manage everything from one interface:**

- **Overview** — system status and activity.
- **Keypool** — API key health and rotation.
- **Models & Routing** — manage models and providers.
- **Integrations** — connected agents and services.
- **Live Requests** — watch requests as they happen.
- **Analytics & Logs** — usage and diagnostics.
- **Configuration & Security** — manage your installation.
- **System** — system settings and status.
- **Chat Workspace** — work with multiple agents and terminals.

Live requests stream as they happen. The key pool shows health at a glance. Model switching is one click. It runs on your machine, bound to localhost, behind a password.

---

## Network configuration

Atlas lets you choose your proxy and dashboard ports during installation — proxy (example `8788`) and dashboard (example `8080`) — and persists your choices in `.env` (`LISTEN_PORT` / `DASHBOARD_PORT`, mirrored to `data/ports_state.json`). Your choices **persist across restarts and updates**.

Every component — proxy, dashboard, `atlas status`, harness setup and the runtime launchers — reads that one selection, and reinstalling never silently reverts it to the defaults.

```bash
atlas ports                       # interactive menu
atlas ports show                  # current proxy/dashboard ports
atlas ports proxy 9000            # change the proxy port
atlas ports dashboard 9001        # change the dashboard port
atlas ports set 9000 9001         # change both
```

Changing the proxy port updates `.env`, the persisted state, the running service and every harness Atlas configured (Claude Code, Codex, Hermes), in that order — an occupied or invalid port is rejected explicitly, never silently swapped for another one.

---

## Chat workspace

The dashboard also ships a **Chat** workspace that drives Claude Code, Codex and Hermes (and real shell terminals) from one interface — **no separate windows**.

- **Agent picker** — each agent shows its real install/route status (green = routed to Atlas).
- **Workspace tabs** — run several agents and terminals at once; switching tabs never restarts a process.
- **Sessions** — create, rename, search, delete; status (active / done / failed) and history persist in SQLite.
- **Real terminals** — genuine PTYs (POSIX `pty`, Windows ConPTY), streamed over WebSocket.
- **Live output** — agent replies stream token-by-token through one multiplexed WebSocket.
- **Notifications** — completion / error events fire a badge + panel that deep-links to the session.

Chat is additive: it reuses the existing harness adapters, auth (session + CSRF + password re-auth for terminals), and design tokens. The plan and research live in `dashboard/chat-workspace/plan/`.

---

## Jailbreak (optional)

Atlas includes an **optional jailbreak prompt** that you can find in the `data/proxy_data/` folder.

**What does it do?**

Normally, jailbreak prompts are pasted into chat or added to an agent's instructions, where they have lower priority.

Atlas takes a different approach. It **injects your custom instructions directly at system level**, giving them higher priority than normal chat messages.

**Why does this matter?**

It allows your custom instructions to take priority over certain built-in restrictions, potentially making models more willing to follow instructions they would otherwise refuse.

> **Limitations:** Not every model can be jailbroken. Stronger models may resist these prompts, and results depend on the model and prompt used.

---

## Common commands

```bash
atlas status       # is it running?
atlas logs         # tail the log
atlas switch       # pick a model
atlas doctor       # diagnose a problem
atlas setup claude # connect an agent
atlas update       # update in place
```

`atlas --help` lists everything.

---

## Why Atlas?

- **Automatic setup** — Atlas configures compatible agents for you.
- **Provider freedom** — Kilo, OpenRouter, NVIDIA and more.
- **Automatic backups** — configuration changes can be rolled back.
- **Built-in dashboard** — monitor and manage everything in one place.
- **Open source** — MIT licensed.

---

## Good to know

- **Local-first:** Atlas listens on `127.0.0.1` by default. Nothing leaves your machine except the requests you make.
- **Your keys stay local:** stored on your machine, never sent anywhere, and masked in the dashboard.
- **Free access:** Kilo provides access to free models without API keys or OAuth, subject to provider limits.
- **Bring your own keys:** connect additional providers for premium models and additional capacity. Atlas doesn't include API credits — you'll need a key from [OpenRouter](https://openrouter.ai/keys) or NVIDIA.
- **Free models are rate-limited.** A single free key will hit limits quickly. Atlas rotates across a pool, so add several if you plan to lean on the free tier.
- **Cross-platform:** macOS, Linux and Windows. Linux and macOS are the most tested.

---

## Support

- **Issues:** [GitHub Issues](https://github.com/dommurphy155/atlas/issues)
- **Source:** [github.com/dommurphy155/atlas](https://github.com/dommurphy155/atlas)
- **Security:** Open a private issue, or email `dommurphy155@outlook.com`

---

## License

MIT. See [LICENSE](LICENSE).

---

<div align="center">

**Atlas** — 1 Proxy. All Harness.

</div>
