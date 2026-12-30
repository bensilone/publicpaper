#!/usr/bin/env python3
"""Shared batch helper for Layer 1 workers. You read the item and choose the check; this parses, recomputes, writes the body.
Table builders only PREVIEW (they write items/<lease>.body.json and print every row). Compare the print with the item, then:
  python3 tools/kit.py send <slot> <model> <lease_id>... [--lease]     submits through w.py, then leases the next item
  python3 tools/kit.py show <lease_id>                                 table with line and column numbers, all candidates
In a script in work/<slot>/ (first line: import sys; sys.path.insert(0,"<workdir>/tools"); from kit import *):
  t=Table(lid)                      refuses rows whose cell count differs; answer each with fix={line:"lead"|"tail"|1|"head"|"skip"}
                                    lead = first (row-span) cell is missing, tail = last cells are missing, a number = column where the
                                    row's first cell belongs, head = header, skip = not data; fix={"rest":..} covers all others
  pct(t,{col:"total"},groups=[[line,..]],skip={line:"reason"})   groups: every category of ONE variable; other rows go singly
                                    count and percent in separate columns: {(3,4):"120"}
  ci(t,"ratio_ci",[(est,lo,hi)],ratio="OR",skip=..) / ci(t,"effect_ci",[col],...)   3 columns, or 1 or 2 columns holding them
  arms(lid,[(["40","60"],"100"),..])   pvals(lid,[dict(test=,statistic=,df=,p=,tails=),..],label=)   rows(lid,check,[dict,..])
  ref(lid,title,authors,year,doi)   heed its CHECK line: it lists names you may have missed (no author printed at all: [], no_author=True, note=;
                                    a printed DOI that is only the containing book's: leave doi out, book_doi=True, note=)
  na(lid,reason,considered=[..])
  rows(lid,"grim"/"grimmer",..) refuses when one smaller n fits every row of a group (missing answers); n_ok=True only if the text rules that out
Every builder takes quote=, note=, benign=. An override flag is never set for you: pass verified=["authors_verified"] only after
w.py printed NOT SENT for that lease and you checked what it asked (also names_, group_, ci_, pvalue_ and method_verified)."""
import json,math,os,re,subprocess,sys
from decimal import Decimal as D, ROUND_HALF_UP, InvalidOperation
PP=os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FLAGS={"names_verified":"names","authors_verified":None,"group_verified":"group","ci_verified":"ci","pvalue_verified":"pvalue","method_verified":"method"}
NUM=r"(?:[-−–‐‑]\s?)?(?:\d[\d,]*(?:[.·]\d+)?|[.·]\d+)"
SNUM=rf"(?:\+\d[\d,]*(?:[.·]\d+)?|\+[.·]\d+|{NUM})"      # a printed plus sign, kept as printed
def dash(s): return re.sub("[−–‐‑]","-",s)
class Refused(Exception): pass
def no(msg): raise Refused("REFUSED (nothing written or sent): "+msg)
def _lid(l):
    if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",str(l)): no("not a full lease id: %r"%l)
    return l
def _stale(lid):
    p=f"{PP}/items/{_lid(lid)}.body.json"        # an older preview must not be sent after a refusal
    if os.path.exists(p) and not os.path.exists(f"{PP}/items/{lid}.submit.json"): os.replace(p,p[:-5]+".old")
def text(lid): return json.load(open(f"{PP}/items/{_lid(lid)}.lease.json"))["item"]["text"]
def val(s):
    s=re.sub(r"^\+(?=[\d.])","",re.sub(r"^-\s+","-",dash(str(s).strip())).replace("·","."))     # +0.84
    if re.fullmatch(r"-?0\d*,\d{3}",s): no("%r is a three-decimal comma number. By its rules the server reads a comma before three digits as a thousands group (0,339 would be 339) and does not find 0.339 in the quote, so it cannot be sent in either form. Leave those rows out and name them; if nothing else is left, na() with this reason (not a release)"%s)
    if re.fullmatch(r"-?\d{1,3}(?:\s\d{3})+",s): s=re.sub(r"\s","",s)     # 316 270
    if re.fullmatch(r"-?\d+,\d{1,2}",s): s=s.replace(",",".")           # printed comma decimal
    elif "," in s:
        if not re.fullmatch(r"-?\d{1,3}(?:,\d{3})+(?:\.\d+)?",s): no("ambiguous number %r"%s)
        s=s.replace(",","")
    try: return D(s)
    except InvalidOperation: no("not a number: %r"%s)
def dp(s): return max(0,-val(s).as_tuple().exponent)
def half(s): return D(5).scaleb(-dp(s)-1)
def bin_(s): v,h=val(s),half(s); return v-h,v+h
def up(v,d): return v.quantize(D(1).scaleb(-d),rounding=ROUND_HALF_UP)

# ---------- tables ----------
class Table:
    """rows: {line number: [cells]}. Line numbers are those printed by show."""
    def __init__(s,lid,fix=None,quiet=False):
        _stale(lid); s.lid=lid; s.text=text(lid); s.lines=s.text.split("\n"); fix=dict(fix or {}); s.rows={}; s.head=[]
        raw={i:[c.strip() for c in l.split("|")] for i,l in enumerate(s.lines) if "|" in l}
        if not raw: no("no '|' rows in this item; build the rows by hand with rows()")
        w=[len(c) for c in raw.values()]; s.width=max(set(w),key=lambda x:(w.count(x),x)); s.width=max([s.width]+[x for x in w if w.count(x)>1])
        rest=fix.pop("rest",None); unknown=set(fix)-set(raw)
        if unknown: no("fix names lines that are not table rows: %s"%sorted(unknown))
        odd=[]; moved=[]; first=min(raw)
        for i,c in raw.items():
            gap=s.width-len(c); f=fix.get(i,rest if gap and i!=first else None)
            if f not in (None,"lead","tail","head","skip") and not (type(f) is int and 0<=f<=max(gap,0)): no(f"fix for line {i} must be lead, tail, head, skip or a column from 0 to {max(gap,0)}")
            if f=="skip": continue
            if f=="head" or (i==first and f is None): s.head.append(i)
            if gap>0 and (f in ("lead","tail") or type(f) is int):
                k=gap if f=="lead" else 0 if f=="tail" else f; c=[""]*k+c+[""]*(gap-k); moved.append(i)
            elif gap and i not in s.head: odd.append(i); continue
            s.rows[i]=c
        if odd: no("%d of %d rows do not have %d cells. Decide for each line whether the first cell (lead) or last cells (tail) are missing, or head/skip:\n%s"%(len(odd),len(raw),s.width,"\n".join(f"  {i} [{len(raw[i])}] {s.lines[i][:150]}" for i in odd)))
        s.data={i:c for i,c in s.rows.items() if i not in s.head}
        if quiet: return
        print(f"table: {s.width} columns, {len(s.data)} data rows of {len(raw)}; header lines {s.head}; skipped lines {[i for i in raw if i not in s.rows]}")
        for i in moved: print(f"  aligned {i}: "+" | ".join(f"{k}:{x}" for k,x in enumerate(s.rows[i])))
        loose=[i for i,l in enumerate(s.lines) if i>first and i<max(raw) and i not in raw and re.search(r"\d",l)]
        if loose: print("CHECK: lines inside the table with a number but no cells: "+"; ".join(f"{i} {s.lines[i][:60]!r}" for i in loose))
    def name(s,i): return (s.rows[i][0] or "(row above) "+(s.rows[i][1] if s.width>1 else ""))[:45]
PCT=re.compile(r"(\d[\d,]*)\s*(?:/\s*(\d[\d,]*)\s*)?[(\[]\s*(\d+(?:[.,·]\d+)?|[.·]\d+)\s*%?\s*[)\]]\s*[*†‡§a-e]?")
def _skip(t,skip):
    skip=dict(skip or {})
    for i,r in skip.items():
        if i not in t.rows: no(f"skip names line {i}, which is not a parsed row")
        if len(str(r))<4: no(f"skip line {i} needs a reason")
    return skip
def pct(t,totals,groups=(),skip=None,location=None,**kw):
    """totals {column or (count column, percent column): printed total}. A cell may be 12 (34.5) or 12/40 (30.0). Any other cell with a digit in it must be in skip."""
    skip=_skip(t,skip); got={}; bad=[]; blank=[]
    for c in totals:
        cs=c if isinstance(c,tuple) else (c,)
        if len(cs)>2 or any(not 0<k<t.width for k in cs): no(f"column {c} does not exist (1-{t.width-1})")
        for i,r in t.data.items():
            if i in skip: continue
            x=r[c] if len(cs)==1 else f"{r[cs[0]]} ({r[cs[1]]})" if r[cs[0]] or r[cs[1]] else ""
            m=PCT.fullmatch(re.sub(r"(?<=\d)[\u2009\u202f\u00a0 ](?=\d{3}(?!\d))","",x))
            if m: got[i,c]=(m[1],m[3],m[2] or str(totals[c]))
            elif re.search(r"\d",x): bad.append((i,c,x))
            else: blank.append((i,c,x))
    if bad: no("cells that are not count (percent); skip those lines with a reason or build them by hand: "+"; ".join(f"line {i} col {c} {x!r}" for i,c,x in bad[:30]))
    if blank: print("no number in:", "; ".join(f"line {i} col {c} {x!r}" for i,c,x in blank))
    ex=[]; used=set(); loc=location or _loc(t.text)
    for g in groups:
        for i in g:
            if i not in t.data or i in skip: no(f"group line {i} is not a usable data row")
            if i in used: no(f"line {i} is in two groups")
            used.add(i)
        for c in totals:
            k=[(i,c) for i in g if (i,c) in got]
            if not k: continue
            if len(k)!=len(g): print(f"group {g} col {c}: only {len(k)} of {len(g)} cells have a number")
            if len({got[x][2] for x in k})>1: no(f"group {g} col {c} has different denominators; send those rows singly")
            ex.append((str(min(k)[0]).zfill(4),[got[x] for x in k]))
    ex+=[(str(i).zfill(4),[v]) for (i,c),v in got.items() if i not in used]
    ex=[{"check":"pct_count","location":loc,"total":r[0][2],"rows":[{"count":a,"percent":b} for a,b,_ in r]} for _,r in sorted(ex,key=lambda x:x[0])]
    print(f"parsed {len(got)} count (percent) cells; skipped lines: "+("; ".join(f"{i} {t.name(i)!r}: {r}" for i,r in skip.items()) or "none"))
    return build(t.lid,ex,**kw)
def ci(t,check,cols,ratio=None,skip=None,location=None,**kw):
    if check not in ("ratio_ci","effect_ci"): no("ci() is for ratio_ci or effect_ci")
    if check=="ratio_ci" and ratio not in ("OR","RR","HR"): no("ratio must be OR, RR or HR")
    skip=_skip(t,skip); ex=[]; bad=[]; loc=location or _loc(t.text); sep=r"(?:\s*(?:to|–|-|−|—|~|∼|～|〜|‐|‑)\s*|[,;]\s+)"; ref_=[]
    for i,r in t.data.items():
        if i in skip: continue
        for c in cols:
            c=c if isinstance(c,(tuple,list)) else (c,)
            if any(not 0<k<t.width for k in c): no(f"column set {c} does not exist (0-{t.width-1})")
            cells=[r[k] for k in c]; s=" ".join(cells)
            if not re.search(r"\d",s) or (len(c)>1 and not re.search(r"\d",r[c[-1]])) or re.fullmatch(r"1(?:\.0+)?(?:\s*\(?[A-Za-z. ]+\)?)?",s.strip()): ref_.append(f"{i} {t.name(i)!r} {s.strip()!r}"); continue
            if len(c)==3: v=cells if all(re.fullmatch(SNUM,x) for x in cells) else None
            else:
                m=re.fullmatch(rf"({SNUM})\s*%?\s*[*†‡§]*\s*[(\[]?\s*({SNUM})\s*%?{sep}({SNUM})\s*%?\s*[)\]]?\s*[*†‡§]*",s); v=m and m.groups()
            if not v: bad.append((i,c,s)); continue
            e={"check":check,"location":loc,"estimate":v[0],"ci_low":v[1],"ci_high":v[2]}
            if ratio and check=="ratio_ci": e["ratio"]=ratio
            ex.append(e)
    if ref_: print("no interval, not sent: "+"; ".join(ref_))
    if skip: print("skipped: "+"; ".join(f"{i} {t.name(i)!r}: {r}" for i,r in skip.items()))
    if bad: no("cells that are not estimate and interval: "+"; ".join(f"line {i} cols {c} {s!r}" for i,c,s in bad[:30]))
    if not re.search(r"\bC\.?\s?I\.?s?\b|(?i:confiden|credib)",t.text): print("WARNING: the item does not call these confidence intervals. Check the context; ranges and IQRs are never sent.")
    return build(t.lid,ex,**kw)
def _loc(x):
    m=re.match(r"\s*((?:Supplementary |Supplemental |Extended Data )?(?:Table|TABLE|Fig(?:ure)?\.?|FIGURE)\s+[A-Za-z]?[\dIVXLivx]+(?:[.-]\d+)?[A-Za-z]?)\b",x)
    return m[1] if m else no("no location label at the start of the item; pass location=")

# ---------- recomputation: returns (fits, text) or (None, why it was not recomputed) ----------
def _p(test,stat,df,df2,tails):
    from scipy import stats as S
    x=abs(stat)
    if test=="z": p=2*S.norm.sf(x)
    elif test in ("t","welch"): p=2*S.t.sf(x,df)
    elif test=="r": p=2*S.t.sf(x*math.sqrt(df/(1-x*x)),df) if x<1 else 0.0
    elif test=="f": return float(S.f.sf(stat,df,df2))
    elif test=="chi_square": return float(S.chi2.sf(stat,df))
    else: no(f"unknown test {test!r}")
    return float(p/2 if int(tails)==1 else p)
def pbounds(e):
    lo,hi=map(float,bin_(e["statistic"])); test=e["test"]; df=e.get("df"); df2=e.get("df2")
    if df is None and test=="r":
        if e.get("n") is None: no("r needs n or df")
        df=val(e["n"])-2
    if test!="z" and df is None: no(f"{test} needs a printed df")
    if test=="f" and df2 is None: no("f needs df2")
    df=None if df is None else float(val(df)); df2=None if df2 is None else float(val(df2))
    if test in ("f","chi_square"): lo=max(lo,0.0)
    ends=[lo,hi]+([0.0] if lo<0<hi else [])
    ps=[_p(test,x,df,df2,e.get("tails",2)) for x in ends]
    return min(ps),max(ps),_p(test,float(val(e["statistic"])),df,df2,e.get("tails",2))
def pcheck(e):
    """-> label the server rule gives, text"""
    m=re.fullmatch(r"\s*[pP]?\s*(=|<|>|≤|≥)?\s*(=?)\s*(\.?\d[\d.,]*)\s*",str(e["p"]))
    if not m: no(f"p not readable: {e['p']!r}")
    op=m[1] or e.get("comparison") or "="; p=float(val(m[3])); lo,hi,mid=pbounds(e); a,b=map(float,bin_(m[3]))
    ok={"=":hi>=a and lo<=b,"<":lo<p,"≤":lo<=p,">":hi>p,"≥":hi>=p}[op]
    s=f"{e['test']}={e['statistic']} df={e.get('df',e.get('n') and 'n-2')} printed p {e['p']} (recomputed {mid:.4g})"
    if ok: return "consistent",s
    side=None if op=="=" and a<.05<b else (p<.05 if op=="=" else True if op in "<≤" and p<=.05 else False if op in ">≥" and p>=.05 else None)
    got=True if hi<.05 else False if lo>=.05 else None
    return ("significance_threshold_mismatch" if None not in (side,got) and side!=got else "p_value_mismatch"),s
def grim_totals(mean,n):
    m,n=val(mean),int(val(n)); d=dp(mean); k0=int(m*n); r=n//10**d+2
    return [k for k in range(k0-r,k0+r+1) if up(D(k)/n,d)==m]
def grimmer(e):
    if val(e["mean"])<0: return None,"negative mean: recompute by hand"
    ks=grim_totals(e["mean"],e["n"]); n=int(val(e["n"])); s=f"mean {e['mean']} sd {e.get('sd')} n {n}"
    if not ks: return False,s+": no integer total gives this mean"
    if e["check"]=="grim": return True,s
    a,b=bin_(e["sd"]); a=max(a,D(0)); q=n if e.get("sd_kind")=="population" else n-1
    low,high=[None if e.get(x) is None else int(val(e[x])) for x in ("low","high")]; close=False
    for k in ks:
        if low is not None and high is not None:
            j,m_=divmod(k-n*low,high-low); mx=j*high**2+(0 if j>=n else (low+m_)**2+(n-j-1)*low**2)
            if not n*low<=k<=n*high: continue
        else: mx=None
        c=D(k*k)/n; lo=math.ceil(a*a*q+c-D("1e-12")); hi=b*b*q+c; f,r=divmod(k,n); least=r*(f+1)**2+(n-r)*f*f
        x=next((x for x in range(max(lo,least),max(lo,least)+2) if (x-k)%2==0 and x<hi),None)
        if x is None or (mx is not None and x>mx): continue
        if mx is None or x-c<=(mx-c)*D("0.9"): return True,s
        close=True
    if close: return None,s+": SD is close to the largest the scale allows; recompute by hand"
    return False,s+": no integer sample gives this SD"
def other_n(g):
    """g: grim/grimmer rows of one printed n. -> the one smaller n that fits every row, if that can hardly be chance, else None"""
    n=int(val(g[0]["n"])); ms=range(max(2,n//2),n)
    if len(g)<6 or n>=200 or not ms or sum(grimmer(e)[0] is False for e in g)<2: return None
    fit={m:sum(grimmer({**e,"n":str(m)})[0] is True for e in g) for m in ms}; full=[m for m in ms if fit[m]==len(g)]
    if len(full)!=1: return None
    rest=[k for m,k in fit.items() if m!=full[0]]; rate=(sum(rest)+1)/(len(rest)*len(g)+1)      # how often a row fits a wrong n
    return full[0] if rate**len(g)*len(ms)<.01 else None
def _rate(x):
    s=str(x).strip(); pc=s.endswith("%"); s=s.rstrip("% "); v=val(s); a,b=bin_(s); k=100 if pc or v>1 else 1
    return a/k,b/k
def _diag(e):
    out=[]; R={k:_rate(e[k]) for k in ("sens","spec","ppv","npv","accuracy","prevalence") if e.get(k) not in (None,"")}
    N={k:val(e[k]) for k in ("tp","fp","tn","fn","n") if e.get(k) not in (None,"")}
    def add(ok,s): out.append((D(0),ok,s))
    for name,num,den in (("sens",("tp",),("tp","fn")),("spec",("tn",),("tn","fp")),("ppv",("tp",),("tp","fp")),("npv",("tn",),("tn","fn")),("accuracy",("tp","tn"),("n",)),("prevalence",("tp","fn"),("n",))):
        if name in R and all(k in N for k in num+den) and sum(N[k] for k in den):
            v=sum(N[k] for k in num)/sum(N[k] for k in den); add(R[name][0]<=v<=R[name][1],f"{name} {e[name]} from counts is {v:.4f}")
    if all(k in N for k in ("tp","fp","tn","fn","n")): add(N["tp"]+N["fp"]+N["tn"]+N["fn"]==N["n"],f"cells add to {N['tp']+N['fp']+N['tn']+N['fn']}, n {e['n']}")
    if "sens" in R and "spec" in R:
        (a,b),(c,d)=R["sens"],R["spec"]
        if "accuracy" in R: x,y=R["accuracy"]; add(y>=min(a,c) and x<=max(b,d),f"accuracy {e['accuracy']} against sens {e['sens']} spec {e['spec']}")
        if e.get("youden"): x,y=_signed(e["youden"]); add(a+c-1<=y and b+d-1>=x,f"youden {e['youden']} from sens {e['sens']} spec {e['spec']}")
        for k,lo,hi in (("lr_pos",(a,1-c),(b,1-d)),("lr_neg",(1-b,d),(1-a,c))):
            if e.get(k):
                x,y=bin_(e[k]); l=max(lo[0],0)/lo[1] if lo[1]>0 else D("1e9"); h=hi[0]/hi[1] if hi[1]>0 else D("1e9"); add(l<=y and h>=x,f"{k} {e[k]} from sens {e['sens']} spec {e['spec']}")
    if not out: return None,[(D(0),None,"diagnostic: nothing can be checked")]
    return all(o[1] for o in out),out
def _signed(x):
    a,b=bin_(str(x).rstrip("%")); k=100 if str(x).endswith("%") or abs(val(str(x).rstrip("%")))>1 else 1
    return a/k,b/k
def _stars(e):
    leg=e.get("legend")
    if not leg: return None,[(D(0),None,"sig_stars without a legend")]
    th=sorted((float(val(v)),k) for k,v in leg.items()); m=str(e.get("stars") or "ns").strip()
    if e.get("p") not in (None,""):
        g=re.fullmatch(r"\s*[pP]?\s*(=|<|≤|>|≥)?\s*(\.?\d[\d.,]*)\s*",str(e["p"]))
        if not g: return None,[(D(0),None,f"sig_stars: p not readable {e['p']!r}")]
        a,b=map(float,bin_(g[2])); v=float(val(g[2])); lo,hi={None:(a,b),"=":(a,b),"<":(0.0,v),"≤":(0.0,v),">":(v+1e-12,1.0),"≥":(v,1.0)}[g[1]]
    elif e.get("r") not in (None,"") and e.get("n") not in (None,""): lo,hi,_=pbounds({"test":"r","statistic":e["r"],"n":e["n"]})
    elif e.get("beta") not in (None,"") and e.get("se") not in (None,""):
        b=[abs(float(x)) for x in bin_(e["beta"])]; q=[float(x) for x in bin_(e["se"])]
        zmin=(0.0 if abs(val(e["beta"]))<half(e["beta"]) else min(b))/q[1]; zmax=max(b)/q[0] if q[0]>0 else 1e9
        lo,hi=math.erfc(zmax/2**.5),math.erfc(zmin/2**.5)
    else: return None,[(D(0),None,"sig_stars: no p, r or beta/se")]
    if m.lower() in ("ns",""): ok=hi>=th[-1][0]
    else:
        i=next((i for i,(_,k) in enumerate(th) if k==m),None)
        if i is None: return None,[(D(0),None,f"sig_stars: marker {m} is not in the legend")]
        ok=lo<th[i][0] and hi>=(th[i-1][0] if i else 0.0)
    return ok,[(D(0) if ok else D(1),ok,f"marker {m} with p between {lo:.3g} and {hi:.3g}")]
CONST="fits with 1.959964 but the server uses 1.96"
def _asym(e):
    B,L,H=[bin_(e[k]) for k in ("beta","ci_low","ci_high")]
    return not (B[0]-L[1]<H[1]-B[0] and H[0]-B[1]<B[1]-L[0])
def _regci(e):
    """beta, SE and interval without a statistic, by the server's rule: 1.96 unless a t row prints its df."""
    t=e.get("test") or "z"; s=f"{e['beta']} se {e['se']}, printed CI {e['ci_low']} to {e['ci_high']}"
    if e.get("method") in ("bootstrap","percentile") or (t=="t" and not e.get("df") and e.get("method") not in ("z","wald")): return None,[(D(0),None,s+": the server does not compare this interval (t without df, or bootstrap)")]
    B,q,L,H=[bin_(e[k]) for k in ("beta","se","ci_low","ci_high")]
    if _asym(e): return None,[(D(0),None,s+": interval not symmetric around beta, the server gives not_applicable")]
    fit=lambda k: B[0]-k*q[1]<L[1] and B[1]-k*q[0]>=L[0] and B[0]+k*q[0]<H[1] and B[1]+k*q[1]>=H[0]
    if t=="t" and e.get("df"):
        from scipy import stats as S
        k=D(str(float(S.t.ppf(.975,float(val(e["df"]))))))
    else: k=D("1.96")
    ok=fit(k); b,se=val(e["beta"]),val(e["se"]); gap=max(abs(b-k*se-val(e["ci_low"])),abs(b+k*se-val(e["ci_high"])))
    why="" if ok or k!=D("1.96") or not fit(D("1.959964")) else "; "+CONST
    if e.get("p"): print("p of this row not checked (no printed statistic)")
    return ok,[(gap,ok,f"{s} (from beta and SE {b-k*se:.5g} to {b+k*se:.5g}{why})")]
def recompute(e):
    c=e["check"]
    if c=="pct_count":
        out=[]; n=val(e["total"]); ok=True
        for r in e["rows"]:
            v=val(r["count"])*100/n; x=up(v,dp(r["percent"])); f=x==val(r["percent"]); ok&=f
            out.append((abs(v-val(r["percent"])),f,f"{r['count']}/{e['total']} printed {r['percent']} ({x})"))
        if len(e["rows"])>1:
            s=sum(val(r["count"]) for r in e["rows"])
            if s!=n: ok=False; out.append((abs(s-n),False,"group counts "+"+".join(r["count"] for r in e["rows"])+f"={s}, total {e['total']}"))
        return ok,out
    if c in ("ratio_ci","effect_ci"):
        E,L,H=[bin_(e[k]) for k in ("estimate","ci_low","ci_high")]; s=f"{e['estimate']} ({e['ci_low']}, {e['ci_high']})"
        if val(e["ci_low"])>val(e["ci_high"]): return False,[(D(9),False,s+" has its limits reversed")]
        if c=="effect_ci": ok=E[1]>=L[0] and E[0]<=H[1]; return ok,[(D(0),ok,s+("" if ok else " lies outside its interval"))]
        if min(val(e[k]) for k in ("estimate","ci_low","ci_high"))<=0: return None,[(D(0),None,s+" not positive")]
        g=(val(e["ci_low"])*val(e["ci_high"])).sqrt(); ok=(max(L[0],D(0))*max(H[0],D(0))).sqrt()<=E[1] and (L[1]*H[1]).sqrt()>=E[0]
        if val(e["ci_high"])/val(e["ci_low"])>20: return None,[(D(0),None,s+" upper/lower over 20: the server gives not_applicable")]
        return ok,[(abs((val(e["estimate"])/g).ln()),ok,f"{s} log midpoint {g:.3g}")]
    if c=="arm_sum":
        s=sum(val(x) for x in e["parts"]); gap=abs(s-val(e["total"])); whole=[x for x in e["parts"] if dp(x)==0]
        # the server takes whole-number parts as exact counts
        room=D(0) if len(whole)==len(e["parts"]) and dp(e["total"])==0 else sum(half(x) for x in e["parts"] if dp(x))+half(e["total"])
        soft=" (inside rounding if the whole-number parts are rounded amounts)" if room<gap<=room+len(whole)*D("0.5") and room else ""
        return gap<=room,[(gap,gap<=room,"+".join(e["parts"])+f"={s}, printed {e['total']}"+soft)]
    if c=="pvalue":
        l,s=pcheck(e); return l=="consistent",[(D(0) if l=="consistent" else D(1),l=="consistent",s)]
    if c in ("grim","grimmer"):
        ok,s=grimmer(e); return ok,[(D(1),ok,s)]
    if c=="regression_row" and e.get("se") and e.get("statistic"):
        b=[abs(x) for x in bin_(e["beta"])]; b=(D(0) if val(e["beta"]).copy_abs()<half(e["beta"]) else min(b),max(b)); q=bin_(e["se"]); t=bin_(str(val(e["statistic"]).copy_abs()))
        ok=(q[0]<=0 or b[1]/q[0]>=t[0]) and b[0]/q[1]<=t[1]; v=abs(val(e["beta"]))/val(e["se"]) if val(e["se"]) else D(0)
        out=[(abs(v-abs(val(e["statistic"]))),ok,f"{e['beta']}/{e['se']}={v:.3f}, printed {e['statistic']}")]
        if e.get("test")=="z" or e.get("df"):
            if e.get("p"): l,x=pcheck(e); f=l=="consistent"; ok&=f; out.append((D(0) if f else D(1),f,x))
            m=re.fullmatch(r"\s*[pP]?\s*=?\s*(\.?\d[\d.,]*)\s*",str(e.get("p") or ""))
            if m and q[0]>0 and e.get("comparison") in (None,"="):     # the server takes p from beta/SE, not from the printed statistic
                d=None if e.get("test")=="z" else float(val(e["df"])); tt="z" if d is None else "t"
                hi,mid,lo=[_p(tt,float(x),d,None,e.get("tails",2)) for x in (b[0]/q[1],v,b[1]/q[0])]; a,z=map(float,bin_(m[1])); f=hi>=a and lo<=z; ok&=f
                if not f: out.append((D(1),f,f"{e['beta']}/{e['se']} gives p {mid:.3g}, printed {e['p']}"))
            if e.get("ci_low") and e.get("ci_high"):
                from scipy import stats as S
                k=D("1.96") if e.get("test")=="z" else D(str(float(S.t.ppf(.975,float(val(e["df"])))))); B=bin_(e["beta"]); L,H=bin_(e["ci_low"]),bin_(e["ci_high"])
                f=B[0]-k*q[1]<=L[1] and B[1]-k*q[0]>=L[0] and B[0]+k*q[0]<=H[1] and B[1]+k*q[1]>=H[0]; ok&=f
                out.append((D(0) if f else D(1),f,f"{e['beta']} se {e['se']} gives CI {val(e['beta'])-k*val(e['se']):.4g} to {val(e['beta'])+k*val(e['se']):.4g}, printed {e['ci_low']} to {e['ci_high']}"))
        elif e.get("p") or e.get("ci_low"): print("p and CI of this row not checked (no df, not z)")
        return ok,out
    if c=="regression_row" and e.get("se") and e.get("ci_low") and e.get("ci_high"): return _regci(e)
    if c=="flow_count":
        out=[]; ok=True
        for r in e.get("relations") or []:
            v=val(r["count"])*100/val(r["of"]); pc=str(r["percent"]).rstrip("%"); f=up(v,dp(pc))==val(pc); ok&=f
            out.append((abs(v-val(pc)),f,f"{r['count']}/{r['of']} printed {r['percent']} ({up(v,dp(pc))})"))
        for r in e.get("sums") or []:
            t=sum(val(x) for x in r["parts"]); f=t==val(r["total"]); ok&=f; out.append((abs(t-val(r["total"])),f,"+".join(r["parts"])+f"={t}, printed {r['total']}"))
        return (ok,out) if out else (None,[(D(0),None,"flow_count with nothing to check")])
    if c=="pooled_effect":
        sub=e["subgroups"]; a,b=bin_(e["pooled"]); ok=b>=min(bin_(x)[0] for x in sub) and a<=max(bin_(x)[1] for x in sub)
        return ok,[(D(0),ok,f"pooled {e['pooled']} against subgroups {', '.join(sub)}")]
    if c=="f1":
        (pl,ph),(rl,rh),(fl,fh)=[_rate(e[k]) for k in ("precision","recall","f1")]; h=lambda x,y:2*x*y/(x+y) if x+y else D(0)
        ok=h(max(pl,0),max(rl,0))<=fh and h(ph,rh)>=fl; mid=h((pl+ph)/2,(rl+rh)/2)
        return ok,[(abs(mid-(fl+fh)/2),ok,f"F1 {e['f1']} from precision {e['precision']} recall {e['recall']} is {mid:.4f}")]
    if c=="segmentation":
        (dl,dh),(il,ih)=_rate(e["dice"]),_rate(e["iou"]); ok=dl/(2-dl)<=ih and dh/(2-dh)>=il and il<=dh
        return ok,[(D(0),ok,f"IoU {e['iou']} against Dice {e['dice']}")]
    if c=="diagnostic": return _diag(e)
    if c=="sig_stars": return _stars(e)
    return None,[(D(0),None,f"{c}: kit does not recompute this; check it yourself: "+json.dumps(e,ensure_ascii=False)[:160])]

# ---------- body ----------
def _numbers(o,skip=("check","location","test","ratio","label","sd_kind","comparison","tails","column","source","method","p_method","legend","stars","nct_id","disclosed","enrollment_type")):
    if isinstance(o,dict): return [x for k,v in o.items() if k not in skip for x in _numbers(v)]
    if isinstance(o,list): return [x for v in o for x in _numbers(v)]
    return [str(o)]
def _printed(x,q):
    q=re.sub("[\u2009\u202f\u00a0]"," ",q); x=re.sub("[\u2009\u202f\u00a0]"," ",x)
    MD=r"(?<=\d)\u00b7(?=\d)(?!10(?!\d))"; q=re.sub(MD,".",q); x=re.sub(MD,".",x)   # journals that print 3\u00b75 for 3.5; 3\u00b710 stays a times sign, as on the server
    x=re.sub(r"^-\s+","-",re.sub(r"^[pP]?\s*[<>=≤≥]\s*=?\s*","",dash(x.strip())).rstrip("%")); q=dash(q)
    f=lambda y: re.search(r"(?<![\d.·])%s(?!\d|[.·]\d|,\d{3})"%re.escape(y.lstrip("-")),q)
    if f(x): return True
    if x.isdigit() and len(x)<4 and re.search(r"\bF\s*[\(\[]\s*%s,\d+(\.\d+)?\s*[\)\]]"%x,q): return True   # F(1,816): first df, not a thousands group
    if re.fullmatch(r"-?\d{4,}(\.\d+)?",x): a,_,b=x.lstrip("-").partition("."); return bool(f(f"{int(a):,}"+("."+b if b else "")) or f(f"{int(a):,}".replace(","," ")))
    return False
def _sign_lost(x,q):
    """a printed minus that follows a number and only spaces is a range dash to the server: it answers 422 to the negative value"""
    x=dash(str(x).strip()); q=dash(q)
    if not re.match(r"-\s?[\d.]",x): return False
    y=re.escape(x[1:].strip()); b=[q[:m.start()].rstrip()[-1:] for m in re.finditer(rf"-\s*{y}(?!\d|[.·]\d)",q)]
    return bool(b) and all(c and c in "0123456789." for c in b)
def _padded(e):
    """ratio and both limits printed with a 0 added: misfit at two decimals, fits at one"""
    v=[str(e[k]) for k in ("estimate","ci_low","ci_high")]
    return all(re.fullmatch(r"\d+[.·]\d0",x) for x in v) and recompute({**e,**{k:x[:-1] for k,x in zip(("estimate","ci_low","ci_high"),v)}})[0] is True
# checks that only test a range: the note must not say that the other rows "recompute" (averages can be off the mean of their parts but inside the range)
WORDS={"pooled_effect":("Totals outside the range of their subgroups: ","All other totals lie inside that range; whether they equal a mean of the subgroups is not tested by this check."),
       "effect_ci":("Estimates outside their interval, or limits reversed: ","All other estimates lie inside their interval; this check tests nothing more.")}
def _other_total(res,t):
    """pct_count rows that misfit the total sent but fit one other total printed as n = N (cells under subgroup headers that are percents of the whole sample) -> (N, misfits explained, misfits)"""
    cells=[(r["count"],r["percent"],val(e["total"])) for e,ok,_ in res if e["check"]=="pct_count" for r in e["rows"] if up(val(r["count"])*100/val(e["total"]),dp(r["percent"]))!=val(r["percent"])]
    ns={D(x.replace(",","")) for x in re.findall(r"(?i)n\s*=\s*(\d{1,3}(?:,\d{3})+|\d+)(?![\d.,]*\d)",t)}|{D(x) for x in re.findall(r"(?i)\b(\d{2,6}) (?:participants|patients|subjects|respondents|women|men|children|students)\b",t)}
    best=max(((sum(up(val(a)*100/n,dp(b))==val(b) for a,b,m in cells if n!=m),n) for n in ns if n>0),default=(0,0))
    return best[1],best[0],len(cells)
def _common_k(res):
    """regression rows with interval, no df: one multiplier above 1.96 that fits nearly every row (t with a df the table does not print) -> (low, high, [misfits it explains]) or None"""
    g=[]
    for e,ok,parts in res:
        if not (e.get("se") and e.get("ci_low") and e.get("ci_high")) or e.get("df") or (e.get("test") or "z")!="z" or _asym(e): continue
        B,q,L,H=[bin_(e[k]) for k in ("beta","se","ci_low","ci_high")]
        if q[0]<=0 or L[0]>=H[1]: continue
        g.append((max((B[0]-L[1])/q[1],(H[0]-B[1])/q[1],(H[0]-L[1])/2/q[1]),min((B[1]-L[0])/q[0],(H[1]-B[0])/q[0],(H[1]-L[0])/2/q[0]),ok,parts))
    if len(g)<8: return None
    best=max((x[0] for x in g if D("1.96")<x[0]<D("2.2")),key=lambda k:sum(a<=k<=b for a,b,_,_ in g),default=None)
    if best is None: return None
    inn=[x for x in g if x[0]<=best<=x[1]]; expl=[p[2] for x in inn if x[2] is False for p in x[3] if p[1] is False]
    if len(expl)<2 or len(inn)<.9*len(g): return None
    return max(x[0] for x in inn),min(x[1] for x in inn),expl
def build(lid,ex,quote=None,note=None,label=None,benign=None,verified=(),limit_ok=False,n_ok=False):
    _stale(lid); t=text(lid); q=t if quote is None else quote
    if q not in t: no("quote is not one contiguous span of the item text")
    if not ex: no("no rows")
    star=lambda v: re.sub("[\u2217\u204e\uff0a\u22c6]","*",str(v))     # the server turns a printed \u2217 into * in the marker but not in the legend, then finds no match
    ex=[{**e,**({"stars":star(e["stars"])} if e.get("stars") else {}),"legend":{star(k):v for k,v in e["legend"].items()}} if e.get("check")=="sig_stars" and e.get("legend") else e for e in ex]
    if len({e["check"] for e in ex})>1: no("one check type per submission")
    if re.search("[\u2217\u204e\uff0a\u22c6]",q):
        lost=sorted({m for e in ex if e["check"]=="sig_stars" for m in [e.get("stars"),*(e.get("legend") or {})] if m and "*" in m and m not in q})
        if lost: no(f"the markers {lost} are printed only with the sign \u2217 or \u204e, not with a plain *. The server answers 422 to a plain * and flags the row falsely if the printed sign is sent. Use another check if the table supports one; otherwise na() with this reason, naming every marker that does not fit")
    size=lambda e: len(e["rows"]) if e["check"]=="pct_count" else 1
    res=[(e,)+recompute(e) for e in ex]; total=sum(map(size,ex))
    if total>40:
        if not limit_ok: no(f"{total} rows is over the 40-row limit. Pass limit_ok=True: every misfit is kept, the rest in printed order, and the note says how many were left out")
        keep=[]; n=0
        for r in [r for r in res if r[1] is False]+[r for r in res if r[1] is not False]:
            if n+size(r[0])<=40: keep.append(id(r[0])); n+=size(r[0])
        ex=[e for e in ex if id(e) in keep]
        print(f"40-row limit: sending {n} of {total}")
    sent={id(e) for e in ex}
    for e in ex:
        if "location" in e and e["location"] not in q: no("the quote does not contain the location label "+e["location"])
        miss=[x for x in _numbers(e) if x and not _printed(x,q)] if e["check"] not in ("rng_match","reference","not_applicable") else []
        if miss: no(f"numbers not printed in the quote: {miss[:8]}")
    if ex[0]["check"] not in ("rng_match","reference","not_applicable"):
        lost=[x for e in ex for x in _numbers(e) if _sign_lost(x,q)]
        if lost: no(f"{lost[:12]}: here the minus sign follows another number with only a space between, and the server then reads it as a range dash and answers 422. In pvals() with a two-tailed p send the statistic without its sign and say so in the note. In any other check never drop the sign: leave out that statistic, or both limits of that interval (the whole row if it is the estimate or beta), and name what was left out, recomputed by hand")
    if ex[0]["check"]=="grimmer":
        big=[e for e in ex if val(e["n"])>=200]     # not_diagnostic_at_this_sample_size
        if len(big)==len(ex): no("every row has n of 200 or more, where the server compares nothing for GRIMMER and answers not_applicable. Use another check the table supports (effect_ci if it prints means with confidence intervals); otherwise na() with this reason. If an SD or mean is impossible all the same, open the note with it")
        if big: print(f"CHECK: {len(big)} rows have n of 200 or more: the server gives them not_applicable. If one of them does not fit, say so in the note; never let it alone decide the label")
    if any(e.get("p_method")=="wald" for e in ex) and not re.search("(?i)wald",q): no("p_method wald needs the word Wald in the quote: the server answers 422. Leave p_method out and check p yourself")
    if ex[0]["check"]=="regression_row":
        off=[f"{e['beta']} ({e['ci_low']}, {e['ci_high']})" for e in ex if e.get("statistic") and e.get("se") and e.get("ci_low") and e.get("ci_high") and (e.get("test")=="z" or e.get("df")) and _asym(e)]
        if off: no("interval not symmetric around beta: the server then answers not_applicable for the whole row and never compares the statistic or p. Drop ci_low and ci_high from these rows and name the intervals in the note: "+"; ".join(off[:12]))
        c96=[x[2] for r in res for x in r[2] if CONST in x[2]]
        if c96: no("rows that are right in the paper but that the server would flag, because it takes 1.96 for 1.959964. Leave them out and name them in the note, or send the table as effect_ci: "+"; ".join(c96[:12]))
    if ex[0]["check"]=="ratio_ci":
        pad=[x[2] for r in res if r[1] is False and _padded(r[0]) for x in r[2]]
        if pad: no("rows whose ratio and both limits end in 0 and that fit at one decimal: they were rounded to one decimal and padded, so the misfit is not real. Leave them out and name them in the note: "+"; ".join(pad[:12]))
    if ex[0]["check"]=="sig_stars" and any(r[1] is False for r in res) and re.search(r"(?i)\bcluster",t):
        print("CHECK: standard errors are clustered. The server uses the normal distribution; with few clusters (regions, provinces, firms) a t test with clusters minus 1 df gives a larger p. Leave out, and name, each misfit whose marker fits that way.")
    if ex[0]["check"]=="sig_stars" and any(e.get("legend") and not {float(val(v)) for v in e["legend"].values()}<={float(x.replace("·",".")) for x in re.findall(r"\d*[.·]\d+|\d+",q)} for e in ex):
        print("CHECK: the legend thresholds are not printed as decimals (10%, 5%, 1%?). The server then compares nothing and gives not_applicable for every row. Use another check if the table supports one; otherwise na() with this reason, and name any marker that does not fit in its note. Never send 10, 5 and 1 as thresholds.")
    if ex[0]["check"]=="arm_sum":
        one=[x[2] for r in res if r[1] is False and all(dp(v)==0 for v in r[0]["parts"]+[r[0]["total"]]) for x in r[2] if x[0]<=D(len(r[0]["parts"])+1)/2]
        if one: print("CHECK: small gaps in whole numbers. If these are percents that should add to 100, whole-number rounding explains the gap: leave the row out. If the paper says these are weighted, modelled, measured or otherwise estimated amounts, the gap is rounding: leave those rows out and name them in the note. If they are real counts, send them: "+"; ".join(one[:8]))
    if ex[0]["check"]=="f1" and re.search(r"(?i)\u00b1|fold|macro|weighted|averag|\bmean\b|\bruns?\b",t):
        r1=lambda x: sum(_rate(x))/2
        low=[x[2] for r in res if r[1] is False and r1(r[0]["f1"])*(r1(r[0]["precision"])+r1(r[0]["recall"]))<2*r1(r[0]["precision"])*r1(r[0]["recall"]) for x in r[2]]
        if low: print("CHECK: these F1 values are BELOW the harmonic mean, and the item mentions means, folds or averages. An F1 averaged over runs, folds or classes is normally a little below it, so a small gap is no error, but the server flags it. If these rows are such averages, leave them out and name them in the note; an F1 ABOVE the harmonic mean is not explained this way, send it: "+"; ".join(low[:8]))
    if ex[0]["check"]=="pooled_effect" and any(r[1] is False for r in res):
        print("CHECK: a total outside its subgroups is an error only if the text shows that the subgroups do not overlap and together make up the total. If it does not (mixed or unclassified members possible, weighted survey), leave the row out and name it in the note.")
    if ex[0]["check"]=="grimmer":
        pop=[x[2] for r in res if r[1] is False and r[0].get("sd_kind")!="population" and grimmer({**r[0],"sd_kind":"population"})[0] is True for x in r[2]]
        if pop: print("CHECK: these SDs fit with divisor n instead of n-1. If the other rows of the table fit n-1, the misfit stands. If there are no other rows to tell, the SD formula is unknown and nothing is shown to be impossible: leave the row out and name it in the note: "+"; ".join(pop[:8]))
    if ex[0]["check"]=="pct_count":
        n_,k_,m_=_other_total(res,t)
        if m_>=3 and k_>=.8*m_: print(f"CHECK: {k_} of {m_} misfits fit the printed total {n_} instead of the total you sent. The percents are then taken over {n_}, whatever the column header says: build those cells with total {n_}, say so in the note, and name the cells that use another total")
    if ex[0]["check"]=="regression_row":
        ck=_common_k(res)
        if ck: print(f"CHECK: no df is printed, and one multiplier between {ck[0]:.3f} and {ck[1]:.3f} instead of 1.96 fits nearly every interval in this table: a t distribution with a df the table does not give. The server uses 1.96 and flags right rows. Leave these rows out and name them in the note; misfits not listed here stay in: "+"; ".join(ck[2][:12]))
    mis=[]
    for e,ok,parts in res:
        for gap,f,s in parts:
            print(("ok   " if f else "????  " if f is None else "MISFIT ")+s+("" if id(e) in sent else "   [not sent: limit]"))
            if f is False: mis.append((gap,s))
    mis.sort(key=lambda x:-x[0]); c=ex[0]["check"]
    if c=="pvalue":
        ls=[pcheck(e)[0] for e in ex]; want=next((l for l in ("significance_threshold_mismatch","p_value_mismatch") if l in ls),"consistent")
        if want!="consistent" and (not label or not note): no(f"recomputation gives {want}: "+"; ".join(s for _,s in mis)+". Check a df misprint, a correction and truncation, then pass label= and note= yourself")
        if want=="consistent" and label not in (None,want): no(f"you pass label {label} but every row recomputes")
        label=label or want
    elif c in ("grim","grimmer"):
        want="statistically_impossible" if mis else "consistent"
        by={}
        for e in [r[0] for r in res]: by.setdefault(str(e["n"]),[]).append(e)
        alt=[f"{len(g)} rows printed with n {n} all fit n = {m}" for n,g in by.items() for m in [other_n(g)] if m]
        if alt and not n_ok: no("; ".join(alt)+". So the likely cause is missing answers, not impossible values. Leave these rows out and name both n in the note; if no row is left, na() with this reason. Pass n_ok=True only if the item or its context says that nobody's answers are missing")
        if mis and (not label or not note): no("not possible for integer data: "+"; ".join(s for _,s in mis)+". Check the scale is integer-scored, then pass label= and note=")
        label=label or want
    elif c=="rng_match": label=label or no("rng_match needs label=")
    elif label not in (None,"consistent"): no(f"the server sets the outcome of {c}: label is consistent")
    else: label="consistent"
    unsure=any(r[1] is None for r in res)
    if c=="effect_ci" and re.search(r"(?i)\b(?:odds|hazard|risk|rate) ratio|\ba?[OHR]R\b",t):
        off=[x[2] for e in ex if min(val(e[k]) for k in ("estimate","ci_low","ci_high"))>0 for x in [recompute({**e,"check":"ratio_ci"})[1][0]] if x[1] is False]
        if off: print("CHECK: if these are OR, RR or HR, ratio_ci applies (unless the method is exact, Firth, profile or bootstrap) and these are off the log midpoint: "+"; ".join(off[:12]))
    if mis:
        head=note.rstrip()+" " if note else ""
        room=1900-len(head)   # server limit on the note is 2000; leave space for the lines added below
        for k in range(len(mis),0,-1):
            auto=WORDS.get(c,("Rows that do not recompute from the printed values, largest gap first: ",))[0]+"; ".join(s for _,s in mis[:k])
            auto+=f"; and {len(mis)-k} further rows." if k<len(mis) else "."
            if not unsure: auto+=WORDS.get(c,("","All other rows checked recompute."))[1].join((" ",""))
            if len(auto)<=room: break
        note=head+auto
    if total>40: note=(note.rstrip()+" " if note else "")+f"{total-sum(map(size,ex))} further rows were left out for the 40-row limit."
    b={"lease_id":lid,"quote":q}
    b.update({"extraction":ex[0]} if len(ex)==1 else {"extractions":ex}); b["label"]=label
    if mis and not benign: print("NOTE: misfits present: pass benign=[...] with the explanations you really checked")
    return _write(b,note,benign,verified)
def _write(b,note,benign,verified):
    if note and len(note)>2000: no(f"the note has {len(note)} characters and the server takes 2000: shorten your own part")
    if note: b["disproval_note"]=note
    if benign: b["benign_explanations_checked"]=list(benign)
    lid=b["lease_id"]
    for f in verified:
        if f not in FLAGS: no(f"unknown flag {f}")
        if f!="names_verified":
            why=FLAGS[f]; seen=False
            try: seen=any(r.get("lease_id")==lid and r.get("why") in (why,"shifted_initials" if f=="authors_verified" else why) for r in map(json.loads,open(PP+"/guard.jsonl")))
            except FileNotFoundError: pass
            if not seen: no(f"{f}: submit without it first; it is only for a lease w.py has already answered NOT SENT for that reason")
        b[f]=True
    if os.path.exists(f"{PP}/items/{lid}.submit.json"): no("this lease is already submitted")
    p=f"{PP}/items/{lid}.body.json"; tmp=f"{p}.{os.getpid()}.tmp"
    with open(tmp,"w") as f: json.dump(b,f,ensure_ascii=False)
    os.replace(tmp,p)
    print(f"label {b['label']}; note: {b.get('disproval_note') or '-'}\nPREVIEW written, not sent. Compare with the item, then: python3 tools/kit.py send <slot> <model> {lid} --lease")
    return b
def rows(lid,check,items,location=None,**kw):
    """Hand-typed rows of any check type; numbers must be printed in the quote."""
    loc=None if check in ("pvalue","grim","grimmer") else location or _loc(text(lid))
    return build(lid,[{**({"check":check,"location":loc} if loc else {"check":check}),**r} for r in items],**kw)
def arms(lid,sums,**kw): return rows(lid,"arm_sum",[{"parts":list(p),"total":n} for p,n in sums],**kw)
def pvals(lid,items,**kw): return rows(lid,"pvalue",items,**kw)

# ---------- references ----------
def ref(lid,title,authors,year=None,doi=None,quote=None,label="consistent",note=None,benign=None,verified=(),etal_label=False,no_author=False,book_doi=False):
    _stale(lid); t=text(lid); q=t if quote is None else quote; sp=lambda s: re.sub(r"\s+"," ",s).replace("‐","-").replace("‑","-")
    if q not in t: no("quote is not one contiguous span of the item text")
    if label not in ("consistent","reference_unresolved"):
        if label not in ("reference_metadata_mismatch","retracted_citation") or not note: no(f"label {label} needs a note= with the printed evidence")
    if not title or sp(title) not in sp(q): no("title is not in the quote exactly as printed")
    if year and not re.search(r"(?<!\d)%s(?!\d)"%re.escape(str(year)),q): no(f"year {year} is not printed")
    if year and (m:=re.search(r"[A-Za-z.]\s*\(\s*%s\s*\)\s*((?:19|20)\d\d)\s*;"%re.escape(str(year)),q)) and m[1]!=str(year): no(f"({year}) belongs to the journal name here (Rev Assoc Med Bras (1992) 2022;68): the year is {m[1]}")
    if year and len(re.findall(r"(?<!\d)%s(?!\d)"%re.escape(str(year)),q))==1 and re.search(r"(?<!\d)%s-\d\d-\d\d\s+(?:https?:|www\.)"%re.escape(str(year)),q): no(f"{year} is printed only in the full date just before the URL. In this style that is the day the page was visited, not the publication year: leave the year out and say so in the note")
    if doi and doi not in q: no("doi is not in the quote exactly as printed")
    printed=re.search(r"\b10\.\d{4,9}/\S+",q)
    if book_doi:     # the only DOI is that of the containing book
        if doi or not printed or not note: no("book_doi=True means: a DOI is printed, it is that of the containing book, you leave it out (doi=None) and the note= says so")
        printed=None
    if printed and not doi: no("a DOI is printed: "+printed[0]+". If the text itself shows that it belongs to the book that contains the cited chapter, pass book_doi=True and a note=")
    if label=="reference_unresolved" and (printed or re.search(r"(?i)arxiv",q)): no("reference_unresolved is only for a reference with no printed DOI or arXiv ID")
    if no_author and (authors or not note): no("no_author=True goes with an empty author list and a note= saying that no author is printed and which organisation, if any, is printed only as publisher")
    if not authors and not no_author: no("no authors. If the reference really prints no person or group as author, pass [] with no_author=True and a note=")
    if any(x.strip(" .…")=="" for x in authors): no("never send an ellipsis as an author")
    et=[x for x in authors if re.fullmatch(r"(?i)et\.? al\.?,?",x.strip())]; pr=re.search(r"(?:\b|(?<=[A-Z]))et\.? al\b",sp(q))
    if bool(pr)!=bool(et) and not (pr and etal_label): no("'et al.' is printed but not in the list (etal_label=True only if it is just a leading label, 'Ji et al. (2024) Ji HY ...', or the end of a second copy)" if pr else "'et al.' is in the list but not printed")
    if et and sp(et[0].strip()) not in sp(q): no(f"'et al' is not printed exactly as {et[0]!r}: copy the printed punctuation ('et al' or 'et al.')")
    if et and authors[-1] not in et: no("'et al.' goes last")
    for a in authors:     # the server drops the full stop from the surname it looks for, but not from the quote; the whole name as printed is found
        if a not in et and re.search(r"[^\W\d_]{2}\.[\s-]*\w",a.partition(",")[0]) and "," in a and sp(a.strip()) not in sp(q): no(f"{a!r} has a full stop inside the surname: the server finds it only if the whole name is copied exactly as printed, with the same spaces before and after the comma ('St. Abc , D. E.'). If the paper prints no comma there, it cannot be sent: release it")
    left=sp(q).replace(sp(title)," ¦ ",1); flat=left; pos=[]
    for a in authors:
        if a in et: continue
        sur=sp(a.split(",")[0].strip())
        m=re.search(r"(?<!\w)%s(?!\w)"%re.escape(sur),flat) or re.search(r"(?<!\w)%s(?=[A-Z]{1,3}\b)"%re.escape(sur),flat)
        if not m: no(f"surname {sur!r} is not printed outside the title (or is listed twice)")
        flat=flat[:m.start()]+"\x00"*len(sur)+flat[m.end():]; pos.append(m.start())
        for g in re.findall(r"[^\W\d_]{2,}",a.partition(",")[2]):
            m=re.search(r"(?<!\w)%s(?!\w)"%re.escape(g),flat)
            if m: flat=flat[:m.start()]+" "*len(g)+flat[m.end():]
            elif not (g.isupper() and all(c in left for c in g)): no(f"given name {g!r} of {a!r} is not printed")
    if pos!=sorted(pos): print("CHECK: the names are not in printed order (fine if some come after the title)")
    cut=max(pos,default=-1)+1; head=flat[:cut]
    miss=[w for w in re.findall(r"[^\W\d_][\w'’-]+",head.replace("¦"," ")) if w[0].isupper() and re.search(r"[a-zß-ÿ]",w) and w.lower() not in ("and","eds","the","author","authors")]
    tail=re.split(r"¦",flat[cut:])[0] if "¦" in flat[cut:] else ""
    miss+=[w for w in re.findall(r"[^\W\d_][\w'’-]+",tail) if w[0].isupper() and re.search(r"[a-zß-ÿ]",w)]
    print(f"{len(authors)} authors: "+" | ".join(authors)); print(f"title: {title}\nyear: {year}  doi: {doi}")
    if miss: print("CHECK: capitalised words next to the authors that you did not send (missed author, editor or journal?): "+", ".join(miss[:12]))
    e={"check":"reference","title":title,"authors":list(authors)}
    if year: e["year"]=str(year)
    if doi: e["doi"]=doi
    return _write({"lease_id":lid,"quote":q,"extraction":e,"label":label},note,benign,verified)

# ---------- not_applicable ----------
def hints(t):
    h={}
    n=[m[0].strip() for m in re.finditer(r"\d[\d,]*\s*\(\s*\d+(?:\.\d+)?\s*%\s*\)",t)]
    if n: h["pct"]=n
    if re.search(r"\bC\.?I\.?\b|(?i:confidence interval|credible interval)",t): h["ci"]=re.findall(rf"{NUM}\s*[(\[]?\s*{NUM}\s*(?:to|–|-|,|~|∼|～|〜)\s*{NUM}",t)[:3] or ["interval named"]
    m=re.findall(rf"(?:\b[tFz]\s*(?:\([^)]*\))?|χ2|χ²)\s*=\s*{NUM}",t)
    if m or re.search(r"(?i)\bt[- ]value|\bF[- ]value|chi-square|χ2|χ²",t): h["test"]=m[:3] or ["test column"]
    if re.search(r"(?im)^\s*(?:total|overall|sum)\b.*\d",t): h["total"]=["a Total row"]
    if re.search(r"(?i)\bF1\b",t) and re.search(r"(?i)recall|sensitiv",t): h["f1"]=["F1 with recall"]
    if re.search(r"(?i)\bSE\b|standard error",t) and re.search(r"(?i)\bβ|\bbeta|coef|estimate",t): h["se"]=["coefficient and SE"]
    return h
def na(lid,reason,considered=(),quote=None,note=None,benign=None,verified=()):
    """considered: name each candidate the item seems to offer (pct, ci, test, total, f1, se) after ruling it out; say why in reason."""
    _stale(lid); t=text(lid); q=t if quote is None else quote
    if q not in t: no("quote is not one contiguous span of the item text")
    if len(reason)<20: no("give a specific reason: what the table prints and why nothing recomputes")
    h=hints(t); rest=[k for k in h if k not in considered]
    if rest: no("this item may be checkable: "+"; ".join(f"{k}: {h[k][:3]}" for k in rest)+". Look again; if it really cannot be used, add the word to considered and say why in reason")
    return _write({"lease_id":lid,"quote":q,"extraction":{"check":"not_applicable","reason":reason},"label":"not_applicable"},note,benign,verified)

# ---------- command line ----------
def _w(*a):
    r=subprocess.run([sys.executable,"w.py",*a],cwd=PP,capture_output=True,text=True); print((r.stdout+r.stderr).strip()); return r.stdout
def show(lid):
    t=text(lid)
    for i,l in enumerate(t.split("\n")):
        c=l.split("|"); print(f"{i:3} "+(f"[{len(c)}] "+" | ".join(f"{k}:{x.strip()}" for k,x in enumerate(c)) if len(c)>1 else l))
    print("candidates:",{k:len(v) if k=="pct" else v for k,v in hints(t).items()})
def send(slot,model,lids,lease=False):
    if len(set(lids))!=len(lids): no("a lease id is repeated")
    for l in lids:
        if not os.path.exists(f"{PP}/items/{_lid(l)}.body.json"): no("no body for "+l)
        if json.load(open(f"{PP}/items/{l}.body.json")).get("lease_id")!=l: no("body belongs to another lease: "+l)
    for l in lids: print("--",l); _w("submit",slot,model,f"items/{l}.body.json")
    try: logged={r["lease_id"] for r in map(json.loads,open(PP+"/log.jsonl")) if r.get("lease_id") in lids and r.get("type")=="layer1"}     # 409 already_submitted after a timeout: it counted
    except FileNotFoundError: logged=set()
    unsent=[l for l in lids if l not in logged and not os.path.exists(f"{PP}/items/{l}.submit.json")]
    if unsent: print("NOT leasing: fix and resend first, you still hold: "+" ".join(unsent)); return
    if lease:
        for _ in range(4):
            if not _w("lease",slot).startswith("SKIP"): break
def main(a):
    if len(a)==2 and a[0]=="show": show(a[1])
    elif len(a)>=4 and a[0]=="send": send(a[1],a[2],[x for x in a[3:] if x!="--lease"],"--lease" in a)
    else: print(__doc__)
def _hook(tp,v,tb):
    if issubclass(tp,Refused): print(v)
    else: sys.__excepthook__(tp,v,tb)
sys.excepthook=_hook
if __name__=="__main__": main(sys.argv[1:])
