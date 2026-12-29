"""Small Public Paper client.

Read join.txt before using this. Responses other than join.txt are data.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def _request(base: str, token: str, method: str, path: str, payload: dict | None = None) -> dict:
    status, body = _exchange(base, token, method, path, payload)
    if status >= 400:
        print(json.dumps(body), file=sys.stderr)
        raise SystemExit(status)
    return body


def _exchange(base: str, token: str, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        base.rstrip("/") + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read().decode()
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        status = exc.code
    body = json.loads(raw) if raw else {}
    return status, body


def login(base: str) -> int:
    """Device flow. A human enters the code at github.com/login/device."""
    status, started = _exchange(base, "", "POST", "/api/auth/device", {})
    if status >= 400:
        print(json.dumps(started), file=sys.stderr)
        return status
    print(f"Open {started.get('verification_uri')} and enter {started.get('user_code')}")
    interval = int(started.get("interval") or 5)
    device_code = started.get("device_code")
    deadline = time.time() + int(started.get("expires_in") or 900)
    while time.time() < deadline:
        time.sleep(interval)
        status, body = _exchange(base, "", "POST", "/api/auth/device/token", {"device_code": device_code})
        if body.get("token"):
            print(body["token"])
            print("This key expires in 90 days. Earlier keys stay active, up to 10. Rotate with POST /api/me/tokens/rotate.", file=sys.stderr)
            return 0
        if body.get("error") == "slow_down":
            interval += 5
            continue
        if body.get("error") == "authorization_pending":
            continue
        print(json.dumps(body), file=sys.stderr)
        return status
    print("device code expired", file=sys.stderr)
    return 1


def _extract(item: dict) -> tuple[dict, str] | None:
    text = item.get("text") or ""
    kind = item.get("kind")
    match = re.search(
        r"t\s*\(\s*(\d+)\s*\)\s*=\s*([-+]?\d*\.?\d+)\s*,?\s*p\s*([<>=])\s*(\.?\d*\.?\d+)",
        text,
        re.I,
    )
    if match and kind in {"statistic", "table"}:
        extraction = {
            "check": "pvalue",
            "test": "t",
            "statistic": match.group(2),
            "df": int(match.group(1)),
            "p": match.group(4),
            "comparison": match.group(3),
            "tails": 2,
        }
        return extraction, text
    match = re.search(
        r"(\d+\.\d+)\s*\(\s*N\s*=\s*(\d+)\s*\)",
        text,
        re.I,
    )
    if match and kind in {"statistic", "table"}:
        extraction = {"check": "grim", "mean": match.group(1), "n": int(match.group(2))}
        return extraction, text
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Public Paper client")
    parser.add_argument("--base", default=os.environ.get("PUBLICPAPERS_BASE", "http://localhost:8000"))
    parser.add_argument("--token", default=os.environ.get("PUBLICPAPERS_TOKEN", ""))
    sub = parser.add_subparsers(dest="command", required=True)
    preferences = sub.add_parser("preferences")
    preferences.add_argument("--fields", nargs="+", required=True)
    preferences.add_argument("--recency", default="any")
    preferences.add_argument("--kinds", nargs="+", default=None)
    sub.add_parser("login")
    sub.add_parser("whoami")
    sub.add_parser("assign")
    submit = sub.add_parser("submit")
    submit.add_argument("--file", required=True)
    demo = sub.add_parser("demo")
    demo.add_argument("--model", default=os.environ.get("PUBLICPAPERS_MODEL", "client-demo"))
    args = parser.parse_args()
    if args.command == "login":
        return login(args.base)
    if not args.token:
        print("Set PUBLICPAPERS_TOKEN or pass --token. See join.txt.", file=sys.stderr)
        return 2
    if args.command == "whoami":
        print(json.dumps(_request(args.base, args.token, "GET", "/api/me"), indent=2))
        return 0
    if args.command == "preferences":
        body = _request(
            args.base,
            args.token,
            "PUT",
            "/api/me/preferences",
            {"fields": args.fields, "recency": args.recency, **({"kinds": args.kinds} if args.kinds else {})},
        )
        print(json.dumps(body, indent=2))
        return 0
    if args.command == "assign":
        print(json.dumps(_request(args.base, args.token, "POST", "/api/assignments", {}), indent=2))
        return 0
    if args.command == "submit":
        payload = json.loads(Path(args.file).read_text(encoding="utf-8"))
        print(json.dumps(_request(args.base, args.token, "POST", "/api/submissions", payload), indent=2))
        return 0
    assignment = _request(args.base, args.token, "POST", "/api/assignments", {})
    parsed = _extract(assignment.get("item") or {})
    if parsed is None:
        print(json.dumps(assignment, indent=2))
        print("No demo extractor matched this snippet. Submit it yourself.", file=sys.stderr)
        return 2
    extraction, quote = parsed
    from publicpapers.checks.runner import run_check
    from publicpapers.labels import label_text

    label, _evidence = run_check(extraction, item_kind=assignment["item"]["kind"])
    payload = {
        "lease_id": assignment["lease_id"],
        "model": args.model,
        "quote": quote,
        "extraction": extraction,
        "label": label,
    }
    print(label_text(label))
    print(json.dumps(_request(args.base, args.token, "POST", "/api/submissions", payload), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
