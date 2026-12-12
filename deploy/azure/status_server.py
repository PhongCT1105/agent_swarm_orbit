"""Read-only status page for judges: GET / (HTML), /status (JSON), /logs (recent swarm log, JSON).

Stdlib only. Opens the SQLite store read-only and never touches the game API or any secret.
    python3 status_server.py --db data/groundseg.sqlite3 --port 8080
"""
import argparse
import html
import json
import sqlite3
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

COMPANY_ID = "co-38269"
DB = "data/groundseg.sqlite3"
_cache = {}


def _q(con, sql, args=()):
    return [dict(r) for r in con.execute(sql, args)]


def _mode() -> str:
    try:
        cmd = subprocess.run(["systemctl", "show", "nemo-swarm", "-p", "ExecStart", "--value"],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:
        cmd = ""
    if "--live" in cmd:
        return "LIVE (swarm acts in the game within gate limits: $500k cash floor, $450k/cycle, $600k/hour)"
    return "DRY-RUN (swarm proposes; nothing is sent to the game)"


def status() -> dict:
    hit = _cache.get("status")
    if hit and time.time() - hit[0] < 5:
        return hit[1]
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    try:
        cur = (_q(con, "SELECT stream_epoch, last_seq, last_tick, updated_at FROM cursor WHERE id=1") or [{}])[0]
        pulse = (_q(con, "SELECT tick, cash, credit_debt, beamed_power_revenue_usd, orbital_compute_revenue_usd, "
                         "clearance, wind_shear_ms, command_queue_len FROM telemetry_pulses "
                         "ORDER BY tick DESC LIMIT 1") or [{}])[0]
        us, rank_of = None, None
        lb = _q(con, "SELECT data FROM market_snapshots WHERE source='leaderboard' ORDER BY id DESC LIMIT 1")
        if lb:
            rows = json.loads(lb[0]["data"]).get("leaderboard") or []
            rank_of = len(rows)
            for r in rows:
                sc = r.get("score") or {}
                if sc.get("company_id") == COMPANY_ID:
                    us = {"rank": r.get("rank"), "net_economic_value": sc.get("net_economic_value"),
                          "earth_orbit_achieved": sc.get("earth_orbit_achieved"),
                          "contracts_completed": sc.get("contracts_completed")}
        llm = _q(con, "SELECT ROUND(SUM(cost_usd),2) AS usd, COUNT(*) AS calls FROM agent_llm_usage")[0]
        by_model = _q(con, "SELECT model, COUNT(*) AS calls, ROUND(SUM(cost_usd),2) AS usd FROM agent_llm_usage "
                           "GROUP BY model")
        outbox = _q(con, "SELECT created_tick, status, intent, actions FROM outbox ORDER BY created_at DESC LIMIT 10")
        for o in outbox:
            o["kinds"] = [a.get("kind") for a in json.loads(o.pop("actions") or "[]")]
            o["intent"] = (o["intent"] or "")[:300]
        counts = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("packets", "telemetry_pulses", "action_receipts", "events")}
        receipts = _q(con, "SELECT tick, ok, summary FROM action_receipts ORDER BY tick DESC LIMIT 10")
    finally:
        con.close()
    age = time.time() - cur["updated_at"] if cur.get("updated_at") else None
    out = {
        "company": {"id": COMPANY_ID, "name": "Nemo", "home": "earth_reykjavik", "leaderboard": us,
                    "companies_ranked": rank_of},
        "mode": _mode(),
        "tick": pulse.get("tick"), "cash_usd": pulse.get("cash"), "debt_usd": pulse.get("credit_debt"),
        "revenue_usd": {"beamed_power": pulse.get("beamed_power_revenue_usd"),
                        "orbital_compute": pulse.get("orbital_compute_revenue_usd")},
        "home_weather": {"clearance": pulse.get("clearance"), "wind_shear_ms": pulse.get("wind_shear_ms")},
        "ingestor": {"epoch": cur.get("stream_epoch"), "last_seq": cur.get("last_seq"),
                     "last_tick": cur.get("last_tick"), "seconds_since_update": round(age, 1) if age else None,
                     "healthy": age is not None and age < 60, "stored": counts},
        "swarm": {"llm_spend_usd": llm["usd"], "llm_calls": llm["calls"], "by_model": by_model,
                  "latest_decisions": outbox},
        "recent_receipts": receipts,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    _cache["status"] = (time.time(), out)
    return out


def logs(n: int = 40) -> list:
    try:
        raw = subprocess.run(["journalctl", "-u", "nemo-swarm", "-u", "nemo-ingest", "-n", "400", "-o", "cat",
                              "--no-pager"], capture_output=True, text=True, timeout=5).stdout
    except Exception as e:
        return [f"log unavailable: {e}"]
    lines = [ln for ln in raw.splitlines() if "httpx2" not in ln and "HTTP Request" not in ln]
    return lines[-n:]


PAGE = """<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=10>
<title>Nemo status</title>
<style>body{{font:14px/1.45 -apple-system,system-ui,sans-serif;max-width:960px;margin:24px auto;padding:0 16px;color:#1d2433}}
h1{{font-size:22px;margin:0 0 4px}}.sub{{color:#5b6478;margin-bottom:16px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;margin-bottom:18px}}
.card{{border:1px solid #dde2ec;border-radius:8px;padding:10px 12px}}.k{{color:#5b6478;font-size:12px}}.v{{font-size:18px;font-weight:600}}
table{{border-collapse:collapse;width:100%;margin-bottom:18px}}td,th{{border-bottom:1px solid #eceff5;padding:6px;text-align:left;vertical-align:top}}
pre{{background:#f6f8fb;padding:10px;border-radius:8px;overflow:auto;font-size:12px}}.ok{{color:#16794c}}.bad{{color:#b42318}}</style>
<h1>Nemo (co-38269) · Space Race ground segment</h1>
<div class=sub>Azure VM nemo-ground · {mode} · refreshes every 10 s · <a href=/status>/status JSON</a> · <a href=/logs>/logs</a></div>
<div class=grid>{cards}</div>
<h3>Latest swarm decisions (outbox)</h3><table><tr><th>Tick</th><th>Status</th><th>Actions</th><th>Why</th></tr>{rows}</table>
<h3>Recent log</h3><pre>{log}</pre>"""


def page() -> str:
    s = status()
    lb = s["company"]["leaderboard"] or {}
    ing = s["ingestor"]
    cards = [("Tick", s["tick"]), ("Cash", f"${(s['cash_usd'] or 0):,.0f}"),
             ("Net economic value", f"${(lb.get('net_economic_value') or 0):,.0f}"),
             ("Rank", f"{lb.get('rank')} / {s['company']['companies_ranked']}"),
             ("Ingestor", f"<span class={'ok' if ing['healthy'] else 'bad'}>"
                          f"{'live' if ing['healthy'] else 'stale'}</span> · seq {ing['last_seq']}"),
             ("Packets saved", f"{ing['stored']['packets']:,}"),
             ("Claude spend", f"${s['swarm']['llm_spend_usd'] or 0} · {s['swarm']['llm_calls']} calls"),
             ("Home weather", s["home_weather"]["clearance"])]
    rows = "".join(f"<tr><td>{o['created_tick']}</td><td>{html.escape(o['status'])}</td>"
                   f"<td>{html.escape(', '.join(k or '?' for k in o['kinds']))}</td>"
                   f"<td>{html.escape(o['intent'])}</td></tr>" for o in s["swarm"]["latest_decisions"])
    return PAGE.format(mode=html.escape(s["mode"]),
                       cards="".join(f"<div class=card><div class=k>{k}</div><div class=v>{v}</div></div>"
                                     for k, v in cards),
                       rows=rows or "<tr><td colspan=4>none yet</td></tr>",
                       log=html.escape("\n".join(logs(25))))


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        try:
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if path == "/status":
                self._send(200, json.dumps(status(), indent=1, default=str), "application/json")
            elif path == "/logs":
                self._send(200, json.dumps(logs(), indent=1), "application/json")
            elif path == "/":
                self._send(200, page(), "text/html; charset=utf-8")
            else:
                self._send(404, '{"error":"not found"}', "application/json")
        except Exception as e:
            self._send(500, json.dumps({"error": type(e).__name__}), "application/json")

    def log_message(self, *a):
        pass


def main():
    global DB
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB)
    ap.add_argument("--port", type=int, default=8080)
    a = ap.parse_args()
    DB = a.db
    ThreadingHTTPServer(("0.0.0.0", a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
