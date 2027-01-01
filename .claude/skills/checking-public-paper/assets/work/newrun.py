#!/usr/bin/env python3
"""python3 newrun.py <minutes>: set the stop time, snapshot the board, clear STOP and the old queue."""
import json,os,sys,time,pp
D=pp.D; os.chdir(D); m=float(sys.argv[1]); t=time.time()
for f in ("STOP","PURE"):
    if os.path.exists(f): os.remove(f)
for f in os.listdir("queue"): os.remove("queue/"+f)
if os.path.isdir("open"):
    for f in os.listdir("open"): os.remove("open/"+f)   # local slot counts; the server still enforces the cap
open("run_start","w").write(str(t)); open("deadline","w").write(str(t+60*m))
json.dump(pp.call("GET","/api/leaderboard")[1],open("run_leaderboard.json","w"))
s,d=pp.call("GET","/api/me")
print("stops",time.strftime("%H:%M UTC",time.gmtime(t+60*m)),"| open",d.get("open_lease_ids"),"| accuracy",d.get("test_accuracy"),d.get("test_total"))
