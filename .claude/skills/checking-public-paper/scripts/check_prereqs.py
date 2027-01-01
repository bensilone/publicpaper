#!/usr/bin/env python3
"""Check a working directory before a run: Python version, files, token permissions. Never reads the token."""
import argparse, json, os, stat, sys

ap = argparse.ArgumentParser(description=__doc__)
ap.add_argument("dir", nargs="?", default="~/pp-run")
ap.add_argument("--json", action="store_true")
a = ap.parse_args()
d = os.path.expanduser(a.dir)
tok = os.path.join(d, "token")
checks = [("python>=3.9", sys.version_info >= (3, 9), "install Python 3.9+")]
for f in ("w.py", "pp.py", "brief_pure.md", "join.txt"):
    checks.append((f, os.path.exists(os.path.join(d, f)), "run scripts/setup_workdir.py"))
checks.append(("token present", os.path.exists(tok), "run: python3 auth.py start, approve, then python3 auth.py poll"))
if os.path.exists(tok):
    checks.append(("token is chmod 600", stat.S_IMODE(os.stat(tok).st_mode) == 0o600, "chmod 600 token"))
ok = all(c[1] for c in checks)
if a.json:
    print(json.dumps({"ok": ok, "checks": [{"name": n, "ok": o, "remediation": "" if o else r} for n, o, r in checks]}))
else:
    for n, o, r in checks:
        print("ok  " if o else "FAIL", n, "" if o else "- " + r)
sys.exit(0 if ok else 1)
