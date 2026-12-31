"""Benchmark from rust/README.md. Run: python3 bench.py audio|proxy|cli"""
import sys,time,math,json,re
mode=sys.argv[1]
if mode=="audio":
    n=48000*60
    src=[0]*(n*2)
    for i in range(n):
        v=int(math.sin(i*0.01)*8000); src[i*2]=v; src[i*2+1]=v//2
    t=time.time(); frames=speech=0; acc=0.0
    for _ in range(20):
        out=[(src[i*2]+src[i*2+1])//2 for i in range(0,n,3)]
        for j in range(0,len(out),320):
            f=out[j:j+320]; rms=math.sqrt(sum(x*x for x in f)/len(f)); acc+=rms; frames+=1
            if rms>500: speech+=1
    print(f"audio_ms={(time.time()-t)*1000:.1f} frames={frames} speech={speech} acc={acc:.0f}")
elif mode=="proxy":
    chunk='data: {"id":"x","model":"nvidia/nemotron-3.5-super-vl:free","choices":[{"delta":{"content":"hello world token"}}]}\n\n'
    routes=["openrouter","nvidia","kilo","dahl","inferaft"]
    t=time.time(); byt=toks=0
    for _ in range(200_000):
        obj=json.loads(chunk[6:])
        toks+=len(obj["choices"][0]["delta"]["content"].split())
        _r=[k for k in routes if k in chunk]
        byt+=len(chunk)
    print(f"proxy_ms={(time.time()-t)*1000:.1f} bytes={byt} toks={toks}")
elif mode=="cli":
    line='{"id":"s123","agent":"claude","title":"Fix dashboard prompt","model":"nemotron","tokens":12345,"updated":1798667835}\n'
    data=line*50_000
    t=time.time(); total=0
    for l in data.splitlines():
        o=json.loads(l); total+=len(o["title"])+len(o["agent"])+len(o["model"])
    print(f"cli_ms={(time.time()-t)*1000:.1f} total={total}")
