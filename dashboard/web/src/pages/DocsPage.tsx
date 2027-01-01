import { useEffect, useMemo, useState, type ReactNode } from "react";
import {
  ArrowRight,
  BookOpen,
  Bot,
  CircleHelp,
  ExternalLink,
  Gauge,
  Layers,
  LayoutDashboard,
  Rocket,
  Search,
  TriangleAlert,
  Workflow,
  X,
} from "lucide-react";
import { Badge, PageHead } from "../components/ui";

/**
 * Docs — standalone help page: seven sections,
 * search filter, section nav and block types, re-skinned to the
 * dashboard's graphite/ember tokens and re-worded for the dashboard
 *
 * Self-contained on purpose: scoped styles ship with the component
 * (`.docs-*`, no clash with shell.css) so wiring it in needs no
 * main.tsx / stylesheet edit. Navigation out to other pages uses the
 * optional `go` prop other pages receive from App; without it those
 * buttons are simply not rendered and the page still stands alone.
 */

type Block =
  | { kind: "p"; text: string }
  | { kind: "list"; items: string[] }
  | { kind: "cards"; items: { title: string; tag?: string; text: string }[] }
  | { kind: "code"; label: string; text: string }
  | { kind: "callout"; title: string; text: string }
  | { kind: "flow"; items: string[] }
  | { kind: "qa"; items: { q: string; a: string }[] };

type Section = {
  id: string;
  title: string;
  icon: ReactNode;
  intro: string;
  blocks: Block[];
};

const GITHUB_URL = "https://github.com/dommurphy155/atlas";

const SECTIONS: Section[] = [
  {
    id: "getting-started",
    title: "Getting Started",
    icon: <Rocket size={16} aria-hidden="true" />,
    intro:
      "Atlas is one local proxy for your coding agents. Set it up once, then switch models and providers from one place instead of reconfiguring every agent.",
    blocks: [
      { kind: "flow", items: ["Choose your agents", "Choose your providers", "You're ready"] },
      {
        kind: "list",
        items: [
          "Choose your agents — Claude Code, Codex, Hermes, OpenCode, Pi. Pick as many as you use (Providers · Agent setup).",
          "Choose your providers — free, no-key, paid and local providers are kept separate (Providers · Models).",
          "Add any API keys under Providers · API Keys. You can change everything later — nothing here is a lock-in.",
        ],
      },
      {
        kind: "code",
        label: "Defaults Atlas sets up for you",
        text: "Proxy      127.0.0.1:8788\nDashboard  127.0.0.1:8080\nRuntime    auto · loopback only",
      },
      {
        kind: "callout",
        title: "Loopback by default",
        text: "The proxy and dashboard listen on your own machine (127.0.0.1) by default — they are not exposed to your network or the internet unless you deliberately change that.",
      },
    ],
  },
  {
    id: "agents",
    title: "Agents",
    icon: <Bot size={16} aria-hidden="true" />,
    intro:
      "Atlas sits between your coding agent and the model provider. Your agent keeps its own interface and workflow — Atlas just decides where its requests go.",
    blocks: [
      {
        kind: "cards",
        items: [
          { title: "Claude Code", text: "The most intelligent coding experience. Point it at Atlas and use any provider or model behind it." },
          { title: "Codex", text: "OpenAI's powerful coding agent, routed through the same Atlas endpoint as everything else." },
          { title: "Hermes", text: "Fast, flexible and open source. Works alongside your other agents on one proxy." },
          { title: "OpenCode", text: "Free models, terminal-native. Use it as your daily driver with Atlas as the backup lane." },
          { title: "Pi", text: "Earendil's minimal terminal agent. Four tools, tiny prompt, routed through Atlas like the rest." },
        ],
      },
      {
        kind: "list",
        items: [
          "Use as many agents as you like — there is no need to pick just one.",
          "Add more agents later, or change your selection, at any time under Providers · Agent setup.",
          "Switching provider or model in Atlas applies centrally, so you do not reconfigure each agent by hand.",
        ],
      },
    ],
  },
  {
    id: "providers",
    title: "Providers",
    icon: <Layers size={16} aria-hidden="true" />,
    intro:
      "Providers run the models. Atlas groups them by cost and access so you can see which are free, which need a key and which charge you.",
    blocks: [
      {
        kind: "cards",
        items: [
          { title: "OpenRouter", tag: "FREE TIER", text: "Many models with one API key, including free models." },
          { title: "NVIDIA", tag: "FREE TIER", text: "Nemotron models and hosted inference endpoints on a free tier." },
          { title: "Groq", tag: "FREE TIER · SMALL LIMITS", text: "GPT-OSS 120B, GPT-OSS 20B and Qwen 3.8 27B. Current published free limits are about 10 RPM, 100 RPD, 8K TPM and 200K TPD per main model, so Groq suits smaller tasks rather than huge contexts. Get a key from console.groq.com/keys." },
          { title: "Kilo", tag: "NO KEY", text: "No API key required. Best for testing, not long tasks." },
          { title: "Local Models", tag: "LOCAL", text: "Run models on your own hardware. Private by default, and no provider account needed." },
        ],
      },
      {
        kind: "p",
        text: "Dahl is trial credits/prepaid, not permanent free access: $0.02 per 1M tokens prepaid, a 100M-token one-time signup grant allocated to a key, and guest keys can expire after 7 days without a request unless topped up. Inferaft requires prepaid credits, a plan or a pass. Free tiers are set by each provider, and limits, queues and model availability can change.",
      },
      {
        kind: "callout",
        title: "Paid and credits-based providers",
        text: "Dahl and Inferaft use credits, a plan or a pass. OpenAI, Anthropic, Google, xAI, DeepSeek, Z.ai, Moonshot, MiniMax, Alibaba, Mistral and Cohere charge your account for use. Atlas does not add a charge, and paid use is clear before selection.",
      },
      {
        kind: "list",
        items: [
          "Add API keys under Providers · API Keys — keys are shown masked, never in plain text.",
          "One key per provider is enough. Atlas does not need pooled or rotated keys.",
          "Local models need enough RAM for the model you pick; smaller quantisations and context sizes fit smaller machines.",
        ],
      },
    ],
  },
  {
    id: "how-atlas-works",
    title: "How Atlas Works",
    icon: <Workflow size={16} aria-hidden="true" />,
    intro:
      "One proxy. Any coding agent. Every agent talks to a single local endpoint, and Atlas forwards each request to the provider and model you have selected.",
    blocks: [
      {
        kind: "flow",
        items: [
          "Claude Code · Codex · Hermes · OpenCode · Pi",
          "Atlas proxy · 127.0.0.1:8788",
          "Free · No-key · Paid · Local providers",
        ],
      },
      {
        kind: "list",
        items: [
          "Your agent sends its normal request to Atlas instead of directly to a provider.",
          "Atlas translates the request for the selected provider and model, then streams the reply back.",
          "Change provider or model once in Atlas and every connected agent follows.",
          "The dashboard (127.0.0.1:8080) is the control panel — the proxy (127.0.0.1:8788) is what your agents connect to.",
        ],
      },
      {
        kind: "p",
        text: "Atlas runs locally, but your prompts still go to whichever provider you selected — a free or paid cloud provider processes them under its own terms. Local models are the option that keeps inference on your own hardware.",
      },
    ],
  },
  {
    id: "dashboard",
    title: "Dashboard",
    icon: <LayoutDashboard size={16} aria-hidden="true" />,
    intro:
      "The dashboard is where you run Atlas day to day: switch providers and models, manage keys, and see what your agents are actually doing.",
    blocks: [
      {
        kind: "cards",
        items: [
          { title: "Overview", text: "Current provider and model, proxy health, recent requests and errors at a glance." },
          { title: "Models", text: "Browse free, no-key, paid and local providers and change provider." },
          { title: "API Keys", text: "Add and manage provider keys. Keys are shown masked, never in plain text." },
          { title: "Logs & Analytics", text: "Live requests, status codes, latency and error rates, so a failing lane is obvious." },
        ],
      },
      { kind: "code", label: "Open the dashboard", text: "http://127.0.0.1:8080" },
      {
        kind: "p",
        text: "If the numbers on two pages ever look different, check the time window each page is reporting — a live tail of recent requests and a since-start total are different views of the same traffic.",
      },
    ],
  },
  {
    id: "faq",
    title: "FAQ",
    icon: <CircleHelp size={16} aria-hidden="true" />,
    intro:
      "The short answers. Anything else belongs on GitHub Issues, where it lands straight with the project.",
    blocks: [
      {
        kind: "qa",
        items: [
          { q: "Is Atlas free?", a: "Atlas itself is yours to run. Free providers cost nothing within their limits, local models run on your hardware, and paid providers bill your own provider account per use — clearly labelled, never mixed into free providers." },
          { q: "Do I need an API key?", a: "Not to start. Kilo needs no key and local models need no account. Free tiers such as OpenRouter and NVIDIA use a free key you add under Providers · API Keys." },
          { q: "Does Atlas replace my coding agent?", a: "No. Claude Code, Codex, Hermes, OpenCode and Pi keep their own interfaces. Atlas is the proxy behind them that chooses the provider and model." },
          { q: "Can I change agents or providers later?", a: "Yes — setup is a starting point, not a lock-in. Change selections, keys and defaults in the dashboard at any time." },
          { q: "What happens when a free lane is rate-limited?", a: "You will see errors such as HTTP 429. That usually means the provider is busy or out of free capacity, not that your key is broken. Wait, switch model, or switch provider under Providers · Models." },
          { q: "Are my prompts private?", a: "The proxy and dashboard are loopback-only by default, but requests are processed by the provider you selected under its terms. Choose a local model if you need inference to stay on your machine." },
        ],
      },
    ],
  },
  {
    id: "troubleshooting",
    title: "Troubleshooting",
    icon: <TriangleAlert size={16} aria-hidden="true" />,
    intro:
      "Most problems are one of four things: the proxy is not running, the wrong address, a missing key, or a busy free lane. Work down this list in order.",
    blocks: [
      {
        kind: "qa",
        items: [
          { q: "My agent cannot connect to Atlas", a: "Check the proxy is running and the agent points at 127.0.0.1:8788. The Overview page shows proxy health — if the dashboard loads but the agent fails, the address in the agent is the first thing to check." },
          { q: "The dashboard will not load", a: "Confirm you are using http://127.0.0.1:8080 on the same machine Atlas runs on. If the page looks stale or half-updated, hard-refresh — an old cached bundle can outlive an update." },
          { q: "Requests fail with 429", a: "That is rate limiting or free capacity at the provider, not a broken key. Wait and retry, pick a different model, or switch providers. Repeated instant retries make it worse." },
          { q: "Model not found / 404", a: "The selected model may have been removed from that provider, or the catalogue is stale. Refresh the model list under Providers · Models and re-select a model the provider currently offers." },
          { q: "A local model will not load", a: "It probably does not fit your available RAM at the chosen quantisation and context size. Try a smaller model, a heavier quantisation, or a shorter context." },
          { q: "Empty or cut-off replies on huge contexts", a: "Very large contexts can make some free lanes return empty or truncated responses. Retry, shorten the context, or switch to a lane with a larger context window." },
        ],
      },
      {
        kind: "callout",
        title: "Still stuck?",
        text: "Open a GitHub Issue with what you selected (agent, provider, model), the exact error, and whether Overview shows the proxy as healthy. Never paste API keys into an issue.",
      },
    ],
  },
];

const blockText = (b: Block): string =>
  b.kind === "p" || b.kind === "callout"
    ? `${b.kind === "callout" ? b.title : ""} ${b.text}`
    : b.kind === "code"
      ? `${b.label} ${b.text}`
      : b.kind === "list" || b.kind === "flow"
        ? b.items.join(" ")
        : b.kind === "cards"
          ? b.items.map((i) => `${i.title} ${i.tag ?? ""} ${i.text}`).join(" ")
          : b.items.map((i) => `${i.q} ${i.a}`).join(" ");

function BlockView({ block }: { block: Block }) {
  switch (block.kind) {
    case "p":
      return <p className="docs-p">{block.text}</p>;
    case "list":
      return (
        <ul className="docs-list">
          {block.items.map((i) => (
            <li key={i}>{i}</li>
          ))}
        </ul>
      );
    case "cards":
      return (
        <div className="docs-cards">
          {block.items.map((i) => (
            <div className="docs-card" key={i.title}>
              <h4>
                {i.title}
                {i.tag && <Badge tone="muted">{i.tag}</Badge>}
              </h4>
              <p>{i.text}</p>
            </div>
          ))}
        </div>
      );
    case "code":
      return (
        <div className="docs-code">
          <span>{block.label}</span>
          <pre>{block.text}</pre>
        </div>
      );
    case "callout":
      return (
        <div className="docs-callout">
          <b>{block.title}</b>
          <p>{block.text}</p>
        </div>
      );
    case "flow":
      return (
        <div className="docs-flow">
          {block.items.map((i, n) => (
            <span className="docs-flow-step" key={i}>
              {n > 0 && <ArrowRight size={15} aria-hidden="true" />}
              <b>{i}</b>
            </span>
          ))}
        </div>
      );
    case "qa":
      return (
        <div className="docs-qa">
          {block.items.map((i) => (
            <div className="docs-qa-item" key={i.q}>
              <h4>{i.q}</h4>
              <p>{i.a}</p>
            </div>
          ))}
        </div>
      );
  }
}

export function DocsPage({ go }: { go?: (page: string) => void }) {
  const [query, setQuery] = useState("");
  const [active, setActive] = useState(SECTIONS[0].id);
  const q = query.trim().toLowerCase();

  const visible = useMemo(
    () =>
      SECTIONS.map((section) => {
        if (!q) return { section, blocks: section.blocks };
        const headHit = `${section.title} ${section.intro}`
          .toLowerCase()
          .includes(q);
        const blocks = headHit
          ? section.blocks
          : section.blocks.filter((b) =>
              blockText(b).toLowerCase().includes(q),
            );
        return { section, blocks };
      }).filter((v) => v.blocks.length > 0),
    [q],
  );

  const jump = (id: string) => {
    setActive(id);
    document
      .getElementById(`docs-${id}`)
      ?.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  /* Scroll-spy. IntersectionObserver against the viewport accounts for
     clipping by the dashboard's inner scroll container, so no need to
     hunt for whichever element actually scrolls (the POC's bug). */
  useEffect(() => {
    const els = visible
      .map((v) => document.getElementById(`docs-${v.section.id}`))
      .filter((el): el is HTMLElement => el !== null);
    if (!els.length) return;
    const seen = new Map<string, number>();
    const io = new IntersectionObserver(
      (entries) => {
        for (const e of entries) seen.set(e.target.id, e.intersectionRatio);
        let best = "";
        let bestRatio = 0;
        for (const el of els) {
          const ratio = seen.get(el.id) ?? 0;
          if (ratio > bestRatio) {
            bestRatio = ratio;
            best = el.id;
          }
        }
        if (best) {
          const id = best.replace(/^docs-/, "");
          setActive((prev) => (prev === id ? prev : id));
        }
      },
      { rootMargin: "-72px 0px -55% 0px", threshold: [0, 0.1, 0.5, 1] },
    );
    els.forEach((el) => io.observe(el));
    return () => io.disconnect();
  }, [visible]);

  return (
    <div className="docs">
      <style>{DOCS_CSS}</style>
      <PageHead
        title="Docs"
        sub="One proxy. Any coding agent."
        actions={
          <a
            className="btn btn-ghost"
            href={GITHUB_URL}
            target="_blank"
            rel="noreferrer"
          >
            GitHub <ExternalLink size={14} aria-hidden="true" />
          </a>
        }
      />
      <div className="docs-layout">
        <aside className="docs-side">
          <label className="docs-search">
            <Search size={15} aria-hidden="true" />
            <input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search docs…"
              aria-label="Search docs"
            />
            {query && (
              <button
                type="button"
                onClick={() => setQuery("")}
                aria-label="Clear search"
              >
                <X size={14} aria-hidden="true" />
              </button>
            )}
          </label>
          <nav className="docs-nav" aria-label="Documentation sections">
            {SECTIONS.map((s) => {
              const shown = visible.some((v) => v.section.id === s.id);
              return (
                <button
                  key={s.id}
                  type="button"
                  disabled={!shown}
                  className={active === s.id && shown ? "active" : ""}
                  aria-current={active === s.id && shown ? "true" : undefined}
                  onClick={() => jump(s.id)}
                >
                  {s.icon}
                  <span>{s.title}</span>
                </button>
              );
            })}
          </nav>
          <div className="docs-side-foot">
            <p>Source, releases and issues live on GitHub.</p>
            <a href={GITHUB_URL} target="_blank" rel="noreferrer">
              dommurphy155/atlas
              <ExternalLink size={12} aria-hidden="true" />
            </a>
          </div>
        </aside>

        <div className="docs-main">
          <div className="docs-hero">
            <Badge tone="info">
              <Gauge size={12} aria-hidden="true" /> Atlas documentation
            </Badge>
            <h2>
              One proxy. <em>Any</em> coding agent.
            </h2>
            <p>
              Everything you need to run Claude Code, Codex, Hermes and
              OpenCode through one local endpoint — free, no-key, paid and
              local providers, all in one place.
            </p>
            {q && (
              <p className="docs-result-count" role="status">
                {visible.length} section{visible.length === 1 ? "" : "s"}{" "}
                matching “{query.trim()}”
              </p>
            )}
          </div>

          {visible.map(({ section, blocks }) => (
            <section
              className="docs-section"
              id={`docs-${section.id}`}
              key={section.id}
            >
              <h3>
                {section.icon}
                {section.title}
              </h3>
              <p className="docs-intro">{section.intro}</p>
              {blocks.map((b, i) => (
                <BlockView block={b} key={i} />
              ))}
            </section>
          ))}

          {visible.length === 0 && (
            <div className="docs-empty">
              <Search size={28} aria-hidden="true" />
              <h3>No matches for “{query.trim()}”</h3>
              <p>Try “provider”, “429”, “local” or “dashboard”.</p>
              <button
                type="button"
                className="btn btn-ghost"
                onClick={() => setQuery("")}
              >
                Clear search
              </button>
            </div>
          )}

          <footer className="docs-foot">
            {go && (
              <>
                <button
                  type="button"
                  className="btn btn-ghost"
                  onClick={() => go("harnesses")}
                >
                  Agent setup
                </button>
                <button
                  type="button"
                  className="btn btn-primary"
                  onClick={() => go("models")}
                >
                  Choose a model <ArrowRight size={15} aria-hidden="true" />
                </button>
              </>
            )}
            <a
              className="btn btn-ghost"
              href={`${GITHUB_URL}/issues`}
              target="_blank"
              rel="noreferrer"
            >
              <BookOpen size={15} aria-hidden="true" /> GitHub Issues
            </a>
          </footer>
        </div>
      </div>
    </div>
  );
}

export default DocsPage;

/* Scoped to .docs — dashboard tokens only, no gradients/glow, hairline
   borders, tight radii (same register as shell.css). */
const DOCS_CSS = `
.docs-layout{display:grid;grid-template-columns:220px minmax(0,1fr);gap:var(--s-7);align-items:start}
.docs-side{position:sticky;top:calc(var(--topbar-h) + var(--s-4));display:flex;flex-direction:column;gap:var(--s-4);min-width:0}
.docs-search{display:flex;align-items:center;gap:var(--s-2);background:var(--surface);border:1px solid var(--border-soft);border-radius:var(--r-2);padding:0 var(--s-3);color:var(--text-3)}
.docs-search:focus-within{border-color:var(--accent-line)}
.docs-search input{flex:1;min-width:0;background:none;border:none;outline:none;color:var(--text);font:inherit;font-size:var(--t-sm);padding:8px 0}
.docs-search input::placeholder{color:var(--text-disabled)}
.docs-search button{background:none;border:none;color:var(--text-3);cursor:pointer;display:grid;place-items:center;padding:2px}
.docs-nav{display:flex;flex-direction:column;gap:2px}
.docs-nav button{display:flex;align-items:center;gap:var(--s-2);background:none;border:1px solid transparent;border-radius:var(--r-1);color:var(--text-2);font:inherit;font-size:var(--t-sm);text-align:left;padding:7px var(--s-3);cursor:pointer;transition:background var(--dur-fast) var(--ease),color var(--dur-fast) var(--ease)}
.docs-nav button:hover:not(:disabled){background:var(--surface-2);color:var(--text)}
.docs-nav button.active{background:var(--accent-wash);border-color:var(--accent-line);color:var(--text)}
.docs-nav button.active svg{color:var(--accent)}
.docs-nav button:disabled{color:var(--text-disabled);cursor:not-allowed}
.docs-side-foot{border-top:1px solid var(--border-soft);padding-top:var(--s-3);font-size:var(--t-xs);color:var(--text-3);display:flex;flex-direction:column;gap:var(--s-1)}
.docs-side-foot a{display:inline-flex;align-items:center;gap:5px;color:var(--text-2);text-decoration:none;font-family:var(--font-mono)}
.docs-side-foot a:hover{color:var(--accent-hover)}
.docs-main{min-width:0;max-width:820px}
.docs-hero{margin-bottom:var(--s-7)}
.docs-hero .badge{display:inline-flex;align-items:center;gap:5px}
.docs-hero h2{font-size:28px;font-weight:650;letter-spacing:-.01em;line-height:1.2;margin:var(--s-3) 0 var(--s-2)}
.docs-hero h2 em{font-style:normal;color:var(--accent)}
.docs-hero p{color:var(--text-2);font-size:var(--t-md);line-height:var(--lh-normal);max-width:62ch}
.docs-result-count{margin-top:var(--s-3);font-size:var(--t-sm)!important;color:var(--text-3)!important}
.docs-section{scroll-margin-top:calc(var(--topbar-h) + var(--s-4));padding:var(--s-6) 0;border-top:1px solid var(--border-soft)}
.docs-section:first-of-type{border-top:none;padding-top:0}
.docs-section h3{display:flex;align-items:center;gap:var(--s-2);font-size:var(--t-lg);font-weight:650;margin-bottom:var(--s-2)}
.docs-section h3 svg{color:var(--accent)}
.docs-intro{color:var(--text-2);line-height:var(--lh-normal);max-width:68ch;margin-bottom:var(--s-4)}
.docs-p{color:var(--text-2);line-height:var(--lh-normal);max-width:68ch;margin:var(--s-4) 0}
.docs-list{margin:var(--s-4) 0;padding-left:18px;color:var(--text-2);line-height:var(--lh-normal);max-width:68ch;display:flex;flex-direction:column;gap:var(--s-1)}
.docs-list li::marker{color:var(--accent)}
.docs-cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:var(--s-3);margin:var(--s-4) 0}
.docs-card{background:var(--surface);border:1px solid var(--border-soft);border-radius:var(--r-3);padding:var(--s-4)}
.docs-card h4{display:flex;align-items:center;gap:var(--s-2);flex-wrap:wrap;font-size:var(--t-md);font-weight:600;margin-bottom:var(--s-1)}
.docs-card p{color:var(--text-2);font-size:var(--t-sm);line-height:var(--lh-normal)}
.docs-code{background:var(--surface);border:1px solid var(--border-soft);border-radius:var(--r-3);padding:var(--s-4);margin:var(--s-4) 0;overflow-x:auto}
.docs-code span{display:block;font-size:var(--t-xs);color:var(--text-3);text-transform:uppercase;letter-spacing:.06em;margin-bottom:var(--s-2)}
.docs-code pre{font-family:var(--font-mono);font-size:var(--t-sm);line-height:1.6;color:var(--text)}
.docs-callout{background:var(--accent-wash);border:1px solid var(--accent-line);border-radius:var(--r-3);padding:var(--s-4);margin:var(--s-4) 0}
.docs-callout b{display:block;margin-bottom:var(--s-1)}
.docs-callout p{color:var(--text-2);line-height:var(--lh-normal);max-width:68ch}
.docs-flow{display:flex;flex-wrap:wrap;align-items:center;gap:var(--s-2);margin:var(--s-4) 0}
.docs-flow-step{display:inline-flex;align-items:center;gap:var(--s-2);color:var(--text-3)}
.docs-flow-step b{background:var(--surface-2);border:1px solid var(--border-soft);border-radius:var(--r-pill);color:var(--text);font-weight:550;font-size:var(--t-sm);padding:6px var(--s-3)}
.docs-qa{display:flex;flex-direction:column}
.docs-qa-item{padding:var(--s-4) 0;border-top:1px solid var(--border-soft)}
.docs-qa-item:first-child{border-top:none;padding-top:0}
.docs-qa-item h4{font-size:var(--t-md);font-weight:600;margin-bottom:var(--s-1)}
.docs-qa-item p{color:var(--text-2);line-height:var(--lh-normal);max-width:68ch}
.docs-empty{display:flex;flex-direction:column;align-items:flex-start;gap:var(--s-2);color:var(--text-3);padding:var(--s-7) 0}
.docs-empty h3{color:var(--text);font-size:var(--t-lg)}
.docs-empty p{color:var(--text-2)}
.docs-foot{display:flex;flex-wrap:wrap;gap:var(--s-3);border-top:1px solid var(--border-soft);padding-top:var(--s-5);margin-top:var(--s-2)}
.docs-foot a{text-decoration:none}
@media (max-width:900px){
  .docs-layout{grid-template-columns:minmax(0,1fr);gap:var(--s-5)}
  .docs-side{position:static}
  .docs-nav{flex-direction:row;flex-wrap:wrap}
  .docs-nav button{border-color:var(--border-soft)}
  .docs-side-foot{display:none}
  .docs-hero h2{font-size:23px}
}
`;
