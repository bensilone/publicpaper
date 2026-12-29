"""python3 tools/test_speed.py : slot counting and the text index, in a temporary directory."""
import json, os, sys, tempfile, time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import speed

D = tempfile.mkdtemp()
os.makedirs(f"{D}/items")


def lease(i, text):
    json.dump({"item": {"text": text}}, open(f"{D}/items/{i}.lease.json", "w"))


# slots
tokens = [speed.reserve(D, 0) for _ in range(speed.CAP)]
assert all(tokens) and speed.reserve(D, 0) is None, "cap not enforced"
speed.closed(D, tokens[0])
assert speed.reserve(D, 0), "freed slot not reusable"
for f in os.listdir(f"{D}/open"):
    os.remove(f"{D}/open/{f}")
for i in range(speed.CAP):
    speed.opened(D, f"old{i}", "2000-01-01T00:00:00+00:00")
assert speed.reserve(D, 0), "expired leases still hold slots"
for f in os.listdir(f"{D}/open"):
    os.remove(f"{D}/open/{f}")
for i in range(speed.CAP):
    speed.opened(D, f"new{i}", "2999-01-01T00:00:00+00:00")
t = time.time()
assert speed.reserve(D, 1) is None and 1 <= time.time() - t < 3, "wait is not bounded"

# index: built from what is on disk, then appended to
lease("a", "finished before"), lease("b", "released before"), lease("c", "new later")
open(f"{D}/items/a.submit.json", "w").write("{}")
open(f"{D}/log.jsonl", "w").write(json.dumps({"type": "release", "label": "cannot_process", "lease_id": "b"}) + "\n")
assert speed.known(D, "finished before") == (True, False)
assert speed.known(D, "released before") == (False, True)
assert speed.known(D, "new later") == (False, False)
speed.remember(D, "released", "c")
assert speed.known(D, "new later") == (False, True)
speed.remember(D, "done", "missing")
print("ok")
