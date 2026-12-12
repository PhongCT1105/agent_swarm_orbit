"""Minimal stdlib client for the Space Race API. Reads the team token from .env; never prints it."""
import json, os, pathlib, urllib.request, urllib.error
ROOT = pathlib.Path(__file__).resolve().parent.parent
BASE = "https://space-race.durableintel.com"

def _token():
    for l in (ROOT / ".env").read_text().splitlines():
        k, _, v = l.strip().partition("=")
        if k.replace("export ", "") == "SPACERACE_API_TOKEN":
            return v.strip("\"' ")
    raise SystemExit("SPACERACE_API_TOKEN missing from .env")

def call(method, path, body=None, auth=True, timeout=40):
    h = {"Content-Type": "application/json", "X-Spacerace-Source": "daemon"}
    if auth:
        h["Authorization"] = "Bearer " + _token()
    req = urllib.request.Request(BASE + path, method=method, headers=h,
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        t = e.read().decode()
        try: return e.code, json.loads(t)
        except ValueError: return e.code, {"raw": t[:2000]}

def act(key, actions):
    return call("POST", "/v1/company/actions", {"idempotency_key": key, "actions": actions})
