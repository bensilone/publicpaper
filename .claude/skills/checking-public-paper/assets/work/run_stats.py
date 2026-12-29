import json,os,collections,datetime as D,time
os.chdir(os.path.dirname(os.path.abspath(__file__)))
st=float(open("run_start").read()); en=float(open("deadline").read()); ts=lambda r:D.datetime.fromisoformat(r["ts"]).timestamp()
L=[r for r in map(json.loads,open("log.jsonl")) if ts(r)>=st]; S=[r for r in L if r["type"]=="layer1"]
el=(min(time.time(),en+60)-st)/60
bot=[r for r in S if r["slot"].startswith("RB")]
print(f"min {el:.1f} submitted {len(S)} ({len(S)/el:.1f}/min) released {len(L)-len(S)} | parser {len(bot)} workers {len(S)-len(bot)}")
for n,g in (("parser",bot),("workers",[r for r in S if r not in bot])): print(n,dict(collections.Counter(r["server_outcome"] for r in g)))
print("models",dict(collections.Counter(r["model"][:30] for r in S)))
E=[r for r in map(json.loads,open("errors.jsonl") if os.path.exists("errors.jsonl") else []) if ts(r)>=st]; print("errors",dict(collections.Counter((r["status"],r["error"]) for r in E)))
G=[r for r in map(json.loads,open("guard.jsonl") if os.path.exists("guard.jsonl") else []) if ts(r)>=st]; print("guards",dict(collections.Counter(r["why"] if "why" in r else "authors" for r in G)))
