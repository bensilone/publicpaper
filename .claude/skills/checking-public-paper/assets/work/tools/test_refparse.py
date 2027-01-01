"""Scores refparse against past references the server called consistent. python3 tools/test_refparse.py dev|held [-v]"""
import collections,contextlib,glob,io,json,os,re,sys,unicodedata,zlib
H=os.path.dirname(os.path.abspath(__file__)); PP=os.path.dirname(H); sys.path.insert(0,H)
import refparse,kit
def norm(s): return re.sub(r"[^a-z0-9]","",unicodedata.normalize("NFKD",str(s)).lower())
def key(a):   # surname + first initial, as the server compares
    if re.match(r"(?i)et\.? al",a): return "etal"
    if "," in a: s,g=a.split(",",1)
    else: s,_,g=a.rpartition(" ")
    return norm(s)+norm(g)[:1]
part=sys.argv[1]; n=collections.Counter(); wrong=[]; why=collections.Counter()
for f in sorted(glob.glob(PP+"/items/*.submit.json")):
    l=os.path.basename(f)[:-12]
    if (zlib.crc32(l.encode())%2==0)!=(part=="dev"): continue
    try:
        s=json.load(open(f)); e=s["request"].get("extraction") or {}
        if e.get("check")!="reference": continue
        t=json.load(open(f"{PP}/items/{l}.lease.json"))["item"]["text"]
    except (OSError,ValueError,KeyError): continue
    n["references"]+=1; out=s["response"].get("outcome")
    r,w=refparse.parse(t)
    if not r: why[w]+=1; continue
    o=io.StringIO(); T=kit._write
    try:
        kit._write=lambda b,*a,**k: b
        with contextlib.redirect_stdout(o): kit.ref(l,r["title"],r["authors"],r["year"],r["doi"])
    except kit.Refused as x: why["kit refused"]+=1; continue
    finally: kit._write=T
    if "CHECK: cap" in o.getvalue(): why["kit: unsent names"]+=1; continue
    n["parsed"]+=1
    if out!="consistent": n["parsed, server said "+str(out)]+=1; continue
    d=[]
    if norm(r["title"])!=norm(e.get("title")): d.append("title")
    if [key(a) for a in r["authors"]]!=[key(a) for a in e.get("authors") or []]: d.append("authors")
    if str(r["year"])!=str(e.get("year")).strip(): d.append("year")
    if r["doi"].lower()!=str(e.get("doi")).lower(): d.append("doi")
    n["compared"]+=1
    if d: wrong.append((t,r,e,d))
    else: n["exact match"]+=1
print(dict(n)); print("refused:",why.most_common())
print("differences",len(wrong),collections.Counter(x for w in wrong for x in w[3]))
if "-v" in sys.argv:
    for t,r,e,d in wrong[:25]:
        print("--",d,t[:260])
        for k in d: print("   got ",r[k],"\n   past",e.get(k))
