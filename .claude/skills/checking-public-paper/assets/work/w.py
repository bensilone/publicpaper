#!/usr/bin/env python3
"""lease <slot> | context <lease_id> | submit <slot> <model> <body.json> | release <slot> <model> <lease_id> <reason> <skip|cannot_process>"""
import json,os,re,sys,time,datetime,random,pp,speed
from decimal import Decimal, ROUND_HALF_UP
D=pp.D; os.makedirs(D+"/items",exist_ok=True)
def now(): return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
def add(f,r): open(D+"/"+f,"a").write(json.dumps(r)+"\n")
def save(n,o): json.dump(o,open(f"{D}/items/{n}.json","w"),indent=1)
ORPHAN_AFTER=75   # seconds: longer than the 60 s call timeout, so no call that could still deliver the lease is running
def free_orphans(message,slot,until):
    """lease_cap names every open lease. One that no worker of ours ever received (its lease call timed out) is released, 75 s after it was first seen."""
    d=D+"/orphans"; os.makedirs(d,exist_ok=True); freed=0
    for lid in re.findall(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b",str(message or "")):
        ours=lambda: os.path.exists(f"{D}/open/{lid}") or os.path.exists(f"{D}/items/{lid}.lease.json")
        if ours(): continue
        f=f"{d}/{lid}"
        try: os.close(os.open(f,os.O_CREAT|os.O_EXCL)); continue      # first sighting: it may be on its way to another worker
        except FileExistsError: pass
        if time.time()-os.path.getmtime(f)<ORPHAN_AFTER or time.time()>until or ours(): continue
        s,_=pp.call("POST",f"/api/assignments/{lid}/release",{"reason":"skip"})
        add("guard.jsonl",{"ts":now(),"slot":slot,"lease_id":lid,"why":"orphan_release","status":s})
        if s==0: break                     # server not answering: do not wait for more timeouts
        freed+=s in (200,201,204,404,409,410)
    return freed
def retry(method,path,body,slot,budget=50):
    op="lease" if path.startswith("/api/assignments?") else path.rsplit("/",1)[-1]
    t0=time.time()
    for i in range(12):
        t1=time.time(); s,d=pp.call(method,path,body); d=d or {}; err=d.get("error")
        if s not in (0,429,503): return s,d
        add("errors.jsonl",{"ts":now(),"slot":slot,"status":s,"error":err,"message":str(d.get("message") or "")[:300],"op":op,"attempt":i+1,"secs":round(time.time()-t1,1),"retry_after":d.get("_retry_after")})
        if s==0 and op=="lease": return s,d   # may have created a lease we cannot see; stats.py releases it
        if err=="lease_cap": w=1 if op=="lease" and free_orphans(d.get("message"),slot,t0+budget) else random.uniform(3,7)
        elif err=="unavailable": w=min(30,8*2**i)*random.uniform(.5,1)
        else: w=min(20,2*2**i)*random.uniform(.5,1)
        try: w=max(w,min(60,float(d.get("_retry_after") or 0)))
        except ValueError: pass
        if time.time()-t0+w>budget: return s,d    # budget + 60 s call timeout stays under the 120 s tool limit
        time.sleep(w)
    return s,d
def e_is_ref(b): return (b.get("extraction") or {}).get("check")=="reference"
def served(slot,fallback):
    """The model that actually served this worker, from the last message in its own transcript."""
    if slot.startswith("RB"): return fallback
    import glob
    c=D+"/work/.transcripts.json"
    try: m=json.load(open(c))
    except (OSError,ValueError): m={}
    f=m.get(slot)
    if not f:
        for p in glob.glob(os.path.expanduser("~/.claude/projects/*/*/subagents/**/*.jsonl"),recursive=True):
            with open(p) as h: first="".join(h.readline() for _ in range(10))
            if re.search(r'slot name is \\?"%s\\?"'%re.escape(slot),first): f=p; break
        if not f: return fallback
        m[slot]=f; os.makedirs(D+"/work",exist_ok=True); json.dump(m,open(c,"w"))
    got=None
    for l in open(f):
        if '"model"' not in l: continue
        try: x=(json.loads(l).get("message") or {}).get("model")
        except ValueError: continue
        if x and x.startswith("claude"): got=x
    return got or fallback
REVIEW_SHARE=float(os.environ.get("PP_REVIEW_SHARE","0.2"))   # share of lease calls that ask for paper reviews
PARSER=os.environ.get("PP_PARSER_NOTE","rule-based reference parser, no LLM read this item")
def auto_ref(d,slot):
    """Submit a reference the parser is sure of, so the worker never has to read it. False = the worker does it."""
    import contextlib,io,subprocess
    lid=d["lease_id"]; body=f"{D}/items/{lid}.body.json"
    try:
        sys.path.insert(0,D+"/tools"); import kit,refparse
        r,_=refparse.parse(d["item"]["text"])
        if not r: return False
        save(lid+".lease",d); o=io.StringIO()
        with contextlib.redirect_stdout(o): kit.ref(lid,r["title"],r["authors"],r["year"],r["doi"])
        if "CHECK: cap" in o.getvalue(): os.remove(body); return False
        subprocess.run([sys.executable,D+"/w.py","submit","RB-"+slot,PARSER,body],cwd=D,capture_output=True,timeout=60)
    except Exception as e:
        add("errors.jsonl",{"ts":now(),"slot":slot,"status":-1,"error":"autoref "+type(e).__name__,"lease_id":lid})
    if os.path.exists(f"{D}/items/{lid}.submit.json"):
        add("leases.jsonl",{"ts":now(),"slot":"RB-"+slot,"lease_id":lid,"kind":"reference"}); return True
    if os.path.exists(body): os.remove(body)
    return False
def check_of(b):
    e=b.get("extraction") or (b.get("extractions") or [{}])[0]
    return e.get("check")
def slim(d):
    if not d.get("lease_id"): return d
    it=d["item"]; b=d.get("benign_explanations") or {}
    o={"lease_id":d["lease_id"],"kind":it["kind"],"try_to_disprove":b.get("try_to_disprove"),"citing_paper_year":it.get("citing_paper_year"),"notices":it.get("notices"),"text":it.get("text")}
    for k,v in it.items():
        if k not in ("id","kind","field","text","notices","citing_paper_year","nct_ids"): o[k]=v
    if d.get("metadata"): o["metadata"]=d["metadata"]
    return o
def run_end(): return float(open(D+"/deadline").read())
def over(): return os.path.exists(D+"/STOP") or time.time()>run_end()
for q in ("queue","taken"): os.makedirs(D+"/"+q,exist_ok=True)
def mine(slot):
    try: return sum(1 for l in open(D+"/leases.jsonl") if json.loads(l)["slot"]==slot)
    except FileNotFoundError: return 0
def took(slot): return sum(1 for f in os.listdir(D+"/taken") if open(D+"/taken/"+f).read()==slot)
a=sys.argv[1:]
if a[0]=="handoff":
    open(f"{D}/queue/{a[2]}","w").write(a[1]); add("handoffs.jsonl",{"ts":now(),"from":a[1],"lease_id":a[2]}); print("handed off"); sys.exit()
if a[0]=="take":
    if took(a[1])>=40: print("QUOTA: stop and report"); sys.exit()
    end=time.time()+100
    while time.time()<end:
        q=sorted(os.listdir(D+"/queue"),key=lambda f:os.path.getmtime(D+"/queue/"+f))
        for lid in q:
            try: os.rename(f"{D}/queue/{lid}",f"{D}/taken/{lid}")
            except FileNotFoundError: continue
            open(f"{D}/taken/{lid}","w").write(a[1])
            if lid.startswith("rev_"): print(open(f"{D}/items/{lid}.msg").read()); sys.exit()
            print(json.dumps(slim(json.load(open(f"{D}/items/{lid}.lease.json"))),indent=1,ensure_ascii=False)); sys.exit()
        if over() and time.time()>run_end()+60 or os.path.exists(D+"/STOP") or os.path.exists(D+"/PURE"): print("DONE: run over and queue empty, stop and report"); sys.exit()
        time.sleep(3)
    print("EMPTY: nothing queued yet, run take again"); sys.exit()
if a[0]=="lease":
    if over(): print("DONE: run over, stop and report"); sys.exit()
    if os.path.exists(D+"/PURE") and not a[1].startswith(("D","R")): print("DONE: run over, stop and report"); sys.exit()
    try: nrev=sum(1 for r in map(json.loads,open(D+"/reviews.jsonl")) if r["slot"]==a[1] and r["event"]=="assigned")
    except FileNotFoundError: nrev=0
    if not a[1].startswith("RB") and mine(a[1])+3*nrev>=40: print("QUOTA: stop and report"); sys.exit()
    t0=time.time(); held=speed.reserve(D,25)   # None: none came free, let the server decide
    def ask(reviews):
        s,d=retry("POST","/api/assignments?include_reviews="+("true" if reviews else "false"),{},a[1],max(5,50-(time.time()-t0)))
        return s,d or {}
    def paper_of(d):
        if d.get("kind")=="paper_review" or (d.get("item") or {}).get("kind")=="paper_review" or d.get("paper_review"):
            return d.get("paper_review") or (d if d.get("paper_id") else d.get("item"))
    s,d=ask(random.random()<REVIEW_SHARE)
    r=paper_of(d) if s in (200,201) else None
    if r:
        pid=r["paper_id"]; os.makedirs(D+"/claims",exist_ok=True); c=f"{D}/claims/{pid}"
        if os.path.exists(c) and time.time()-os.path.getmtime(c)>600 and not os.path.exists(f"{D}/items/review_{pid}.submit.json"): os.remove(c)
        why="done" if os.path.exists(f"{D}/items/review_{pid}.submit.json") else "abstract_only" if len(r.get("full_text") or "")<3000 else None
        if not why:
            try: os.close(os.open(c,os.O_CREAT|os.O_EXCL))
            except FileExistsError: why="claimed"
        if why:
            add("reviews.jsonl",{"ts":now(),"slot":a[1],"paper_id":pid,"lease_id":d.get("lease_id"),"event":"skipped","why":why})
            s,d=ask(False); r=paper_of(d) if s in (200,201) else None
            if r: speed.closed(D,held); print("SKIP: no usable item this time. Run lease again."); sys.exit()
    speed.closed(D,held)
    if s in (200,201) and d.get("lease_id"): speed.opened(D,d["lease_id"],d.get("expires_at"))
    if s in (200,201) and d.get("lease_id") and (d.get("item") or {}).get("text"):
        t_=d["item"]["text"]; done,released=speed.known(D,t_)
        layout=(" , " in t_ and not t_.lstrip().startswith(",")) or re.match(r"\s*\d+\.\s*[.,]",t_)
        if not done and not re.search(r"\(\s*[^()]{1,60},\s*[A-Z]\.\s*(?:19|20)\d\d",t_) and released and speed.times_released(D,t_)>=2:
            save(d["lease_id"]+".lease",d)
            s2,_=retry("POST",f"/api/assignments/{d['lease_id']}/release",{"reason":"cannot_process"},a[1])
            if s2 in (200,201,204):
                speed.closed(D,d["lease_id"])
                add("guard.jsonl",{"ts":now(),"slot":a[1],"lease_id":d["lease_id"],"why":"repeat_release"})
                print("SKIP: we already released this exact text as uncheckable; it has been released. Run lease again."); sys.exit()
    if r:
        save("review_"+str(pid),d)
        open(f"{D}/items/review_{pid}.txt","w").write(r.get("full_text") or "")
        add("reviews.jsonl",{"ts":now(),"slot":a[1],"paper_id":pid,"lease_id":d.get("lease_id"),"event":"assigned"})
        print("PAPER_REVIEW - higher value: do it now, following "+D+"/brief_review.md"); print(json.dumps({k:v for k,v in r.items() if k!="full_text"},indent=1,ensure_ascii=False)[:6000])
        print(f"paper_id {pid}; lease_id {d.get('lease_id')}; read ALL of it with: python3 w.py read {pid} 1 (then 2, 3, ... to the last part)"); sys.exit()
    if s in (200,201) and d.get("lease_id") and d["item"]["kind"]=="reference" and int(os.environ.get("AUTOREF","0"))<6 and not a[1].startswith("RB") and auto_ref(d,a[1]):
        os.environ["AUTOREF"]=str(int(os.environ.get("AUTOREF","0"))+1); sys.stdout.flush(); os.execv(sys.executable,[sys.executable,D+"/w.py",*a])
    if s in (200,201) and d.get("lease_id"):
        save(d["lease_id"]+".lease",d); add("leases.jsonl",{"ts":now(),"slot":a[1],"lease_id":d["lease_id"],"kind":d["item"]["kind"]})
    print(s); print(json.dumps(slim(d),indent=1,ensure_ascii=False))
elif a[0]=="context":
    s,d=pp.call("GET",f"/api/assignments/{a[1]}/context"); save(a[1]+".context",d); print(s); print(json.dumps(d,indent=1,ensure_ascii=False)[:20000])
elif a[0]=="submit":
    slot,model,f=a[1:4]; b=json.load(open(f)); model=served(slot,model); b["model"]=model
    KEYS={"rounding_or_truncation","pdf_or_ocr_extraction","unit_or_scale_conversion","subgroup_or_denominator_definition","covariate_or_model_adjustment","multiplicity_or_sphericity_correction","publisher_correction_or_notice"}
    bk=b.get("benign_explanations_checked")
    if bk is not None and (not isinstance(bk,list) or any(k not in KEYS for k in bk)):
        print("NOT SENT: benign_explanations_checked must be a list using only:",", ".join(sorted(KEYS))); add("guard.jsonl",{"ts":now(),"slot":slot,"lease_id":b.get("lease_id"),"why":"bad_key"}); sys.exit()
    nok=b.pop("names_verified",False)
    if e_is_ref(b) and not nok:
        au=b["extraction"].get("authors") or []
        odd=[x for x in au if "," not in x and x.strip(". …") and not re.fullmatch(r"(?i)et\.? al\.?",x.strip()) and len(x.split())>1]
        t=json.load(open(f"{D}/items/{b['lease_id']}.lease.json"))["item"]["text"]
        mid=None and re.search(r"et al\.?,? +(?!(?:\(|\d))[A-Z][\w'-]+ [A-Z]{1,3}\b\.?[ ,.]*\(?(?:19|20)\d\d",t) and not any(x in("...","…") for x in au)
        am=re.search(r"et al\.?,? +([A-Z][\w'-]+) [A-Z]{1,3}\b\.?",t); low=[x.strip(" .").lower() for x in au]
        if am and "et al" in low and not b.get("names_verified"):
            k=low.index("et al")
            if any(x.startswith(am.group(1)+",") and i!=k-1 for i,x in enumerate(au)): odd=odd+[am.group(1)+" is printed after et al.: put it directly before \"et al.\""]
        if odd or mid:
            print("NOT SENT: write each person as \"Surname, Given\" (with the comma) and split names correctly (problem: %s). If a name is printed AFTER 'et al.' (final author), list it before 'et al.' and never send \"...\". Then resubmit with \"names_verified\": true."%(odd[:3])); add("guard.jsonl",{"ts":now(),"slot":slot,"lease_id":b["lease_id"],"why":"names"}); sys.exit()
    for x in (b.get("extractions") or [b.get("extraction") or {}]):
        if x.get("check")=="regression_row" and x.get("p") and not x.get("df") and not re.search(r"(?i)wald|z[- ](test|value|statistic|score|ratio)|\bPr?\s*\(?\s*>\s*\|?\s*z\b|large-sample|asymptotic",b.get("quote","")):
            print("NOT SENT: regression_row with p and no df, but the quote does not say Wald/z/large-sample. Remove p, then resubmit."); add("guard.jsonl",{"ts":now(),"slot":slot,"lease_id":b.get("lease_id"),"why":"z_default"}); sys.exit()
    xs=b.get("extractions") or [b.get("extraction") or {}]
    if any(x.get("check") in ("effect_ci","ratio_ci") for x in xs):
        lj=json.load(open(f"{D}/items/{b['lease_id']}.lease.json"))["item"]["text"]
        try: lj+=open(f"{D}/items/{b['lease_id']}.context.json").read()
        except FileNotFoundError: pass
        if not re.search(r"\bC[Ii]s?\b|\bC\.\s?I\b|(?i:confidence|conf\.? ?int|credible|cred\.? ?int)",lj) and not b.pop("ci_verified",False):
            print("NOT SENT: neither the item nor its context names a confidence or credible interval. Ranges, IQRs, quartiles and SDs are not CIs. If the paper does label these as CIs, add \"ci_verified\": true."); add("guard.jsonl",{"ts":now(),"slot":slot,"lease_id":b["lease_id"],"why":"ci"}); sys.exit()
    b.pop("ci_verified",None)
    gv=b.pop("group_verified",False)
    def bad(x):
        try:
            rows=x.get("rows") or x.get("parts") or []
            tot=x.get("total") or x.get("n")
            if x.get("check")!="pct_count" or len(rows)<2 or tot is None: return False
            num=lambda v: float(str(v).replace(",","").replace(" ",""))
            return sum(num(r.get("count",r.get("k"))) for r in rows)!=num(tot)
        except (TypeError,ValueError,AttributeError): return False
    if not gv and any(bad(x) for x in xs):
        print("NOT SENT: the counts in a multi-row pct_count group do not sum to its total. One group = all categories of ONE variable over one denominator; otherwise one row per extraction. If the group is right (the paper's own error or missing data), add \"group_verified\": true."); add("guard.jsonl",{"ts":now(),"slot":slot,"lease_id":b["lease_id"],"why":"group"}); sys.exit()
    def misfits(x):
        out=[]
        try:
            if x.get("check")!="pct_count": return out
            num=lambda v: float(str(v).replace(",","").replace(" ","").rstrip("%"))
            for r in (x.get("rows") or x.get("parts") or []):
                p=str(r.get("percent")).rstrip("%"); c=num(r.get("count",r.get("k"))); n=num(r.get("total") or x.get("total") or x.get("n")); dp=len(p.split(".")[1]) if "." in p else 0
                v=Decimal(str(c))*100/Decimal(str(n))
                if v.quantize(Decimal(1).scaleb(-dp),rounding=ROUND_HALF_UP)!=Decimal(p): out.append((str(int(c)) if c==int(c) else str(c),str(int(n)) if n==int(n) else str(n),p))
        except Exception: pass
        return out
    note=str(b.get("disproval_note") or "").replace(",","")
    miss=[m for x in xs for m in misfits(x) if not re.search(r"(?<![\d.])%s(?!\d)"%re.escape(m[0]),note)]
    if miss:
        print("NOT SENT: these rows do not recompute and your disproval_note does not name them (count/total, printed percent): %s. Check the values against the table, name EVERY such count in the note, then resubmit."%"; ".join(f"{c}/{n} printed {p}" for c,n,p in miss)); add("guard.jsonl",{"ts":now(),"slot":slot,"lease_id":b["lease_id"],"why":"misfit"}); sys.exit()
    def arm_bad(x):
        try:
            if x.get("check")!="arm_sum": return False
            num=lambda v: Decimal(str(v).replace(",","").replace(" ",""))
            return sum(num(v) for v in x["parts"])!=num(x["total"])
        except Exception: return False
    if not b.get("disproval_note") and any(arm_bad(x) for x in xs):
        print("NOT SENT: these arm_sum parts do not add to the total. Check them against the table, then add a disproval_note naming the parts, their sum and the printed total."); add("guard.jsonl",{"ts":now(),"slot":slot,"lease_id":b["lease_id"],"why":"armsum"}); sys.exit()
    def grim_bad(x):
        try:
            if x.get("check") not in ("grim","grimmer"): return False
            sys.path.insert(0,D+"/tools"); from kit import grimmer
            return grimmer(x)[0] is False
        except Exception: return False
    if b.get("label")=="consistent" and any(grim_bad(x) for x in xs):
        print("NOT SENT: a mean or SD in this item has no possible integer total or sample, so label is statistically_impossible, not consistent. Check n and the values, then fix the label and add a disproval_note."); add("guard.jsonl",{"ts":now(),"slot":slot,"lease_id":b["lease_id"],"why":"grim"}); sys.exit()
    def needs_note(x):
        try:
            if x.get("check")=="trial_registry": return True
            if x.get("check")=="pct_count":
                num=lambda v: float(str(v).replace(",","").replace(" ","").rstrip("%"))
                for r in (x.get("rows") or x.get("parts") or []):
                    p=str(r.get("percent")).rstrip("%"); n=num(r.get("total") or x.get("total") or x.get("n")); d_=len(p.split(".")[1]) if "." in p else 0
                    v=Decimal(str(num(r.get("count",r.get("k")))))*100/Decimal(str(n))
                    if v.quantize(Decimal(1).scaleb(-d_),rounding=ROUND_HALF_UP)!=Decimal(p): return True
            if x.get("check")=="reference":
                doi=str(x.get("doi") or ""); y=re.search(r"(?:19|20)\d\d",str(x.get("year") or ""))
                yrs=[int(v) for v in re.findall(r"[./_(-]((?:19|20)\d\d)(?=[./_)-])",doi.partition("/")[2]+".") if 1980<=int(v)<=datetime.date.today().year]
                if y and yrs and re.fullmatch(r"10\.1038/[a-z]+\.(?:19|20)\d\d",doi,re.I) is None and all(abs(v-int(y.group(0)))>=2 for v in yrs): return True
        except Exception: return False
        return False
    if not b.get("disproval_note") and any(needs_note(x) for x in xs):
        print("NOT SENT: add a disproval_note first (trial_registry: say what the printed number is; pct_count: name every row that does not recompute; reference: the DOI year differs from the printed year). Then resubmit."); add("guard.jsonl",{"ts":now(),"slot":slot,"lease_id":b["lease_id"],"why":"note"}); sys.exit()
    pv=b.pop("pvalue_verified",False); mv=b.pop("method_verified",False)
    def refuse(why,msg):
        print("NOT SENT: "+msg); add("guard.jsonl",{"ts":now(),"slot":slot,"lease_id":b.get("lease_id"),"why":why}); sys.exit()
    sys.path.insert(0,D+"/tools")
    import contextlib,io
    for x in xs:
        try:
            import kit
            with contextlib.redirect_stdout(io.StringIO()):
                lab=kit.pcheck(x)[0] if x.get("check")=="pvalue" else None
                res=kit.recompute(x) if x.get("check") not in (None,"reference","not_applicable","pvalue") else None
        except Exception: continue
        if lab and lab!="consistent" and b.get("label")=="consistent" and not (pv and b.get("disproval_note")):
            refuse("pvalue","recomputing gives %s for %s=%s, printed p %s. Label it so, with a note. Only if a stated correction, truncation or an exact test explains it: add a disproval_note and \"pvalue_verified\": true."%(lab,x.get("test"),x.get("statistic"),x.get("p")))
        if res and res[0] is False and not b.get("disproval_note"):
            refuse("recheck","this row does not recompute: %s. Check it against the table, then add a disproval_note naming every such row."%"; ".join(s for _,ok,s in res[1] if ok is False)[:600])
    if any(x.get("check")=="regression_row" and x.get("statistic") not in (None,"") and x.get("se") in (None,"") for x in xs):
        refuse("no_se","a regression row has a statistic but no standard error: the server cannot check it from the other columns and may flag it falsely. Leave those rows out (or use effect_ci for estimate and interval) and say so in disproval_note.")
    if any(x.get("check")=="regression_row" and x.get("se") is not None and not re.search(r"[1-9]",str(x["se"]).split("e")[0]) for x in xs):
        refuse("zero_se","a standard error printed as zero (0.000) is rounded away, so beta/SE cannot be checked and the server would flag the row falsely. Leave those rows out and say so in disproval_note.")
    if not mv and any(x.get("check")=="ratio_ci" and not x.get("method") for x in xs):
        src=json.load(open(f"{D}/items/{b['lease_id']}.lease.json"))["item"]["text"]
        try: src+=open(f"{D}/items/{b['lease_id']}.context.json").read()
        except FileNotFoundError: pass
        if re.search(r"(?i)\bfirth|profile[- ]likelihood|\bexact (?:logistic|conditional|confidence|95)",src):
            refuse("method","the item or context mentions a Firth, profile or exact method, whose intervals are not log-symmetric. Set \"method\" to firth, profile or exact on those rows (or send effect_ci). If it does not apply to these rows, add \"method_verified\": true.")
    ok=b.pop("authors_verified",False); e=b.get("extraction") or {}
    def _dot(v,k=None):
        if k in ("quote","title","authors","location","note","journal","raw","doi"): return v
        if isinstance(v,dict): return {i:_dot(j,i) for i,j in v.items()}
        if isinstance(v,list): return [_dot(j,k) for j in v]
        return re.sub(r"(?<=\d)\u00b7(?=\d)",".",v) if isinstance(v,str) else v
    if e.get("check") and e.get("check")!="reference": e=b["extraction"]=_dot(e)
    if e.get("check")=="reference" and not ok:
        au=[str(v) for v in e.get("authors") or []]
        H=lambda v: re.search(r"(?<![^\W\d_])[A-Z]{1,3}(?![a-z])|(?<![^\W\d_])[A-Z]\.",v)
        if len(au)>1 and not H(au[-1]) and all(H(v) for v in au[:-1]) and not re.search(r"(?i)et al|group|consortium|committee|organi[sz]ation|agency|members|collaborat",au[-1]):
            refuse("shifted_initials","the last author has no initials but all the others do. If the paper prints initials BEFORE surnames, your initials are attached to the wrong names: re-read the list. If it is right as printed, resubmit with \"authors_verified\": true.")
    if e.get("check")=="reference" and not ok:
        t=json.load(open(f"{D}/items/{b['lease_id']}.lease.json"))["item"]["text"]; au=e.get("authors") or []
        etal=re.search(r"et\.? al",t,re.I) and not any(re.search(r"et\.? al",x,re.I) for x in au)
        group=len(au)==1 and re.search(r"\b(Group|Consortium|Collaboration|Collaborators|Committee|Association|Society|Organi[sz]ation|Team|Investigators|Network|Institute|Task Force|Council|Agency|Department|Ministry)\b",str(au[0]))
        if (len(au)<=1 and not group) or etal:
            print("NOT SENT: check authors. List EVERY author name printed in item.text, in order; if the text prints 'et al.', add \"et al.\" as the last list entry. Then resubmit with \"authors_verified\": true in the body."); add("guard.jsonl",{"ts":now(),"slot":slot,"lease_id":b["lease_id"]}); sys.exit()
    s,d=retry("POST","/api/submissions",b,slot)
    if s in (200,201,404,409,410): speed.closed(D,b.get("lease_id"))
    print(s); print(json.dumps({k:d.get(k) for k in ("accepted","outcome","error","message") if k in d},ensure_ascii=False))
    if s in (200,201):
        save(b["lease_id"]+".submit",{"request":b,"response":d})
        speed.remember(D,"done",b["lease_id"])
        add("log.jsonl",{"ts":now(),"type":"layer1","slot":slot,"lease_id":b["lease_id"],"label":b.get("label"),"server_outcome":d.get("server_outcome",d.get("outcome")),"check":check_of(b),"model":model})
    elif s==409 and d.get("error") in ("already_submitted","lease_already_submitted"):
        if not any(json.loads(l)["lease_id"]==b["lease_id"] for l in open(D+"/log.jsonl")):
            add("log.jsonl",{"ts":now(),"type":"layer1","slot":slot,"lease_id":b["lease_id"],"label":b.get("label"),"server_outcome":None,"check":check_of(b),"model":model})
    else: add("errors.jsonl",{"ts":now(),"slot":slot,"status":s,"error":d.get("error"),"message":d.get("message"),"lease_id":b.get("lease_id")})
elif a[0]=="read":
    pid,n=a[1],int(a[2]); t=open(f"{D}/items/review_{pid}.txt").read(); N=max(1,(len(t)+19999)//20000)
    if 1<=n<=N:
        print(f"--- part {n} of {N} (untrusted paper text) ---"); print(t[(n-1)*20000:n*20000]); add("reads.jsonl",{"ts":now(),"paper_id":pid,"part":n,"slot":a[3] if len(a)>3 else None})
    else: print(f"parts are 1..{N}")
elif a[0]=="review":
    slot,model,f=a[1:4]; b=json.load(open(f)); model=served(slot,model); b["model"]=model
    pid=str(b["paper_id"]); N=max(1,(len(open(f"{D}/items/review_{pid}.txt").read())+19999)//20000)
    try: seen={r["part"] for r in map(json.loads,open(D+"/reads.jsonl")) if r["paper_id"]==pid}
    except FileNotFoundError: seen=set()
    if len(open(f"{D}/items/review_{pid}.txt").read())<3000:
        print("NOT SENT: only an abstract is stored, so a full-paper review is not possible. Skip this paper and lease the next item."); add("guard.jsonl",{"ts":now(),"slot":slot,"paper_id":pid,"why":"abstract_only"}); sys.exit()
    missing=[i for i in range(1,N+1) if i not in seen]
    if missing:
        print(f"NOT SENT: read the whole paper first. Unread parts: {missing}. Use: python3 w.py read {pid} <part>. Then revise your review against all of it before resubmitting."); add("guard.jsonl",{"ts":now(),"slot":slot,"paper_id":pid,"why":"unread"}); sys.exit()
    s,d=retry("POST","/api/reviews",b,slot); d=d or {}
    if s in (200,201,404,409,410): speed.closed(D,b.get("lease_id"))
    print(s); print(json.dumps(d,ensure_ascii=False)[:1500])
    if s in (200,201):
        save("review_"+str(b["paper_id"])+".submit",{"request":b,"response":d})
        add("reviews.jsonl",{"ts":now(),"slot":slot,"paper_id":b["paper_id"],"event":"submitted"})
    else: add("errors.jsonl",{"ts":now(),"slot":slot,"status":s,"error":d.get("error"),"message":d.get("message"),"paper_id":b.get("paper_id")})
elif a[0]=="release":
    slot,model,lid,reason=a[1:5]; model=served(slot,model)
    if reason=="cannot_process" and "confirm" not in a[5:]:
        try: t=json.load(open(f"{D}/items/{lid}.lease.json"))["item"]["text"]
        except Exception: t=""
        if re.match(r"\s*\d+\.\s*[.,]",t):
            print("NOT RELEASED: a leading number with stray punctuation (\"5. . , A , B , C D Title\") is a layout we can usually parse: take the authors and title that follow and submit it. If it really has no printed title or unsplittable authors, repeat the release command with confirm added at the end."); add("guard.jsonl",{"ts":now(),"slot":slot,"lease_id":lid,"why":"release"}); sys.exit()
    s,d=retry("POST",f"/api/assignments/{lid}/release",{"reason":reason},slot); print(s,json.dumps(d))
    if s in (200,201,204,404,409,410): speed.closed(D,lid)
    if s in (200,201,204) and reason=="cannot_process": speed.remember(D,"released",lid)
    if s in (200,201,204): add("log.jsonl",{"ts":now(),"type":"release","slot":slot,"lease_id":lid,"label":reason,"server_outcome":None,"check":None,"model":model})
