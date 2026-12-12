"""Local-only dashboard. The live adapter allows only five read endpoints."""

import argparse, json, os, sqlite3, time, threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from getpass import getpass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, build_opener, HTTPRedirectHandler
from .agents import report
from .maintenance import observe, maintenance

ROOT = Path(__file__).resolve().parent
ROUTES = (
    "/v1/company/whoami",
    "/v1/market/macro",
    "/v1/leaderboard",
    "/v1/p2p/listings",
    "/v1/company/stream?after_seq=0&limit=1000",
)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def read(path, token):
    if path not in ROUTES:
        raise ValueError("Unknown route")
    request = Request(
        "https://space-race.durableintel.com" + path,
        headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
        method="GET",
    )
    with build_opener(NoRedirect).open(request, timeout=15) as response:
        return json.load(response)


def collect(token):
    with ThreadPoolExecutor(5) as pool:
        me, market, board, services, stream = pool.map(
            lambda path: read(path, token), ROUTES
        )
    cid = me["company_id"]
    leaders = []
    own = {}
    for entry in board["leaderboard"]:
        score = entry["score"]
        leaders.append(
            dict(
                rank=entry["rank"],
                name=score["name"],
                id=score["company_id"],
                nev=score["net_economic_value"],
            )
        )
        if score["company_id"] == cid:
            own = score | dict(rank=entry["rank"])
    offers = [
        dict(node=l["node_id"], price=l["unit_price"], mine=l["company_id"] == cid)
        for l in services["listings"]
        if l["service_kind"] == "launch_rideshare"
    ]
    return dict(
        tick=market["tick"],
        source_ticks=[d["tick"] for d in (me, market, board, services)],
        window=observe(stream, cid),
        account=cid,
        name=me["name"],
        cash=me["cash_usd"],
        nev=me["net_economic_value"],
        energy=me["beamed_power_revenue_usd"],
        rank=own.get("rank"),
        utility=own.get("utility_revenue"),
        fees=own.get("dsn_downlink_cost"),
        markets=market["macro_economy"]["sectors"],
        leaders=leaders,
        offers=offers,
    )


def demo():
    c = json.loads((ROOT.parent / "strategy/scenarios.json").read_text())
    from strategy.evaluate import price

    for key, m in c["markets"].items():
        m["unit_label"] = {"beamed_energy": "MWh", "orbital_compute": "PFLOP-tick"}.get(
            key, "tonne"
        )
        m["clearing_price_usd"] = price(m, m["tick_world_supply"])
    return dict(
        account="demo",
        name="Historical example",
        tick=c["tick"],
        markets=c["markets"],
        offers=[],
    )


def update(db, s, cfg):
    db.execute(
        "CREATE TABLE IF NOT EXISTS samples(account TEXT,tick INTEGER,body TEXT,PRIMARY KEY(account,tick))"
    )
    history = [
        json.loads(row[0])
        for row in db.execute(
            "SELECT body FROM samples WHERE account=? AND tick<? ORDER BY tick DESC LIMIT 59",
            (s["account"], s["tick"]),
        )
    ][::-1]
    result = report(history + [s], cfg)
    result["snapshot"].pop("window", None)
    result["fleet"] = maintenance(
        history + [s], cfg.get("maintenance", {}), cfg["end_tick"]
    )
    stored = s | dict(forecast={m["key"]: m["prediction"] for m in result["markets"]})
    with db:
        db.execute(
            "INSERT OR IGNORE INTO samples VALUES(?,?,?)",
            (s["account"], s["tick"], json.dumps(stored, allow_nan=False)),
        )
    return result


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/":
            data = (ROOT / "dashboard.html").read_bytes()
            mime = "text/html"
        elif self.path == "/data":
            data = json.dumps(self.server.state, allow_nan=False).encode()
            mime = "application/json"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; connect-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=int, default=15)
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--config", type=Path, default=ROOT / "plans.json")
    parser.add_argument(
        "--database", type=Path, default=Path(".spacerace/intelligence.sqlite")
    )
    parser.add_argument("--maintenance", type=Path, default=ROOT / "maintenance.json")
    args = parser.parse_args()
    if args.interval < 15:
        parser.error("Use an interval of at least 15 seconds")
    cfg = json.loads(args.config.read_text())
    cfg["maintenance"] = json.loads(args.maintenance.read_text())
    token = (
        (os.getenv("SPACERACE_API_TOKEN") or getpass("Space Race token: "))
        if args.live
        else None
    )
    if args.live and not token:
        parser.error("Token required")
    if args.live:
        args.database.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(args.database if args.live else ":memory:")

    def refresh():
        return update(db, collect(token) if args.live else demo(), cfg) | dict(
            live=args.live,
            updated=datetime.now(timezone.utc).isoformat(),
            interval=args.interval,
        )

    state = refresh()
    if args.once:
        print(json.dumps(state, allow_nan=False))
        return
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    server.state = state
    print(f"http://127.0.0.1:{server.server_port}  Ctrl+C to stop", flush=True)
    try:
        if not args.live:
            server.serve_forever()
        else:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            while True:
                time.sleep(args.interval)
                try:
                    server.state = refresh()
                except Exception as err:
                    server.state = server.state | dict(error=type(err).__name__)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        db.close()


if __name__ == "__main__":
    main()
