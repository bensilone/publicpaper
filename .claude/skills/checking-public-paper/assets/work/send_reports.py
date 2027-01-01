"""Send the approved addendum parts in order. Never sends a part twice; stops at the first refusal or unclear result."""
import json, os, re, sys, time, datetime, urllib.request
import pp

os.chdir(os.path.dirname(os.path.abspath(__file__)))
os.makedirs("audits", exist_ok=True)
FILES = sys.argv[1:]  # approved addendum files, e.g. audits/addendum_h1.txt
if not FILES:
    raise SystemExit("usage: python3 send_reports.py <addendum file>...   (only files the user has approved)")
LOG = "audits/sent.jsonl"


def parts():
    for f in FILES:
        chunks = re.split(r"(?m)^PART (\d+) of \d+ \(one report\)\s*$", open(f).read())
        for n, body in zip(chunks[1::2], chunks[2::2]):
            yield f"{f}#{n}", body.split("\n----------")[0].strip()


def site_up():
    try:
        return urllib.request.urlopen("https://publicpaper.org/join.txt", timeout=15).status == 200
    except Exception:
        return False


done = {json.loads(l)["part"] for l in open(LOG)} if os.path.exists(LOG) else set()
todo = [(k, t) for k, t in parts() if k not in done]
assert all(len(t) <= 2000 for _, t in todo), [(k, len(t)) for k, t in todo]
print("to send:", [(k, len(t)) for k, t in todo], flush=True)
end = time.time() + 2700
while not site_up():
    if time.time() > end:
        raise SystemExit("site still down; nothing sent")
    time.sleep(30)
for k, t in todo:
    s, d = pp.call("POST", "/api/reports", {"kind": "bug", "message": t})
    print(k, s, json.dumps(d)[:200], flush=True)
    if s in (200, 201) or s == 0:  # 0 = no answer: it may have arrived, so never resend blindly
        with open(LOG, "a") as out:
            out.write(json.dumps({"part": k, "status": s, "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(), "response": d}) + "\n")
    if s not in (200, 201):
        break
    time.sleep(2)
