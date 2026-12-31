// Benchmark from rust/README.md. Build: rustc -O bench.rs -o bench_rs && ./bench_rs audio|proxy|cli
use std::time::Instant;
fn main(){
 let args:Vec<String>=std::env::args().collect();
 match args[1].as_str(){
  "audio"=>{ // 60s 48k stereo i16 -> 16k mono, RMS per 20ms frame, VAD
   let n=48000*60; let mut src=vec![0i16;n*2];
   for i in 0..n{let v=((i as f64*0.01).sin()*8000.0) as i16; src[i*2]=v; src[i*2+1]=v/2;}
   let t=Instant::now(); let mut frames=0; let mut speech=0; let mut acc=0f64;
   for rep in 0..20{
     let mut out=Vec::with_capacity(16000*60);
     let mut i=0; while i<n{let s=(src[i*2] as i32+src[i*2+1] as i32)/2; out.push(s as i16); i+=3;}
     for f in out.chunks(320){let rms=(f.iter().map(|&x|(x as f64)*(x as f64)).sum::<f64>()/f.len() as f64).sqrt(); acc+=rms; frames+=1; if rms>500.0{speech+=1;}}
     let _=rep;
   }
   println!("audio_ms={:.1} frames={} speech={} acc={:.0}",t.elapsed().as_secs_f64()*1000.0,frames,speech,acc);
  }
  "proxy"=>{ // SSE parse+route 200k chunks
   let chunk="data: {\"id\":\"x\",\"model\":\"nvidia/nemotron-3.5-super-vl:free\",\"choices\":[{\"delta\":{\"content\":\"hello world token\"}}]}\n\n";
   let routes=[("openrouter",0),("nvidia",1),("kilo",2),("dahl",3),("inferaft",4)];
   let t=Instant::now(); let mut bytes=0usize; let mut toks=0usize;
   for _ in 0..200_000{
     let line=chunk.trim_start_matches("data: ").trim();
     if let Some(p)=line.find("\"content\":\""){let rest=&line[p+11..]; if let Some(e)=rest.find('"'){toks+=rest[..e].split_whitespace().count();}}
     let _r=routes.iter().find(|(k,_)|line.contains(k));
     bytes+=chunk.len();
   }
   println!("proxy_ms={:.1} bytes={} toks={}",t.elapsed().as_secs_f64()*1000.0,bytes,toks);
  }
  "cli"=>{ // parse 50k JSONL session lines extract title/model
   let line="{\"id\":\"s123\",\"agent\":\"claude\",\"title\":\"Fix dashboard prompt\",\"model\":\"nemotron\",\"tokens\":12345,\"updated\":1798667835}\n";
   let data=line.repeat(50_000);
   let t=Instant::now(); let mut total=0usize;
   for l in data.lines(){for key in ["\"title\":\"","\"agent\":\"","\"model\":\""]{if let Some(p)=l.find(key){let r=&l[p+key.len()..]; if let Some(e)=r.find('"'){total+=e;}}}}
   println!("cli_ms={:.1} total={}",t.elapsed().as_secs_f64()*1000.0,total);
  }
  _=>{}
 }
}
