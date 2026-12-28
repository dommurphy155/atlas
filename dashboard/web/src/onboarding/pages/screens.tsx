import { useEffect, useRef, useState } from 'react'
import { ArrowDown, ArrowLeft, ArrowRight, BookOpen, Boxes, Check, ChevronDown, Heart, KeyRound, Plug, Server, ShieldCheck, SquareCheckBig as CheckSquare, TriangleAlert, Users, Workflow } from 'lucide-react'
import logo from '../assets/atlas-logo.jpg'
import { useOnboarding } from '../state'
import { Chrome, SelectCard, InfoBar } from '../components/ui'
import claudeLogo from '../assets/logos/claude.svg'
import openaiLogo from '../assets/logos/openai.svg'
import hermesLogo from '../assets/logos/hermes.svg'
import opencodeLogo from '../assets/logos/opencode.svg'
import openrouterLogo from '../assets/logos/openrouter.svg'
import nvidiaLogo from '../assets/logos/nvidia.svg'
import kiloLogo from '../assets/logos/kilo.svg'
import anthropicLogo from '../assets/logos/anthropic.svg'
import cohereLogo from '../assets/logos/cohere.svg'
import mistralLogo from '../assets/logos/mistral.svg'
import alibabaLogo from '../assets/logos/alibaba.svg'
import minimaxLogo from '../assets/logos/minimax.svg'
import moonshotLogo from '../assets/logos/moonshot.svg'
import zaiLogo from '../assets/logos/zai.svg'
import deepseekLogo from '../assets/logos/deepseek.svg'
import xaiLogo from '../assets/logos/xai.svg'
import googleLogo from '../assets/logos/google.svg'
const Logo=({src,alt,cls=''}:{src:string;alt:string;cls?:string})=><img className={`brand-logo ${cls}`} src={src} alt={alt}/>

export const AGENTS=[
 {id:'claude',title:'Claude Code',desc:'The most intelligent coding experience.',icon:<Logo src={claudeLogo} alt="Claude logo"/>},
 {id:'codex',title:'Codex',desc:"OpenAI's powerful coding agent.",icon:<Logo src={openaiLogo} alt="OpenAI logo"/>},
 {id:'hermes',title:'Hermes',desc:'Fast, flexible and open source.',icon:<Logo src={hermesLogo} alt="Hermes logo" cls="tall"/>},
 {id:'opencode',title:'OpenCode',desc:'Free models, terminal-native.',icon:<Logo src={opencodeLogo} alt="OpenCode logo" cls="tile"/>}]
export const PROVIDERS=[
 {id:'openrouter',title:'OpenRouter',desc:'Hundreds of models, one key. Free tier available.',tag:'FREE TIER',icon:<Logo src={openrouterLogo} alt="OpenRouter logo" cls="wide"/>},
 {id:'nvidia',title:'NVIDIA',desc:'Nemotron and hosted inference endpoints.',tag:'FREE TIER',icon:<Logo src={nvidiaLogo} alt="NVIDIA logo"/>},
 {id:'kilo',title:'Kilo',desc:'No API key required. Try models instantly.',tag:'NO KEY',icon:<Logo src={kiloLogo} alt="Kilo logo" cls="tile"/>},
 {id:'local',title:'Local Models',desc:'Run models on your own hardware. Private by default.',tag:'LOCAL',icon:<Server size={42}/>}]

export const PAID_PROVIDERS=[
 {id:'openai',title:'OpenAI',desc:'GPT models, billed by OpenAI.',tag:'PAID · BILLED',icon:<Logo src={openaiLogo} alt="OpenAI logo"/>},
 {id:'anthropic',title:'Anthropic',desc:'Claude models, billed by Anthropic.',tag:'PAID · BILLED',icon:<Logo src={anthropicLogo} alt="Anthropic logo"/>},
 {id:'google',title:'Google',desc:'Gemini models, billed by Google.',tag:'PAID · BILLED',icon:<Logo src={googleLogo} alt="Google Gemini logo"/>},
 {id:'xai',title:'xAI',desc:'Grok models, billed by xAI.',tag:'PAID · BILLED',icon:<Logo src={xaiLogo} alt="xAI logo"/>},
 {id:'deepseek',title:'DeepSeek',desc:'DeepSeek models, billed by DeepSeek.',tag:'PAID · BILLED',icon:<Logo src={deepseekLogo} alt="DeepSeek logo"/>},
 {id:'zai',title:'Z.ai',desc:'GLM models, billed by Z.ai.',tag:'PAID · BILLED',icon:<Logo src={zaiLogo} alt="Z.ai logo"/>},
 {id:'moonshot',title:'Moonshot',desc:'Kimi models, billed by Moonshot.',tag:'PAID · BILLED',icon:<Logo src={moonshotLogo} alt="Moonshot AI logo"/>},
 {id:'minimax',title:'MiniMax',desc:'MiniMax models, billed by MiniMax.',tag:'PAID · BILLED',icon:<Logo src={minimaxLogo} alt="MiniMax logo"/>},
 {id:'alibaba',title:'Alibaba',desc:'Qwen models, billed by Alibaba.',tag:'PAID · BILLED',icon:<Logo src={alibabaLogo} alt="Alibaba Cloud logo"/>},
 {id:'mistral',title:'Mistral',desc:'Mistral models, billed by Mistral.',tag:'PAID · BILLED',icon:<Logo src={mistralLogo} alt="Mistral AI logo"/>},
 {id:'cohere',title:'Cohere',desc:'Command models, billed by Cohere.',tag:'PAID · BILLED',icon:<Logo src={cohereLogo} alt="Cohere logo"/>}]

function Footer({back,next,nextLabel='Continue',disabled=false}:{back?:()=>void;next:()=>void;nextLabel?:string;disabled?:boolean}){
 return <footer className="footer">{back?<button className="btn ghost" onClick={back}><ArrowLeft size={18}/> Back</button>:<span/>}
 <button className="btn primary" onClick={next} disabled={disabled}>{nextLabel} <ArrowRight size={18}/></button></footer>}
function Head({step,title,accent,sub}:{step:number;title:string;accent:string;sub:string}){
 return <div className="head"><span className="pill">Step {step} of 3</span><h1>{title} <em>{accent}</em></h1><p>{sub}</p></div>}

const CUE_PARTICLES=[[-70,-34],[-46,22],[-24,-52],[8,-64],[34,-44],[62,-18],[78,16],[48,38],[-58,44],[18,52]]
export function Welcome(){const {setScreen,skip}=useOnboarding()
 const scrollRef=useRef<HTMLElement>(null),cueRef=useRef<HTMLButtonElement>(null)
 const [cueGone,setCueGone]=useState(false)
 // Scroll cue dissolves into the starfield as you scroll down and reforms on
 // the way back up. Driven by CSS vars set in a rAF-throttled passive listener
 // (no React re-render per scroll frame).
 useEffect(()=>{const root=scrollRef.current,cue=cueRef.current;if(!root||!cue)return
  let raf=0
  const update=()=>{raf=0;const p=Math.min(Math.max(root.scrollTop/230,0),1)
   cue.style.setProperty('--cue',p.toFixed(3))
   cue.style.setProperty('--cue-mid',Math.sin(p*Math.PI).toFixed(3))
   setCueGone(prev=>{const gone=p>.85;return prev===gone?prev:gone})}
  const onScroll=()=>{if(!raf)raf=requestAnimationFrame(update)}
  update();root.addEventListener('scroll',onScroll,{passive:true})
  return()=>{root.removeEventListener('scroll',onScroll);if(raf)cancelAnimationFrame(raf)}},[])
 const rows=[['01','Welcome to Atlas','The ultimate local proxy for all your coding agents. One proxy. Any coding agent.'],
 ['02','Choose your agents','Use Claude Code, Codex, Hermes and more.'],
 ['03','Choose your provider','Connect with OpenRouter, NVIDIA, Kilo and other providers.'],
 ['04',"You're ready!",'Atlas is configured. Let’s get you started.']]
 const scrollToStory=()=>{const root=document.querySelector('.welcome-scroll');const el=document.getElementById('welcome-story');
  if(root&&el)root.scrollTo({top:root.scrollTop+el.getBoundingClientRect().top-root.getBoundingClientRect().top-6,behavior:'smooth'})}
 useEffect(()=>{if(new window.URLSearchParams(location.search).get('scroll')==='story'){const t=setTimeout(scrollToStory,80);return ()=>clearTimeout(t)}},[])
 return <><Chrome nav/><main className="welcome-scroll" ref={scrollRef}>
  <div className="welcome">
  <section className="hero"><img className="hero-logo" src={logo} alt="Atlas logo"/><h1 className="wordmark">ATLAS</h1>
  <h2>One proxy. <em>Any</em> coding agent.</h2><p>A powerful local proxy to use Claude Code, Codex, <br/>Hermes and more <em>for free</em> all in one place.</p></section>
  <section className="timeline">{rows.map(r=><div className="trow" key={r[0]}><div className="tnum">{r[0]}</div><div><h3>{r[1]}</h3><p>{r[2]}</p>
   {r[0]==='02'&&<div className="chips"><span><img src={claudeLogo} alt=""/>Claude Code</span><span><img src={openaiLogo} alt=""/>Codex</span><span><img src={hermesLogo} alt=""/>Hermes</span><span>+ More</span></div>}
   {r[0]==='03'&&<div className="chips"><span><img src={openrouterLogo} alt=""/>OpenRouter</span><span><img src={nvidiaLogo} alt=""/>NVIDIA</span><span><img src={kiloLogo} alt=""/>Kilo</span><span>+ More</span></div>}</div></div>)}</section>
  </div>
  <section className="story" id="welcome-story">
   <div className="story-head"><span className="pill">The story</span><h2>Built so anyone can <em>build</em>.</h2></div>
   <div className="story-grid">
    <article className="story-card wide"><Heart size={22}/><h3>Why I built Atlas</h3>
     <p>I built Atlas because coding agents shouldn't be locked behind a paywall. $200 for Claude, $20 for Codex, another $20 in API usage just to get going — it adds up fast, and it shuts a lot of people out before they've even started.</p>
     <p>There are free models out there that are genuinely good enough to build with. Atlas connects your coding agents to those free providers, so the price of the tools stops being the thing that decides whether you get to make something.</p></article>
    <article className="story-card"><Users size={22}/><h3>What it's for</h3>
     <p>Students, hobbyists, skint devs, anyone with an idea and no subscription budget. Pick your agent, connect a free provider, and start building — no card, no monthly bill hanging over you.</p>
     <p>And when you do want more, paid and local models are right there in the same place.</p></article>
    <article className="story-card"><Workflow size={22}/><h3>How it works</h3>
     <p>Your agent talks to one local endpoint. Atlas forwards each request to the provider and model you've chosen, and streams the reply back.</p>
     <p className="mono story-mono">Proxy&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;127.0.0.1:8788<br/>Dashboard&nbsp;127.0.0.1:8080</p></article>
   </div>
   <div className="story-lanes">
    <div><span className="tag">FREE TIER</span><h4>Free providers</h4><p>OpenRouter, NVIDIA and more — real models, free lanes, one key each.</p></div>
    <div><span className="tag">NO KEY</span><h4>Start instantly</h4><p>Kilo needs no API key at all. Try models straight away.</p></div>
    <div><span className="tag">PAID · BILLED</span><h4>Paid, kept separate</h4><p>The big model makers, clearly labelled and never mixed into free lanes.</p></div>
    <div><span className="tag">LOCAL</span><h4>Your own hardware</h4><p>Run models locally. Private by default, no account needed.</p></div>
   </div>
   <div className="story-cta">
    <button className="btn ghost" onClick={()=>setScreen('docs')}><BookOpen size={17}/> Read the docs</button>
    <button className="btn primary" onClick={()=>setScreen('agents')}>Get Started <ArrowRight size={18}/></button>
   </div>
  </section></main>
  <footer className="footer welcome-foot">
  <button className="scroll-cue" ref={cueRef} onClick={scrollToStory} tabIndex={cueGone?-1:0} aria-hidden={cueGone}>
   <span className="cue-particles" aria-hidden="true">{CUE_PARTICLES.map(([x,y],i)=>
    <i key={i} style={{'--px':`${x}px`,'--py':`${y}px`} as React.CSSProperties}/>)}</span>
   <span className="cue-inner">Scroll for more information <ArrowDown size={17}/></span></button>
  <div className="foot-btns"><button className="btn ghost" onClick={skip}>Skip</button>
  <button className="btn primary" onClick={()=>setScreen('agents')}>Get Started <ArrowRight size={18}/></button></div></footer></>}

export function Agents(){const {agents,toggle,selectAll,setScreen,saveSelections}=useOnboarding()
 return <><Chrome progress={0}/><main className="wizard">
 <Head step={1} title="Choose Your" accent="Agents" sub="Select the coding agents you'd like to use with Atlas. You can always change this later in Agent setup."/>
 <div className="cards-wrap"><div className="cards agents">{AGENTS.map(a=><SelectCard key={a.id} {...a} selected={agents.includes(a.id)} onClick={()=>toggle('agents',a.id)}/>)}</div>
 <button className="select-all" onClick={()=>selectAll('agents',AGENTS.map(a=>a.id))}><CheckSquare size={20}/> Select All</button></div>
 <InfoBar>You can add more agents later, or change your selection in Agent setup.</InfoBar></main>
 <Footer back={()=>setScreen('welcome')} next={()=>{saveSelections();setScreen('provider')}} disabled={!agents.length}/></>}

export function Provider(){const {providers,toggle,selectAll,setScreen,saveSelections}=useOnboarding()
 const [showPaid,setShowPaid]=useState(()=>new window.URLSearchParams(location.search).get('paid')==='1')
 const paidCount=PAID_PROVIDERS.filter(p=>providers.includes(p.id)).length
 const paidRef=useRef<HTMLDivElement>(null)
 useEffect(()=>{if(showPaid){const t=setTimeout(()=>paidRef.current?.scrollIntoView({behavior:'smooth',block:'start'}),120);return ()=>clearTimeout(t)}},[showPaid])
 return <><Chrome progress={1}/><main className="wizard">
 <Head step={2} title="Choose Your" accent="Providers" sub="Atlas connects your agents to model providers through one endpoint. Pick your lanes — API keys are added afterwards in API Keys, never collected here."/>
 <div className="cards-wrap"><div className="cards">{PROVIDERS.map(p=><SelectCard key={p.id} {...p} selected={providers.includes(p.id)} onClick={()=>toggle('providers',p.id)}/>)}</div>
 <button className="select-all" onClick={()=>selectAll('providers',[...new Set([...providers,...PROVIDERS.map(p=>p.id)])])}><CheckSquare size={20}/> Select All</button></div>
 <button className={`paid-toggle ${showPaid?'open':''}`} onClick={()=>setShowPaid(v=>!v)} aria-expanded={showPaid}>
  {showPaid?'Hide paid tier':'View paid tier'}{paidCount>0&&<span className="paid-count">{paidCount} selected</span>}<ChevronDown size={19}/></button>
 <div ref={paidRef} className={`paid-wrap ${showPaid?'open':''}`}><div className="paid-inner">
  <div className="paid-warning"><TriangleAlert size={18}/><span><b>PAID TIER — billed.</b> These providers charge your own account per use. Atlas never marks them up, and they stay separate from free lanes.</span></div>
  <div className="cards paid-cards">{PAID_PROVIDERS.map(p=><SelectCard key={p.id} {...p} selected={providers.includes(p.id)} onClick={()=>toggle('providers',p.id)}/>)}</div>
 </div></div>
 <InfoBar>Free, no-key, paid and local lanes stay cleanly separated in Atlas. Nothing is connected until you add a key in API Keys and pick a model in Models.</InfoBar></main>
 <Footer back={()=>setScreen('agents')} next={()=>{saveSelections();setScreen('finish')}} disabled={!providers.length}/></>}

export function Finish(){const {agents,providers,setScreen,finish}=useOnboarding()
 const names=(list:any[],ids:string[])=>list.filter(x=>ids.includes(x.id)).map(x=>x.title)
 return <><Chrome progress={2}/><main className="wizard finish">
 <div className="ready-ring"><Check size={44} strokeWidth={2.5}/></div>
 <Head step={3} title="You're" accent="ready." sub="Atlas is ready to bring your coding agents and model providers together."/>
 <div className="summary">
  <div><h4>Agents</h4>{agents.length?names(AGENTS,agents).map(n=><span key={n} className="sum-chip">{n}</span>):<span className="sum-chip">None selected</span>}</div>
  <div><h4>Providers</h4>{providers.length?[...PROVIDERS,...PAID_PROVIDERS].filter(x=>providers.includes(x.id)).map(x=><span key={x.id} className="sum-chip">{x.title}{x.tag.includes('PAID')?' · paid':''}</span>):<span className="sum-chip">None selected</span>}</div>
  <div><h4>Next steps</h4><p className="mono">Proxy 127.0.0.1:8788<br/>Dashboard 127.0.0.1:8080<br/>Runtime auto · loopback only</p>
  <div className="next-steps">
   <button className="next-step" onClick={()=>finish('keypool')}><KeyRound size={16}/> Add API keys <ArrowRight size={15}/></button>
   <button className="next-step" onClick={()=>finish('models')}><Boxes size={16}/> Choose a model <ArrowRight size={15}/></button>
   <button className="next-step" onClick={()=>finish('harnesses')}><Plug size={16}/> Set up your agents <ArrowRight size={15}/></button>
  </div>
  <p className="demo-note"><ShieldCheck size={15}/> Your selections are saved — re-run this anytime from Proxy settings.</p></div>
 </div></main>
 <Footer back={()=>setScreen('provider')} next={()=>finish('overview')} nextLabel="Launch Atlas"/></>}

