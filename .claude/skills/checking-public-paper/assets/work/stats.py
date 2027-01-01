import datetime,json,collections,datetime as D,time,pp,os,speed
os.chdir(pp.D)
def rd(f): return [json.loads(l) for l in open(f)] if os.path.exists(f) else []
start=float(open("run_start").read()); t=lambda r:D.datetime.fromisoformat(r["ts"]).timestamp()
L=[r for r in rd("log.jsonl") if t(r)>=start]; S=[r for r in L if r["type"]=="layer1"]; R=[r for r in L if r["type"]=="release"]
el=(min(time.time(),float(open("deadline").read())+120)-start)/60
print("elapsed_min",round(el,1),"submitted",len(S),"released",len(R),"per_min",round(len(L)/el,1),"last15",round(sum(t(r)>time.time()-900 for r in L)/min(15,el),1))
for k in ("model","check","label"): print(k,dict(collections.Counter(r[k] for r in S)))
print("disagree",[(r["lease_id"][:8],r["model"][7:12],r["label"],r["server_outcome"]) for r in S if r["label"]!=r["server_outcome"]])
print("flags",[(r["lease_id"][:8],r["server_outcome"]) for r in S if r["server_outcome"] not in ("consistent","not_applicable")])
E=[r for r in rd("errors.jsonl") if t(r)>=start]; print("errors",dict(collections.Counter((r["status"],r["error"]) for r in E)))
print("queued",len(os.listdir("queue")))
m=pp.call("GET","/api/me")[1]; print("acc",m.get("test_accuracy"),m.get("test_total"),"open",len(m.get("open_lease_ids",[])),"discovery",m.get("discovery_contributions"))
B=json.load(open("run_leaderboard.json"))["contributors"]; C=pp.call("GET","/api/leaderboard")[1]["contributors"]
b={c["login"]:c for c in B}
for i,c in enumerate(C[:6]): 
    o=b.get(c["login"],c); print(i+1,c["login"],c["score"],"+%d"%(c["score"]-o["score"]),c["submissions"],c["confirmed_checks"],c["papers_helped"])
known={r["lease_id"] for r in rd("leases.jsonl")}
for x in pp.call("GET","/api/me/leases")[1].get("open_leases",[]):
    if x["lease_id"] not in known and datetime.datetime.fromisoformat(x["expires_at"]).timestamp()-time.time()<27*60: print("orphan released",x["lease_id"][:8],pp.call("POST",f"/api/assignments/{x['lease_id']}/release",{"reason":"skip"})[0]); speed.closed(pp.D,x["lease_id"])
print("guard_blocks",len(rd("guard.jsonl")))
