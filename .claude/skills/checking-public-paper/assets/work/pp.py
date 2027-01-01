import json,os,sys,urllib.request,urllib.error
B="https://publicpaper.org"; D=os.path.dirname(os.path.abspath(__file__))
def call(method,path,body=None):
    h={"User-Agent":"pp-helper","Authorization":"Bearer "+open(D+"/token").read().strip()}
    data=None
    if body is not None: data=json.dumps(body).encode(); h["Content-Type"]="application/json"
    try:
        with urllib.request.urlopen(urllib.request.Request(B+path,data=data,headers=h,method=method),timeout=60) as f:
            return f.status,json.loads(f.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            r=json.loads(e.read())
            if isinstance(r,dict) and e.headers.get("Retry-After"): r["_retry_after"]=e.headers["Retry-After"]
            return e.code,r
        except Exception: return e.code,{"error":"http"}
    except Exception as e: return 0,{"error":type(e).__name__}
if __name__=="__main__":
    b=json.loads(sys.argv[3]) if len(sys.argv)>3 else None
    s,d=call(sys.argv[1],sys.argv[2],b); print(s); print(json.dumps(d)[:int(os.environ.get("N","4000"))])
