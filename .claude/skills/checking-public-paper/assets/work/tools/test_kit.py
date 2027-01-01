#!/usr/bin/env python3
"""Offline regression test for kit.py: replays past submissions against the stored server outcomes. Sends nothing, writes only to a temp dir.
python3 tools/test_kit.py [path to a candidate kit.py]     prints FAIL lines and exits 1 if kit and server disagree"""
import collections,contextlib,glob,importlib.util,io,json,os,random,sys,tempfile
H=os.path.dirname(os.path.abspath(__file__)); PP=os.path.dirname(H)
sp=importlib.util.spec_from_file_location("kit_t",sys.argv[1] if len(sys.argv)>1 else H+"/kit.py"); kit=importlib.util.module_from_spec(sp); sp.loader.exec_module(kit)
T=tempfile.mkdtemp(); os.makedirs(T+"/items"); kit.PP=T; hook=sys.__excepthook__; sys.excepthook=hook
def quiet(f,*a,**k):
    o=io.StringIO()
    try:
        with contextlib.redirect_stdout(o): return f(*a,**k),o.getvalue()
    except kit.Refused as e: return None,str(e)
n=collections.Counter(); fail=[]; random.seed(0)
for f in glob.glob(PP+"/items/*.submit.json"):
    l=os.path.basename(f)[:-12]
    if l.startswith("review"): continue
    try: s=json.load(open(f)); lease=json.load(open(f"{PP}/items/{l}.lease.json"))
    except (OSError,ValueError): continue
    q,r=s["request"],s["response"]; es=q.get("extractions") or [q.get("extraction") or {}]; c=es[0].get("check")
    if c=="reference":
        os.symlink(f"{PP}/items/{l}.lease.json",f"{T}/items/{l}.lease.json"); e=es[0]; au=e.get("authors") or []
        b,o=quiet(kit.ref,l,e.get("title"),au,e.get("year"),e.get("doi"),label=q["label"],note=q.get("disproval_note"))
        n["ref ok" if b else "ref refused"]+=1
        if b and len(au)>2 and "CHECK: cap" not in o:
            k=random.randrange(len(au)-1); b2,o2=quiet(kit.ref,l,e.get("title"),au[:k]+au[k+1:],e.get("year"),e.get("doi"),label=q["label"],note=q.get("disproval_note"))
            n["dropped author caught" if b2 is None or "CHECK: cap" in o2 else "dropped author missed"]+=1
        continue
    rr=r.get("rows") or []; outs=[x.get("outcome") for x in rr] if len(rr)==len(es) else [r.get("outcome")] if len(es)==1 else []
    for e,out in zip(es,outs):
        res,o=quiet(kit.recompute,e)
        if res is None: n[c,"number refused"]+=1; continue
        ok=res[0]
        if ok is None or out in (None,"not_applicable"): n[c,"not compared"]+=1
        elif ok==(out=="consistent"): n[c,"agrees"]+=1
        else: n[c,"DISAGREES"]+=1; fail.append((l,c,out,o or res[1]))
for k,v in sorted(n.items(),key=str): print(v,k)
for x in fail[:40]: print("FAIL",x)
sys.exit(bool(fail))
