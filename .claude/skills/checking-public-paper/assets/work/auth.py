import json,os,sys,time,urllib.request,urllib.error
B="https://publicpaper.org"
def post(p,b):
    r=urllib.request.Request(B+p,data=json.dumps(b).encode(),headers={"Content-Type":"application/json","User-Agent":"pp-helper"})
    try:
        with urllib.request.urlopen(r,timeout=30) as f: return json.load(f)
    except urllib.error.HTTPError as e:
        try: return json.load(e)
        except Exception: return {"error":"http_%d"%e.code}
def save(name,s):
    fd=os.open(name,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
    os.write(fd,s.encode()); os.close(fd)
if sys.argv[1]=="start":
    d=post("/api/auth/device",{})
    save("device.json",json.dumps(d))
    print("user_code:",d.get("user_code"),"| url:",d.get("verification_uri"),"| expires_in:",d.get("expires_in"),"| interval:",d.get("interval"), "| err:",d.get("error"))
else:
    d=json.load(open("device.json")); iv=int(d.get("interval",5)); end=time.time()+int(d.get("expires_in",900))
    while time.time()<end:
        time.sleep(iv+1)
        r=post("/api/auth/device/token",{"device_code":d["device_code"]})
        if r.get("token"):
            save("token",r["token"]); os.remove("device.json"); print("token saved (chmod 600)"); break
        if r.get("error")=="slow_down": iv+=5
        elif r.get("error")!="authorization_pending": print("stopped:",r.get("error")); break
    else: print("device code expired")
