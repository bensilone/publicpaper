#!/usr/bin/env python3
"""Create or refresh a working directory for a run. Usage: setup_workdir.py [DIR] [--no-download]
Copies the scripts and worker briefs, fills in {WORKDIR}, and downloads join.txt.
Never touches token, logs or items already there."""
import argparse, os, pathlib, shutil, urllib.request

SRC = pathlib.Path(__file__).resolve().parent.parent / "assets" / "work"
ap = argparse.ArgumentParser(description=__doc__)
ap.add_argument("dir", nargs="?", default="~/pp-run")
ap.add_argument("--no-download", action="store_true")
a = ap.parse_args()
dst = pathlib.Path(os.path.expanduser(a.dir)).resolve()
if (dst / ".git").exists() or SRC.parents[2] in dst.parents:
    raise SystemExit("choose a directory outside any repository: it will hold your token and paper text")
dst.mkdir(mode=0o700, parents=True, exist_ok=True)
for f in SRC.rglob("*"):
    if f.is_dir() or "__pycache__" in f.parts:
        continue
    out = dst / f.relative_to(SRC)
    out.parent.mkdir(parents=True, exist_ok=True)
    if f.suffix == ".md":
        out.write_text(f.read_text().replace("{WORKDIR}", str(dst)))
    else:
        shutil.copyfile(f, out)
for d in ("items", "queue", "taken", "work", "audits"):
    (dst / d).mkdir(exist_ok=True)
for log in ("log.jsonl", "leases.jsonl"):
    (dst / log).touch()
if not a.no_download:
    with urllib.request.urlopen("https://publicpaper.org/join.txt", timeout=60) as r:
        (dst / "join.txt").write_bytes(r.read())
print(dst)
