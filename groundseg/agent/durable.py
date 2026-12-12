"""Durable Intelligence (Nenya's cloud) integration.

- ``durable_anthropic_client()``: an Anthropic client whose calls go through the team's Durable
  Intelligence wire proxy, so rules, commitments and traces hold across restarts. Our Anthropic key
  rides along (BYOK); the workload key and project come from .env (DURABLE_*, DI_PROJECT_ID).
- ``DurableGate``: every action batch is checked by Durable Intelligence's non-bypassable
  ``POST /actions/check`` against the project's rules before our own safety layer and gate.
Keys are read from the environment and never logged.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any, List, Optional

import urllib.error
import urllib.request

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]


def load_env(path: Path = ROOT / ".env") -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def configured() -> bool:
    load_env()
    return all(os.environ.get(k) for k in ("DURABLE_API_URL", "DURABLE_API_KEY", "DI_PROJECT_ID"))


def _headers(undertaking: Optional[str] = None) -> dict:
    h = {"Authorization": "Bearer " + os.environ["DURABLE_API_KEY"], "DI-Project": os.environ["DI_PROJECT_ID"]}
    if undertaking:
        h["DI-Undertaking"] = undertaking
    return h


def durable_anthropic_client(undertaking: Optional[str] = None):
    """Anthropic client routed through the DI proxy (SDK path /v1/messages -> proxy /messages)."""
    import anthropic
    load_env()
    proxy = os.environ.get("DURABLE_PROXY_URL") or os.environ["DURABLE_API_URL"].rstrip("/") + "/v1/proxy/anthropic"

    def rewrite(request) -> None:
        path = request.url.path
        if "/proxy/anthropic/v1/" in path:
            request.url = request.url.copy_with(path=path.replace("/proxy/anthropic/v1/", "/proxy/anthropic/"))

    http = anthropic.DefaultHttpxClient(event_hooks={"request": [rewrite]})
    return anthropic.Anthropic(base_url=proxy, default_headers=_headers(undertaking), http_client=http)


class DurableGate:
    """Checks each action against Durable Intelligence rules; returns block reasons (empty = allowed)."""

    def __init__(self, undertaking: str, fail_closed: bool = False):
        load_env()
        self.undertaking = undertaking
        self.fail_closed = fail_closed
        self.url = os.environ["DURABLE_API_URL"].rstrip("/") + "/v1/actions/check"

    def check(self, actions: List[dict], who: str, tick: Optional[int], extra: Optional[dict] = None) -> List[str]:
        reasons: List[str] = []
        for i, a in enumerate(actions):
            body = {"undertaking_id": self.undertaking, "action_name": str(a.get("kind")),
                    "target_system": "space_race", "payload": dict(a, **(extra or {})),
                    "idempotency_key": hashlib.sha256(json.dumps([who, tick, i, a], sort_keys=True,
                                                                 default=str).encode()).hexdigest()[:40],
                    "issuer_class": "assistant_commitment", "metadata": {"agent": who, "tick": tick}}
            try:
                req = urllib.request.Request(self.url, data=json.dumps(body, default=str).encode(), method="POST",
                                             headers=dict(_headers(self.undertaking), **{"Content-Type": "application/json"}))
                try:
                    with urllib.request.urlopen(req, timeout=15) as resp:
                        status, raw = resp.status, resp.read()
                except urllib.error.HTTPError as he:
                    status, raw = he.code, he.read()
                out = json.loads(raw) if raw else {}
            except Exception as e:  # network trouble: our own gate still runs
                log.warning("durable action check unavailable: %s", type(e).__name__)
                if self.fail_closed:
                    reasons.append(f"durable check unavailable for {a.get('kind')}")
                continue
            decision = str(out.get("decision") or out.get("verdict") or out.get("outcome") or "").lower()
            if status >= 400 or decision in ("deny", "denied", "block", "blocked", "hold", "held", "reject"):
                why = out.get("reason") or out.get("reasons") or out.get("message") or out.get("error") or decision
                reasons.append(f"durable rule ({decision or status}) on {a.get('kind')}: {str(why)[:200]}")
        return reasons
