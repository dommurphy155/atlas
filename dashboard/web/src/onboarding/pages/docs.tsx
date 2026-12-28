import { useEffect, useMemo, useRef, useState } from 'react'
import {
  ArrowLeft, ArrowRight, Bot, CircleHelp, Gauge, Layers, LayoutDashboard,
  Rocket, Search, TriangleAlert, Workflow, X,
} from 'lucide-react'
import logo from '../assets/atlas-logo.jpg'
import githubLogo from '../assets/logos/github.svg'
import { useOnboarding } from '../state'

type Block =
  | { kind: 'p'; text: string }
  | { kind: 'list'; items: string[] }
  | { kind: 'cards'; items: { title: string; tag?: string; text: string }[] }
  | { kind: 'code'; label: string; text: string }
  | { kind: 'callout'; title: string; text: string }
  | { kind: 'flow'; items: string[] }
  | { kind: 'qa'; items: { q: string; a: string }[] }

type Section = { id: string; title: string; icon: React.ReactNode; intro: string; blocks: Block[] }

const SECTIONS: Section[] = [
  {
    id: 'getting-started', title: 'Getting Started', icon: <Rocket size={18} />,
    intro: 'Atlas is one local proxy for your coding agents. Set it up once, then switch models and providers from one place instead of reconfiguring every agent.',
    blocks: [
      { kind: 'flow', items: ['Choose your agents', 'Choose your providers', "You're ready"] },
      { kind: 'list', items: [
        'Choose your agents — Claude Code, Codex, Hermes, OpenCode. Pick as many as you use.',
        'Choose your providers — free, no-key, paid and local lanes are kept cleanly separated.',
        'Finish — Atlas chooses the sensible defaults for you. You can change everything later in settings.',
      ]},
      { kind: 'code', label: 'Defaults Atlas sets up for you', text: 'Proxy      127.0.0.1:8788\nDashboard  127.0.0.1:8080\nRuntime    auto · loopback only' },
      { kind: 'callout', title: 'Loopback by default', text: 'The proxy and dashboard listen on your own machine (127.0.0.1) by default — they are not exposed to your network or the internet unless you deliberately change that.' },
    ],
  },
  {
    id: 'agents', title: 'Agents', icon: <Bot size={18} />,
    intro: 'Atlas sits between your coding agent and the model provider. Your agent keeps its own interface and workflow — Atlas just decides where its requests go.',
    blocks: [
      { kind: 'cards', items: [
        { title: 'Claude Code', text: 'The most intelligent coding experience. Point it at Atlas and use any provider or model behind it.' },
        { title: 'Codex', text: "OpenAI's powerful coding agent, routed through the same Atlas endpoint as everything else." },
        { title: 'Hermes', text: 'Fast, flexible and open source. Works alongside your other agents on one proxy.' },
        { title: 'OpenCode', text: 'Free models, terminal-native. Use it as your daily driver with Atlas as the backup lane.' },
      ]},
      { kind: 'list', items: [
        'Select multiple agents during onboarding — there is no need to pick just one.',
        'Add more agents later, or change your selection in settings, at any time.',
        'Switching provider or model in Atlas applies centrally, so you do not reconfigure each agent by hand.',
      ]},
    ],
  },
  {
    id: 'providers', title: 'Providers', icon: <Layers size={18} />,
    intro: 'Providers are where the models actually run. Atlas groups them into lanes so it is always clear what is free, what needs a key, and what will bill you.',
    blocks: [
      { kind: 'cards', items: [
        { title: 'OpenRouter', tag: 'FREE TIER', text: 'Hundreds of models behind one key, including free models. A good first lane to set up.' },
        { title: 'NVIDIA', tag: 'FREE TIER', text: 'Nemotron models and hosted inference endpoints on a free tier.' },
        { title: 'Kilo', tag: 'NO KEY', text: 'No API key required — try models instantly. Best for testing, not long tasks.' },
        { title: 'Local Models', tag: 'LOCAL', text: 'Run models on your own hardware. Private by default, and no provider account needed.' },
      ]},
      { kind: 'p', text: 'More free lanes (such as Dahl and Inferaft) can be added in the dashboard. Free tiers are set by each provider — limits, queues and model availability can change, and a free lane can be rate-limited (HTTP 429) when it is busy.' },
      { kind: 'callout', title: 'Paid tier — billed', text: 'OpenAI, Anthropic, Google, xAI, DeepSeek, Z.ai, Moonshot, MiniMax, Alibaba, Mistral and Cohere are paid lanes. They charge your own account per use, Atlas never marks them up, and they stay separate from free lanes so you never spend by accident. Find them under “View paid tier” during onboarding.' },
      { kind: 'list', items: [
        'Add API keys in the dashboard after onboarding — keys are never collected on the welcome screens.',
        'One key per provider is enough. Atlas does not need pooled or rotated keys.',
        'Local models need enough RAM for the model you pick; smaller quantisations and context sizes fit smaller machines.',
      ]},
    ],
  },
  {
    id: 'how-atlas-works', title: 'How Atlas Works', icon: <Workflow size={18} />,
    intro: 'One proxy. Any coding agent. Every agent talks to a single local endpoint, and Atlas forwards each request to the provider and model you have selected.',
    blocks: [
      { kind: 'flow', items: ['Claude Code · Codex · Hermes · OpenCode', 'Atlas proxy · 127.0.0.1:8788', 'Free · No-key · Paid · Local providers'] },
      { kind: 'list', items: [
        'Your agent sends its normal request to Atlas instead of directly to a provider.',
        'Atlas translates the request for the selected provider and model, then streams the reply back.',
        'Change provider or model once in Atlas and every connected agent follows.',
        'The dashboard (127.0.0.1:8080) is the control panel — the proxy (127.0.0.1:8788) is what your agents connect to.',
      ]},
      { kind: 'p', text: 'Atlas runs locally, but your prompts still go to whichever provider you selected — a free or paid cloud provider processes them under its own terms. Local models are the option that keeps inference on your own hardware.' },
    ],
  },
  {
    id: 'dashboard', title: 'Dashboard', icon: <LayoutDashboard size={18} />,
    intro: 'The dashboard is where you run Atlas day to day: switch providers and models, manage keys, and see what your agents are actually doing.',
    blocks: [
      { kind: 'cards', items: [
        { title: 'Overview', text: 'Current provider and model, proxy health, recent requests and errors at a glance.' },
        { title: 'Models', text: 'Browse providers by lane — free, no-key, paid (billed) and local — and switch with one action.' },
        { title: 'API Keys', text: 'Add and manage provider keys. Keys are shown masked, never in plain text.' },
        { title: 'Logs & Analytics', text: 'Live requests, status codes, latency and error rates, so a failing lane is obvious.' },
      ]},
      { kind: 'code', label: 'Open the dashboard', text: 'http://127.0.0.1:8080' },
      { kind: 'p', text: 'If the numbers on two pages ever look different, check the time window each page is reporting — a live tail of recent requests and a since-start total are different views of the same traffic.' },
    ],
  },
  {
    id: 'faq', title: 'FAQ', icon: <CircleHelp size={18} />,
    intro: 'The short answers. Anything else belongs on GitHub Issues, where it lands straight with the project.',
    blocks: [
      { kind: 'qa', items: [
        { q: 'Is Atlas free?', a: 'Atlas itself is yours to run. Free provider lanes cost nothing within their limits, local models run on your hardware, and paid lanes bill your own provider account per use — clearly labelled, never mixed into free lanes.' },
        { q: 'Do I need an API key?', a: 'Not to start. Kilo needs no key and local models need no account. Free tiers such as OpenRouter and NVIDIA use a free key you add in the dashboard.' },
        { q: 'Does Atlas replace my coding agent?', a: 'No. Claude Code, Codex, Hermes and OpenCode keep their own interfaces. Atlas is the proxy behind them that chooses the provider and model.' },
        { q: 'Can I change agents or providers later?', a: 'Yes — onboarding is a starting point, not a lock-in. Change selections, keys and defaults in settings and the dashboard at any time.' },
        { q: 'What happens when a free lane is rate-limited?', a: 'You will see errors such as HTTP 429. That usually means the provider lane is busy or out of free capacity, not that your key is broken. Wait, switch model, or switch lane in the dashboard.' },
        { q: 'Are my prompts private?', a: 'The proxy and dashboard are loopback-only by default, but requests are processed by the provider you selected under its terms. Choose a local model if you need inference to stay on your machine.' },
      ]},
    ],
  },
  {
    id: 'troubleshooting', title: 'Troubleshooting', icon: <TriangleAlert size={18} />,
    intro: 'Most problems are one of four things: the proxy is not running, the wrong address, a missing key, or a busy free lane. Work down this list in order.',
    blocks: [
      { kind: 'qa', items: [
        { q: 'My agent cannot connect to Atlas', a: 'Check the proxy is running and the agent points at 127.0.0.1:8788. The dashboard at 127.0.0.1:8080 shows proxy health — if the dashboard loads but the agent fails, the address in the agent is the first thing to check.' },
        { q: 'The dashboard will not load', a: 'Confirm you are using http://127.0.0.1:8080 on the same machine Atlas runs on. If the page looks stale or half-updated, hard-refresh — an old cached bundle can outlive an update.' },
        { q: 'Requests fail with 429', a: 'That is rate limiting or free-lane capacity at the provider, not a broken key. Wait and retry, pick a different model, or switch lanes. Repeated instant retries make it worse.' },
        { q: 'Model not found / 404', a: 'The selected model may have been removed from that provider, or the catalogue is stale. Refresh the model list in the dashboard and re-select a model the provider currently offers.' },
        { q: 'A local model will not load', a: 'It probably does not fit your available RAM at the chosen quantisation and context size. Try a smaller model, a heavier quantisation, or a shorter context.' },
        { q: 'Empty or cut-off replies on huge contexts', a: 'Very large contexts can make some free lanes return empty or truncated responses. Retry, shorten the context, or switch to a lane with a larger context window.' },
      ]},
      { kind: 'callout', title: 'Still stuck?', text: 'Open a GitHub Issue with what you selected (agent, provider, model), the exact error, and whether the dashboard shows the proxy as healthy. Never paste API keys into an issue.' },
    ],
  },
]

const blockText = (b: Block): string =>
  b.kind === 'p' || b.kind === 'callout' ? `${b.kind === 'callout' ? b.title : ''} ${b.text}`
  : b.kind === 'code' ? `${b.label} ${b.text}`
  : b.kind === 'list' || b.kind === 'flow' ? b.items.join(' ')
  : b.kind === 'cards' ? b.items.map(i => `${i.title} ${i.tag ?? ''} ${i.text}`).join(' ')
  : b.items.map(i => `${i.q} ${i.a}`).join(' ')

function BlockView({ block }: { block: Block }) {
  switch (block.kind) {
    case 'p': return <p className="docs-p">{block.text}</p>
    case 'list': return <ul className="docs-list">{block.items.map(i => <li key={i}>{i}</li>)}</ul>
    case 'cards': return <div className="docs-cards">{block.items.map(i => (
      <div className="docs-card" key={i.title}><h4>{i.title}{i.tag && <span className="tag">{i.tag}</span>}</h4><p>{i.text}</p></div>))}</div>
    case 'code': return <div className="docs-code"><span>{block.label}</span><pre>{block.text}</pre></div>
    case 'callout': return <div className="docs-callout"><b>{block.title}</b><p>{block.text}</p></div>
    case 'flow': return <div className="docs-flow">{block.items.map((i, n) => (
      <span className="docs-flow-step" key={i}>{n > 0 && <ArrowRight size={17} />}<b>{i}</b></span>))}</div>
    case 'qa': return <div className="docs-qa">{block.items.map(i => (
      <div className="docs-qa-item" key={i.q}><h4>{i.q}</h4><p>{i.a}</p></div>))}</div>
  }
}

export function Docs() {
  const { setScreen, returnScreen } = useOnboarding()
  const [query, setQuery] = useState('')
  const [active, setActive] = useState(() => {
    const s = new window.URLSearchParams(location.search).get('section')
    return SECTIONS.some(x => x.id === s) ? s! : 'getting-started'
  })
  const scrollRef = useRef<HTMLDivElement>(null)
  const q = query.trim().toLowerCase()

  const visible = useMemo(() => SECTIONS.map(section => {
    if (!q) return { section, blocks: section.blocks }
    const headHit = `${section.title} ${section.intro}`.toLowerCase().includes(q)
    const blocks = headHit ? section.blocks : section.blocks.filter(b => blockText(b).toLowerCase().includes(q))
    return { section, blocks }
  }).filter(v => v.blocks.length > 0), [q])

  // The element that actually scrolls differs by layout (side column on
  // landscape, whole docs area when the nav sits on top in portrait), and
  // Safari grid sizing can change it again — so detect the real scroller
  // instead of assuming. This was why section buttons did nothing.
  const scroller = (): HTMLElement | null => {
    const root = scrollRef.current
    if (!root) return null
    const candidates = [root, root.closest<HTMLElement>('.docs'), document.scrollingElement as HTMLElement | null]
    return candidates.find(c => c && c.scrollHeight > c.clientHeight + 4) ?? root
  }

  const jump = (id: string, smooth = true) => {
    setActive(id)
    const el = document.getElementById(`docs-${id}`)
    const root = scroller()
    if (root && el) root.scrollTo({
      top: root.scrollTop + el.getBoundingClientRect().top - root.getBoundingClientRect().top - 6,
      behavior: smooth ? 'smooth' : 'auto',
    })
  }

  useEffect(() => {
    if (active !== 'getting-started') {
      const t = setTimeout(() => jump(active, false), 60)
      return () => clearTimeout(t)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    const root = scrollRef.current
    if (!root) return
    let raf = 0
    const onScroll = () => {
      if (raf) return
      raf = requestAnimationFrame(() => {
        raf = 0
        const top = root.getBoundingClientRect().top
        let current = visible[0]?.section.id
        for (const v of visible) {
          const el = document.getElementById(`docs-${v.section.id}`)
          if (el && el.getBoundingClientRect().top <= top + 140) current = v.section.id
        }
        if (current) setActive(prev => (prev === current ? prev : current))
      })
    }
    // Listen on both possible scrollers (see scroller() above).
    const docs = root.closest<HTMLElement>('.docs')
    root.addEventListener('scroll', onScroll, { passive: true })
    docs?.addEventListener('scroll', onScroll, { passive: true })
    return () => {
      root.removeEventListener('scroll', onScroll)
      docs?.removeEventListener('scroll', onScroll)
      if (raf) cancelAnimationFrame(raf)
    }
  }, [visible])

  return <>
    <header className="chrome docs-chrome">
      <div className="brand"><img src={logo} alt="" /><span>ATLAS</span><span className="docs-brand-tag">Docs</span></div>
      <div className="top-nav">
        <a className="top-link" href="https://github.com/dommurphy155/atlas" target="_blank" rel="noreferrer">
          <img src={githubLogo} alt="" /><span>GitHub</span></a>
        <button className="top-link" onClick={() => setScreen(returnScreen)}><ArrowLeft size={17} /><span>Back</span></button>
      </div>
    </header>
    <main className="docs">
      <aside className="docs-side">
        <label className="docs-search"><Search size={17} />
          <input value={query} onChange={e => setQuery(e.target.value)} placeholder="Search docs…" aria-label="Search docs" />
          {query && <button onClick={() => setQuery('')} aria-label="Clear search"><X size={15} /></button>}
        </label>
        <nav className="docs-nav" aria-label="Documentation sections">
          {SECTIONS.map(s => {
            const shown = visible.some(v => v.section.id === s.id)
            return <button key={s.id} disabled={!shown} className={active === s.id && shown ? 'active' : ''}
              onClick={() => jump(s.id)}>{s.icon}<span>{s.title}</span></button>
          })}
        </nav>
        <div className="docs-side-foot">
          <p>Source, releases and issues live on GitHub.</p>
          <a href="https://github.com/dommurphy155/atlas" target="_blank" rel="noreferrer">
            <img src={githubLogo} alt="" /> dommurphy155/atlas</a>
        </div>
      </aside>
      <div className="docs-scroll" ref={scrollRef}>
        <div className="docs-hero">
          <span className="pill"><Gauge size={14} /> Atlas documentation</span>
          <h1>One proxy. <em>Any</em> coding agent.</h1>
          <p>Everything you need to run Claude Code, Codex, Hermes and OpenCode through one local endpoint — free, no-key, paid and local providers, all in one place.</p>
          {q && <p className="docs-result-count">{visible.length} section{visible.length === 1 ? '' : 's'} matching “{query.trim()}”</p>}
        </div>
        {visible.map(({ section, blocks }) => (
          <section className="docs-section" id={`docs-${section.id}`} key={section.id}>
            <h2>{section.icon}{section.title}</h2>
            <p className="docs-intro">{section.intro}</p>
            {blocks.map((b, i) => <BlockView block={b} key={i} />)}
          </section>
        ))}
        {visible.length === 0 && <div className="docs-empty">
          <Search size={30} /><h3>No matches for “{query.trim()}”</h3>
          <p>Try “provider”, “429”, “local” or “dashboard”.</p>
          <button className="btn ghost" onClick={() => setQuery('')}>Clear search</button>
        </div>}
        <footer className="docs-foot">
          <button className="btn ghost" onClick={() => setScreen(returnScreen)}><ArrowLeft size={17} /> Back to onboarding</button>
          <button className="btn primary" onClick={() => setScreen('agents')}>Get Started <ArrowRight size={17} /></button>
        </footer>
      </div>
    </main>
  </>
}
