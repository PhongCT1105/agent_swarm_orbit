"""Typed HTTP client for the Space Race REST plane (/docs/protocol §2-3).

Retry policy (exactly per the ICD):
  * safe to retry with backoff 0.35 -> 0.8 -> 1.6 s on 429/502/503/504/resets:
    every GET, POST /v1/company/ws-ticket, POST /v1/company/actions WITH an
    idempotency_key;
  * never retried: actions without a key, /v1/register, metered test stands.
Stdlib only (urllib + gzip) so the ground segment has no heavy dependencies.
"""
from __future__ import annotations

import gzip
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .config import Config, redact

log = logging.getLogger("groundseg.client")
BACKOFF = (0.35, 0.8, 1.6)
RETRY_STATUS = {429, 502, 503, 504}


@dataclass
class ApiError(Exception):
    status: int
    body: Any
    path: str

    def __str__(self) -> str:
        return f"HTTP {self.status} on {self.path}: {self.body}"


class SpaceRaceClient:
    def __init__(self, cfg: Config, timeout: float = 20.0):
        self.cfg = cfg
        self.timeout = timeout

    # ------------------------------------------------------------------ core
    def _request(self, method: str, path: str, body: Optional[dict] = None, params: Optional[dict] = None,
                 retry: bool = True, auth: bool = True) -> Any:
        url = self.cfg.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Accept-Encoding": "gzip", "Accept": "application/json", "X-Spacerace-Source": self.cfg.source_tag,
                   "User-Agent": "groundseg/1.0"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if auth:
            headers["Authorization"] = f"Bearer {self.cfg.token}"
        attempts = (0.0,) + (BACKOFF if retry else ())
        last: Optional[Exception] = None
        for i, delay in enumerate(attempts):
            if delay:
                time.sleep(delay)
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read()
                    if resp.headers.get("Content-Encoding") == "gzip":
                        raw = gzip.decompress(raw)
                    ctype = resp.headers.get("Content-Type", "")
                    return json.loads(raw) if "json" in ctype or raw[:1] in (b"{", b"[") else raw.decode()
            except urllib.error.HTTPError as e:
                raw = e.read()
                if e.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                try:
                    payload = json.loads(raw)
                except Exception:
                    payload = redact(raw.decode(errors="replace")[:500], self.cfg.token)
                last = ApiError(e.code, payload, path)
                if retry and e.code in RETRY_STATUS and i < len(attempts) - 1:
                    ra = e.headers.get("Retry-After")
                    if ra:
                        try:
                            time.sleep(min(5.0, float(ra)))
                        except ValueError:
                            pass
                    log.warning("retrying %s %s after HTTP %s", method, path, e.code)
                    continue
                raise last
            except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
                last = e
                if retry and i < len(attempts) - 1:
                    log.warning("retrying %s %s after transport error %s", method, path, type(e).__name__)
                    continue
                raise
        raise last  # pragma: no cover

    def get_text(self, path: str) -> str:
        """GET a plain-text/markdown page (``/docs/*``, ``/SKILL.md``).  Same retry policy as every GET."""
        url = self.cfg.base_url + path
        headers = {"Accept-Encoding": "gzip", "Accept": "text/markdown, text/plain, */*",
                   "X-Spacerace-Source": self.cfg.source_tag, "User-Agent": "groundseg/1.0"}
        attempts = (0.0,) + BACKOFF
        last: Optional[Exception] = None
        for i, delay in enumerate(attempts):
            if delay:
                time.sleep(delay)
            req = urllib.request.Request(url, method="GET", headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read()
                    if resp.headers.get("Content-Encoding") == "gzip":
                        raw = gzip.decompress(raw)
                    return raw.decode("utf-8", errors="replace")
            except urllib.error.HTTPError as e:
                body = e.read()
                if e.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                last = ApiError(e.code, redact(body.decode(errors="replace")[:500], self.cfg.token), path)
                if e.code in RETRY_STATUS and i < len(attempts) - 1:
                    log.warning("retrying GET %s after HTTP %s", path, e.code)
                    continue
                raise last
            except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
                last = e
                if i < len(attempts) - 1:
                    log.warning("retrying GET %s after transport error %s", path, type(e).__name__)
                    continue
                raise
        raise last  # pragma: no cover

    # --------------------------------------------------------- public / free
    def health(self) -> dict:
        return self._request("GET", "/v1/health", auth=False)

    def event(self) -> dict:
        return self._request("GET", "/v1/event")

    def catalog(self) -> dict:
        return self._request("GET", "/v1/catalog")

    def market_macro(self) -> dict:
        return self._request("GET", "/v1/market/macro")

    def orderbook(self, node_id: Optional[str] = None, commodity: Optional[str] = None) -> dict:
        return self._request("GET", "/v1/market/orderbook", params={"node_id": node_id, "commodity": commodity})

    def rfps(self) -> dict:
        return self._request("GET", "/v1/rfps")

    def listings(self) -> dict:
        return self._request("GET", "/v1/p2p/listings")

    def leaderboard(self) -> dict:
        return self._request("GET", "/v1/leaderboard")

    def comms(self, since_tick: Optional[int] = None) -> dict:
        return self._request("GET", "/v1/comms", params={"since_tick": since_tick})

    # ------------------------------------------------------------ company
    def whoami(self) -> dict:
        return self._request("GET", "/v1/company/whoami")

    def ws_ticket(self) -> str:
        return self._request("POST", "/v1/company/ws-ticket", body={})["ticket"]

    def stream(self, after_seq: int, limit: int = 1000) -> dict:
        return self._request("GET", "/v1/company/stream", params={"after_seq": after_seq, "limit": limit})

    def events(self, since_tick: int) -> dict:
        return self._request("GET", "/v1/company/events", params={"since_tick": since_tick})

    def contracts(self) -> dict:
        return self._request("GET", "/v1/p2p/contracts")

    def telemetry_compact(self) -> dict:
        """METERED cold-recovery resync: 2 free compact pulls / 16 ticks, then $150-$5,000."""
        return self._request("GET", "/v1/company/telemetry")

    def actions(self, actions: List[dict], idempotency_key: Optional[str]) -> dict:
        if not 1 <= len(actions) <= 64:
            raise ValueError("1..64 actions per batch")
        body: Dict[str, Any] = {"actions": actions}
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        return self._request("POST", "/v1/company/actions", body=body, retry=bool(idempotency_key))

    # -------------------------------------------------- metered test stands
    def test_stand_flight(self, body: dict) -> dict:
        """$2,000/run.  NEVER auto-retried (transport reset could double-charge)."""
        return self._request("POST", "/v1/company/test-stand/flight", body=body, retry=False, )

    def test_stand_autonomy(self, body: dict) -> dict:
        """$750/run.  NEVER auto-retried."""
        return self._request("POST", "/v1/company/test-stand/autonomy", body=body, retry=False)
