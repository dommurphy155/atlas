import { useEffect, useRef, useState } from 'react'
import { BookOpen, Check, Info, MessageCircle, X } from 'lucide-react'
import githubLogo from '../assets/logos/github.svg'
import { useOnboarding } from '../state'
import logo from '../assets/atlas-logo.jpg'
export function Stars(){const r=useRef<any>(null) /* HTMLCanvasElement: not in eslint globals */;useEffect(()=>{const c=r.current!,x=c.getContext('2d')!
 // Drawn once per resize (CSS pulses opacity for twinkle). The old version reset
 // canvas width/height every animation frame, forcing a full repaint that made
 // touch scrolling on iPad feel laggy/delayed.
 const stars=Array.from({length:170},()=>({x:Math.random(),y:Math.random(),s:Math.random()*1.6+.3,p:Math.random()*6.28}))
 const draw=()=>{const dpr=Math.min(window.devicePixelRatio||1,1.5),w=c.offsetWidth,h=c.offsetHeight
  if(!w||!h)return;c.width=Math.round(w*dpr);c.height=Math.round(h*dpr);x.setTransform(dpr,0,0,dpr,0,0);x.clearRect(0,0,w,h)
  stars.forEach(s=>{x.globalAlpha=.3+.7*Math.abs(Math.sin(s.p));x.fillStyle=s.p>5?'#c4b5fd':'#dbeafe';x.beginPath();x.arc(s.x*w,s.y*h,s.s,0,6.28);x.fill()})}
 draw();const ro=new ResizeObserver(draw);ro.observe(c);return()=>ro.disconnect()},[]);return <canvas ref={r} className="stars" aria-hidden="true"/>}
export function TopNav(){
 const {setScreen}=useOnboarding()
 const [contact,setContact]=useState(false)
 useEffect(()=>{if(!contact)return;const k=(e:KeyboardEvent)=>e.key==='Escape'&&setContact(false);window.addEventListener('keydown',k);return()=>window.removeEventListener('keydown',k)},[contact])
 return <><nav className="top-nav" aria-label="Atlas links">
  <button className="top-link" onClick={()=>setScreen('docs')}><BookOpen size={17}/><span>Docs</span></button>
  <a className="top-link" href="https://github.com/dommurphy155/atlas" target="_blank" rel="noreferrer"><img src={githubLogo} alt=""/><span>GitHub</span></a>
  <button className="top-link" onClick={()=>setContact(true)}><MessageCircle size={17}/><span>Contact us</span></button>
 </nav>
 {contact&&<div className="modal-backdrop" onClick={()=>setContact(false)} role="presentation">
  <div className="contact-modal" role="dialog" aria-modal="true" aria-label="Contact us" onClick={e=>e.stopPropagation()}>
   <button className="modal-x" onClick={()=>setContact(false)} aria-label="Close"><X size={19}/></button>
   <img className="contact-logo" src={logo} alt=""/>
   <h2>Contact <em>us</em></h2>
   <p>Questions, bugs or ideas? Open a GitHub Issue and it lands straight with the project. No support email yet \u2014 Issues is the fastest route.</p>
   <a className="btn primary contact-cta" href="https://github.com/dommurphy155/atlas/issues" target="_blank" rel="noreferrer"><img src={githubLogo} alt=""/> Open GitHub Issues</a>
   <small>github.com/dommurphy155/atlas/issues</small>
  </div></div>}</>}
export function Chrome({progress,nav=false}:{progress?:number;nav?:boolean}){
 const steps=['Agents','Provider','Finish']
 return <header className="chrome"><div className="brand"><img src={logo} alt=""/><span>ATLAS</span></div>
 {progress!==undefined&&<nav className="progress">{steps.map((s,i)=><div key={s} className={`pstep ${i===progress?'active':i<progress?'done':''}`}><div className="pline"/><div className="pnum">{i<progress?<Check size={15}/>:i+1}</div><label>{s}</label>{i===progress&&<div className="pbar"/>}</div>)}</nav>}
 {nav?<TopNav/>:<div className="win"/>}</header>}
export function SelectCard({selected,onClick,icon,title,desc,tag}:{selected:boolean;onClick:()=>void;icon:React.ReactNode;title:string;desc:string;tag?:string}){
 return <button className={`card ${selected?'selected':''}`} onClick={onClick} aria-pressed={selected}>
  <span className="check">{selected&&<Check size={16} strokeWidth={3}/>}</span><div className="card-icon">{icon}</div>
  <h3>{title}</h3><p>{desc}</p>{tag&&<span className="tag">{tag}</span>}</button>}
export function InfoBar({children}:{children:React.ReactNode}){return <div className="info"><Info size={18}/><span>{children}</span></div>}
