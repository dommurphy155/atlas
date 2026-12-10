<div align="center">

# Atlas

### 1 Proxy. All Harness.

**One connection between your AI coding agents and the models you want to use.**

Dark by design. Open source. Yours to run.

</div>

---

## The problem

You have three coding agents installed. Each one wants its own endpoint, its own key, its own configuration file. You have keys for two providers. Every time you switch model, you edit a different file in a different place.

It works. It's just tedious, and it breaks every time something updates.

## What Atlas does

Atlas sits in the middle.

```
Your agents  →  Atlas  →  Your models
```

Point your agents at Atlas once. Then manage every provider, key and model from one place.

Switch from a free model to a paid one without touching a config file. Add a key without restarting anything. See what's running, right now, in a browser tab.

## Why use it

**One setup, every agent.** Configure Claude Code, Codex or Hermes once. Atlas handles the rest.

**One place for your providers.** OpenRouter and NVIDIA, side by side. Switch between them in a click.

**Keys, managed.** Add keys in bulk, see which are healthy, and let Atlas rotate around the ones that are rate-limited or out of credit.

**Freedom to choose your model.** You pick the model. Atlas routes to it. No lock-in, no prescribed default.

**Less configuration.** One base URL, one dummy key, done.

**Open source.** MIT licensed. Read it, fork it, change it, run it yourself.

## Supported agents

| Agent           | What Atlas does                                                                |
| --------------- | ------------------------------------------------------------------------------ |
| **Claude Code** | Points it at Atlas. Your settings, permissions and preferences stay untouched. |
| **Codex**       | Adds Atlas as a model provider. Your existing config is preserved.             |
| **Hermes**      | Routes it through Atlas. Everything else stays as it was.                      |

Every change is backed up first and can be rolled back.

## Supported providers

| Provider       | What you get                        |
| -------------- | ----------------------------------- |
| **OpenRouter** | 400+ models, including a free tier. |
| **NVIDIA**     | NIM inference endpoints.            |

More providers are on the way.

## How it works

1. **Install Atlas.** One command.
2. **Add your key.** Atlas asks for it during setup.
3. **Connect your agent.** Pick from a menu. Atlas edits the right file for you.
4. **Done.** Your agent is now running through Atlas.

That's the whole thing.

## Install

**npm (macOS, Linux, Windows)**

```bash
npm install -g atlas-proxy
atlas install
```

**From source**

```bash
git clone https://github.com/dommurphy155/atlas.git
cd atlas
./install.sh
```

You'll need Node 18+ and Python 3.10+.

The setup wizard walks you through keys, starts Atlas, and offers to connect your agent. It takes about a minute.

## The dashboard

Optional, local, and rather good.

```bash
atlas dashboard start
```

Then open **http://localhost:8080** (or whatever dashboard port you selected
during installation).

### Ports

The installer asks which local ports to use — proxy (example `8788`) and
dashboard (example `8080`) — and persists your choices in `.env`
(`LISTEN_PORT` / `DASHBOARD_PORT`, mirrored to `data/ports_state.json`).
Every component (proxy, dashboard, `atlas status`, harness setup and the
runtime launchers) reads that one selection, and reinstalling never
silently reverts it to the defaults.

```bash
atlas ports                       # interactive menu
atlas ports show                  # current proxy/dashboard ports
atlas ports proxy 9000            # change the proxy port
atlas ports dashboard 9001        # change the dashboard port
atlas ports set 9000 9001         # change both
```

Changing the proxy port updates `.env`, the persisted state, the running
service and every harness Atlas configured (Claude Code, Codex, Hermes),
in that order — an occupied or invalid port is rejected explicitly, never
silently swapped for another one.

Eleven views: Overview, Keypool, Models & Routing, Integrations, Live Requests, Analytics, Logs, Configuration, System, Security — plus the Chat workspace below.

Live requests stream as they happen. The key pool shows health at a glance. Model switching is one click. It runs on your machine, bound to localhost, behind a password.

### Chat — multi-agent workspace

The dashboard also ships a **Chat** workspace that drives Claude Code, Codex and Hermes (and real shell terminals) from one interface — no separate windows.

- **Agent picker** — each agent shows its real install/route status (green = routed to Atlas).
- **Workspace tabs** — run several agents and terminals at once; switching tabs never restarts a process.
- **Sessions** — create, rename, search, delete; status (active / done / failed) and history persist in SQLite.
- **Real terminals** — genuine PTYs (POSIX `pty`, Windows ConPTY), streamed over WebSocket.
- **Live output** — agent replies stream token-by-token through one multiplexed WebSocket.
- **Notifications** — completion / error events fire a badge + panel that deep-links to the session.

Chat is additive: it reuses the existing harness adapters, auth (session + CSRF + password re-auth for terminals), and design tokens. The plan and research live in `dashboard/chat-workspace/plan/`.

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

## What makes Atlas different

Most proxies make you configure them. Atlas configures your agents for you — with backups, and a rollback if it fails.

Most proxies give you one provider. Atlas gives you a menu.

Most proxies are a config file. Atlas has a dashboard you'll actually want to leave open.

## Good to know

- **Runs locally.** Atlas listens on `127.0.0.1`. Nothing leaves your machine except the requests you make.
- **Your keys stay yours.** Stored on your machine, never sent anywhere, masked in the UI.
- **You bring the keys.** Atlas doesn't include API credits. You'll need a key from [OpenRouter](https://openrouter.ai/keys) or NVIDIA.
- **Free models are rate-limited.** A single free key will hit limits quickly. Atlas rotates across a pool, so add several if you plan to lean on the free tier.
- **macOS, Linux and Windows.** Linux and macOS are the most tested.

## Support

- **Issues:** [GitHub Issues](https://github.com/dommurphy155/atlas/issues)
- **Source:** [github.com/dommurphy155/atlas](https://github.com/dommurphy155/atlas)
- **Security:** open a private issue, or email `dommurphy155@outlook.com`

## License

MIT. See [LICENSE](LICENSE).

---

<div align="center">

**Atlas** — 1 Proxy. All Harness.

</div>
