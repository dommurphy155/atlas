import { useMemo, useState, type ReactNode } from "react";
import {
  BellRing, BrainCircuit, Columns3, Gauge, GitBranch, KeyRound, Layers,
  MessageSquare, Mic, MonitorSmartphone, Network, Palette, Search,
  ShieldCheck, Sparkles, Terminal, Users, Workflow, X, Zap,
} from "lucide-react";
import { PageHead } from "../components/ui";
import ProviderLogo from "../components/ProviderLogo";
import AgentIcon from "./chat/AgentIcon";

type Feature = { title: string; text: string; icon?: ReactNode; tag?: string };
type Section = { id: string; title: string; intro: string; icon: ReactNode; features: Feature[] };

const agent = (id: string) => <AgentIcon agent={id} size={22} />;
const provider = (id: string, label: string) => <ProviderLogo providerKey={id} label={label} size={18} />;

const SECTIONS: Section[] = [
  {
    id: "agents", title: "Agents", icon: <Users size={17} />,
    intro: "Use the coding agents you already like. Atlas gives them one place to run and one model choice to share.",
    features: [
      { title: "Atlas Operator", tag: "VOICE + TEXT", icon: agent("atlas"), text: "Ask Atlas to inspect sessions, delegate work, switch models, change settings and report back when jobs finish." },
      { title: "Claude Code", icon: agent("claude"), text: "Run Claude Code through Atlas and choose the provider and model behind it." },
      { title: "Codex", icon: agent("codex"), text: "Use Codex in the same dashboard, sessions and model setup as your other agents." },
      { title: "Hermes", icon: agent("hermes"), text: "Hermes can orchestrate work, review progress and coordinate Multi-Chat." },
      { title: "OpenCode", icon: agent("opencode"), text: "Terminal-native agent with its native free lane kept available inside OpenCode." },
      { title: "Pi", icon: agent("pi"), text: "Small, fast terminal agent routed through Atlas like the rest." },
    ],
  },
  {
    id: "voice", title: "Voice and wake word", icon: <Mic size={17} />,
    intro: "Talk to Atlas without hunting through sessions. Voice needs microphone permission and works best in the installed app or a supported browser.",
    features: [
      { title: "Say “Atlas”", tag: "WAKE WORD", text: "Wake Atlas in place, then give the command. The logo pulses while it listens instead of opening a menu." },
      { title: "Hands-free call", text: "Continuous listening, spoken replies and barge-in: interrupt Atlas while it is speaking or thinking." },
      { title: "Delegate by voice", text: "Ask Atlas to find a Claude, Codex or Hermes session, send it instructions and tell you when it finishes." },
      { title: "Approvals in call", text: "Approval cards appear inside the call. You tap Allow or Decline; a spoken yes never approves an action." },
      { title: "Mini call player", text: "Minimise the call, drag it to the screen edge and keep browsing while the conversation continues." },
      { title: "Readable speech", text: "Paths and code are normalised before speaking, so replies sound like speech instead of punctuation being read aloud." },
    ],
  },
  {
    id: "chat", title: "Chat", icon: <MessageSquare size={17} />,
    intro: "A full agent workspace, not a plain message box.",
    features: [
      { title: "Live work view", text: "See thinking summaries, tool calls, file reads, edits, diffs, commands and test results as work happens." },
      { title: "Ambient thinking", text: "Two readable lines show what the agent is doing without turning the chat into a wall of reasoning." },
      { title: "Send while working", text: "Queue follow-up messages while an agent is busy. Stop and send can be used together when you need to redirect it." },
      { title: "Sessions and folders", text: "Resume native and dashboard sessions, organise them in folders and keep history when switching agents." },
      { title: "Attachments and pasted text", text: "Attach files or paste long text as a compact chip you can preview, edit or remove before sending." },
      { title: "Split panes", text: "Open up to four mixed panes on larger screens, including chats and terminal. Phones use a two-pane limit." },
    ],
  },
  {
    id: "multi", title: "Multi-Chat room", icon: <Workflow size={17} />,
    intro: "Put agents in one room when a task benefits from more than one set of eyes.",
    features: [
      { title: "Hermes orchestrates", icon: agent("hermes"), text: "Hermes coordinates the room, breaks work down and keeps the group moving." },
      { title: "Claude writes", icon: agent("claude"), text: "Claude is the sole writer, which avoids several agents editing the same files at once." },
      { title: "Codex reviews", icon: agent("codex"), text: "Codex stays read-only and reviews the work before it is accepted." },
      { title: "One group thread", icon: agent("multi"), text: "Messages, delegation and results stay visible in one shared conversation." },
    ],
  },
  {
    id: "models", title: "Providers and models", icon: <Network size={17} />,
    intro: "Free, no-key, local and paid choices stay separate, so costs and limits are clear before you switch.",
    features: [
      { title: "Hot switching", tag: "NO RESTART", icon: <Zap size={20} />, text: "Change provider or model from the picker and the next request uses it. The proxy does not need restarting." },
      { title: "Kilo", tag: "NO KEY", icon: provider("kilo", "Kilo"), text: "Start without an API key. Best for trying Atlas and smaller tasks, not long agent runs." },
      { title: "OpenRouter", tag: "FREE TIER", icon: provider("openrouter", "OpenRouter"), text: "Many models behind one key, including free models with provider limits." },
      { title: "NVIDIA", tag: "FREE TIER", icon: provider("nvidia", "NVIDIA"), text: "Hosted NVIDIA models on a free tier, subject to capacity and rate limits." },
      { title: "Groq", tag: "FREE · SMALL LIMITS", icon: provider("groq", "Groq"), text: "Fast hosted models. Free limits are small, so it suits lighter work rather than huge contexts." },
      { title: "Local models", tag: "YOUR HARDWARE", icon: <MonitorSmartphone size={20} />, text: "Run supported models on your own machine with managed llama-server, plus Ollama and LM Studio detection." },
      { title: "Paid providers", tag: "BILLED BY PROVIDER", icon: <KeyRound size={20} />, text: "Use your own OpenAI, Anthropic, Google, xAI, DeepSeek and other provider accounts. Atlas does not resell credits." },
      { title: "Trial and prepaid lanes", text: "Dahl is trial credits or prepaid. Inferaft needs credits or a plan. Neither is labelled permanent free." },
      { title: "Key rotation and failover", text: "Atlas supports multiple authorised free/paid tier keys, with cooldowns and failover when a key hits a retryable limit." },
      { title: "Translation layer", text: "Agents and models speak different tool, reasoning and endpoint formats. Atlas translates between them so switching does not break the agent." },
    ],
  },
  {
    id: "control", title: "Control and safety", icon: <ShieldCheck size={17} />,
    intro: "Powerful actions stay visible and under your control.",
    features: [
      { title: "Approval cards", text: "Review sensitive actions before they run, allow once, remember a rule for 30 days or decline." },
      { title: "Human tool labels", text: "Tool activity is explained in plain language. Raw arguments stay behind Details." },
      { title: "Local keys", text: "Provider keys stay on your machine. Atlas is not a pooled-key service and does not sell access to other people's keys." },
      { title: "Loopback by default", text: "Dashboard and proxy listen locally by default. Remote access is something you deliberately connect." },
      { title: "Account security", text: "Dashboard password, login lockout, remembered sign-in and machine-token rotation or disconnect controls." },
      { title: "Audit and logs", text: "Live requests, logs, analytics, Git state and service health are available from Monitoring." },
    ],
  },
  {
    id: "memory", title: "Memory and delegation", icon: <BrainCircuit size={17} />,
    intro: "Atlas Operator can remember useful context and keep track of work you hand off.",
    features: [
      { title: "Built-in memory", text: "Operator memory is self-contained and editable. It does not depend on Obsidian or a personal vault setup." },
      { title: "Delegation watcher", text: "When Atlas delegates a job, it watches for completion, failure or approval and reports back once." },
      { title: "Finished-work alerts", icon: <BellRing size={20} />, text: "Get a bell, push notification or spoken update when delegated work finishes or needs you." },
      { title: "Brain picker", text: "Choose the model Operator thinks with, or leave Auto-Free to pick a suitable free lane." },
    ],
  },
  {
    id: "app", title: "App and appearance", icon: <Palette size={17} />,
    intro: "Built for iPad, phone and monitor, with the same workspace across them.",
    features: [
      { title: "Installable PWA", text: "Install Atlas to the home screen for an app-like dashboard without an app-store download." },
      { title: "Push notifications", text: "Optional alerts for finished work, failures and approvals. Foreground replies do not double-notify." },
      { title: "Appearance studio", text: "Themes, custom colours, diff presets, roundness, density, sidebar and motion controls. Agent and provider logos are never recoloured." },
      { title: "Responsive workspace", icon: <Columns3 size={20} />, text: "Chat, recents, split panes and navigation adapt to phone, iPad portrait, iPad landscape and monitor." },
      { title: "Command palette", text: "Press Ctrl or Cmd plus K to search pages and jump around quickly." },
      { title: "No paywall", text: "The core stays free. Optional Ko-fi support helps development without locking features away." },
    ],
  },
  {
    id: "terminal", title: "Terminal and TUI", icon: <Terminal size={17} />,
    intro: "Atlas works from the dashboard, the browser terminal and your own terminal.",
    features: [
      { title: "Dashboard terminal", text: "Run commands beside chat with touch-friendly controls for common terminal keys." },
      { title: "Native agent TUIs", text: "Launch the agents' own terminal interfaces when you prefer their native workflow." },
      { title: "Atlas CLI", text: "Install, switch provider or model, check status, read logs and resume sessions from the command line." },
      { title: "Multi-Chat TUI", text: "Use the group room from a terminal without opening the dashboard." },
    ],
  },
  {
    id: "setup", title: "Setup and connection", icon: <Layers size={17} />,
    intro: "Start manually on your own machine, or use guided pairing when you want the browser setup.",
    features: [
      { title: "Guided onboarding", text: "Choose agents and providers, connect your machine, then watch each setup step complete." },
      { title: "Pairing code", text: "Run one command on your machine. The browser continues automatically when it connects." },
      { title: "Existing installs preserved", text: "If Atlas is already running, setup keeps your active provider, configuration and keys instead of overwriting them." },
      { title: "Manual route", text: "Prefer no pairing? Install with npm, run atlas install and use the local dashboard directly." },
      { title: "Disconnect anytime", text: "Rotate the machine token or disconnect the machine from your account when you want remote access removed." },
    ],
  },
  {
    id: "performance", title: "Performance", icon: <Gauge size={17} />,
    intro: "The hot paths are built to stay light on a small server.",
    features: [
      { title: "Rust dashboard and proxy", tag: "LIVE RUNTIME", text: "The dashboard API and proxy run as compact Rust services, with Python kept only where a bridge is still needed." },
      { title: "Fast switching", text: "Provider and model changes apply live, without restarting the proxy or losing the conversation." },
      { title: "Cached, lazy UI", text: "Route chunks, session lists and dashboard data load on demand and reuse cache so switching feels smooth." },
      { title: "Empty-response recovery", text: "If a provider returns an empty successful stream, Atlas retries quietly instead of stopping an unattended run." },
      { title: "Git visibility", icon: <GitBranch size={20} />, text: "See repository state from the dashboard before committing, pushing or handing work to another agent." },
    ],
  },
];

export default function FeaturesPage({ go }: { go?: (page: string) => void }) {
  const [query, setQuery] = useState("");
  const q = query.trim().toLowerCase();
  const sections = useMemo(() => SECTIONS.map((section) => ({
    ...section,
    features: section.features.filter((f) => !q || `${section.title} ${f.title} ${f.tag ?? ""} ${f.text}`.toLowerCase().includes(q)),
  })).filter((s) => s.features.length), [q]);
  const count = sections.reduce((n, s) => n + s.features.length, 0);

  return (
    <div className="features-page">
      <PageHead title="Features" sub="Everything Atlas can do, in one place." actions={go ? <button className="btn" onClick={() => go("docs")}>Read the docs</button> : undefined} />
      <div className="features-hero">
        <Sparkles size={20} aria-hidden="true" />
        <div><strong>Your agents. Your models. Your machine.</strong><span>Start free with no key, then switch to free, paid or local models whenever you want.</span></div>
      </div>
      <label className="features-search">
        <Search size={16} aria-hidden="true" />
        <input value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Search features…" aria-label="Search features" />
        {query && <button onClick={() => setQuery("")} aria-label="Clear feature search"><X size={15} /></button>}
      </label>
      {q && <p className="features-count" role="status">{count} matching feature{count === 1 ? "" : "s"}</p>}
      <nav className="features-jump" aria-label="Feature sections">
        {sections.map((s) => <a key={s.id} href={`#features-${s.id}`}>{s.title}</a>)}
      </nav>
      {sections.map((section) => (
        <section className="features-section" id={`features-${section.id}`} key={section.id}>
          <div className="features-section-head"><span>{section.icon}</span><div><h2>{section.title}</h2><p>{section.intro}</p></div></div>
          <div className="features-grid">
            {section.features.map((f) => (
              <article className="features-card" key={f.title}>
                <div className="features-card-top">{f.icon ?? <Sparkles size={19} aria-hidden="true" />}{f.tag && <span>{f.tag}</span>}</div>
                <h3>{f.title}</h3><p>{f.text}</p>
              </article>
            ))}
          </div>
        </section>
      ))}
      {!sections.length && <div className="features-empty"><h2>No matching features</h2><p>Try “voice”, “local”, “approval” or “split”.</p></div>}
      <style>{css}</style>
    </div>
  );
}

const css = `
.features-page{max-width:1180px;margin:0 auto;padding-bottom:var(--s-7)}
.features-hero{display:flex;gap:var(--s-3);align-items:flex-start;background:var(--surface);border:1px solid var(--border-soft);border-radius:var(--r-3);padding:var(--s-4);margin-bottom:var(--s-4)}
.features-hero>svg{color:var(--accent);flex:none;margin-top:2px}.features-hero strong{display:block;font-size:var(--t-lg)}.features-hero span{display:block;color:var(--text-2);margin-top:3px;line-height:var(--lh-normal)}
.features-search{display:flex;align-items:center;gap:var(--s-2);background:var(--surface);border:1px solid var(--border-soft);border-radius:var(--r-2);padding:0 var(--s-3);color:var(--text-3);max-width:520px}
.features-search:focus-within{border-color:var(--accent-line)}.features-search input{flex:1;min-width:0;background:none;border:0;outline:0;color:var(--text);font:inherit;padding:11px 0}.features-search button{background:none;border:0;color:var(--text-3);display:grid;place-items:center;cursor:pointer}
.features-count{color:var(--text-3);font-size:var(--t-sm);margin-top:var(--s-2)}
.features-jump{display:flex;flex-wrap:wrap;gap:var(--s-2);margin:var(--s-4) 0 var(--s-6)}
.features-jump a{color:var(--text-2);text-decoration:none;border:1px solid var(--border-soft);border-radius:var(--r-pill);padding:6px 11px;font-size:var(--t-sm);background:var(--surface)}
.features-jump a:hover{color:var(--text);border-color:var(--accent-line)}
.features-section{scroll-margin-top:calc(var(--topbar-h) + var(--s-4));padding:var(--s-6) 0;border-top:1px solid var(--border-soft)}
.features-section:first-of-type{border-top:0;padding-top:0}
.features-section-head{display:flex;gap:var(--s-3);align-items:flex-start;margin-bottom:var(--s-4)}
.features-section-head>span{display:grid;place-items:center;width:34px;height:34px;flex:none;border:1px solid var(--border-soft);border-radius:var(--r-2);background:var(--surface);color:var(--accent)}
.features-section-head h2{font-size:var(--t-xl);line-height:1.2}.features-section-head p{color:var(--text-2);line-height:var(--lh-normal);max-width:72ch;margin-top:4px}
.features-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(245px,1fr));gap:var(--s-3)}
.features-card{background:var(--surface);border:1px solid var(--border-soft);border-radius:var(--r-3);padding:var(--s-4);min-width:0}
.features-card-top{display:flex;align-items:center;justify-content:space-between;gap:var(--s-2);min-height:34px;color:var(--accent)}
.features-card-top>span{font-size:10px;font-weight:700;letter-spacing:.07em;color:var(--text-3);border:1px solid var(--border-soft);border-radius:var(--r-pill);padding:3px 7px;text-align:right}
.features-card h3{font-size:var(--t-md);margin:var(--s-2) 0 5px}.features-card p{color:var(--text-2);font-size:var(--t-sm);line-height:var(--lh-normal)}
.features-empty{padding:var(--s-7) 0;color:var(--text-2)}.features-empty h2{color:var(--text);margin-bottom:var(--s-2)}
@media(max-width:640px){.features-grid{grid-template-columns:minmax(0,1fr)}.features-hero{padding:var(--s-3)}.features-jump{flex-wrap:nowrap;overflow-x:auto;padding-bottom:4px}.features-jump a{flex:none}.features-section{padding:var(--s-5) 0}}
`;
