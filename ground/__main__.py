"""Space Race v18.4. Only explicit submit commands can enqueue actions."""

import argparse, gzip, hashlib, json, os, sqlite3, time
from urllib.request import Request, urlopen, HTTPRedirectHandler, build_opener
from urllib.parse import urlencode
from urllib.error import HTTPError
from pathlib import Path
from websockets.sync.client import connect

BASE = "https://space-race.durableintel.com"
COMPANY = "/v1/company/"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def api(path: str, body: dict | None = None) -> dict:
    req = Request(
        BASE + path,
        None if body is None else json.dumps(body).encode(),
        {
            "Authorization": "Bearer " + os.environ["SPACERACE_API_TOKEN"],
            "Accept-Encoding": "gzip",
            "Content-Type": "application/json",
        },
    )
    with build_opener(NoRedirect).open(req, timeout=15) as response:
        raw = response.read()
        return json.loads(
            gzip.decompress(raw)
            if response.headers.get("Content-Encoding") == "gzip"
            else raw
        )


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS packets(epoch INTEGER,seq INTEGER,tick INTEGER,kind TEXT,packet TEXT,PRIMARY KEY(epoch,seq));
        CREATE INDEX IF NOT EXISTS by_kind ON packets(kind,tick);
        CREATE TABLE IF NOT EXISTS cursor(id INTEGER PRIMARY KEY,epoch INTEGER,seq INTEGER);
        CREATE TABLE IF NOT EXISTS gaps(epoch INTEGER,first_missing INTEGER,last_missing INTEGER);
        CREATE TABLE IF NOT EXISTS submissions(key TEXT PRIMARY KEY,body TEXT,status TEXT);
        """)

    def cursor(self):
        return self.db.execute(
            "SELECT epoch,seq FROM cursor WHERE id=1"
        ).fetchone() or (None, 0)

    def sync(self, h):
        old, n = self.cursor()
        e = h["stream_epoch"]
        if old != e or h["latest_seq"] < n:
            if old == e:
                raise RuntimeError(
                    "Sequence rewound in same epoch. Archive DB before restart"
                )
            n = 0
        floor = (h.get("min_available_seq") or 1) - 1
        with self.db:
            if floor > n:
                self.db.execute("INSERT INTO gaps VALUES(?,?,?)", (e, n + 1, floor))
                print("Evicted stream history", n + 1, floor, flush=True)
                n = floor
            self.db.execute("INSERT OR REPLACE INTO cursor VALUES(1,?,?)", (e, n))

    def save(self, p):
        e, n = self.cursor()
        s = p["seq"]
        if s <= n:
            return
        if s != n + 1:
            raise ValueError("Missing sequence")
        with self.db:
            self.db.execute(
                "INSERT INTO packets VALUES(?,?,?,?,?)",
                (e, s, p["tick"], p["kind"], json.dumps(p)),
            )
            self.db.execute("UPDATE cursor SET seq=? WHERE id=1", (s,))
        if p["kind"] in (
            "telemetry_pulse",
            "action_receipt",
            "command_queued",
            "home_weather",
            "order_fill",
            "event",
        ):
            d = p.get("data") or {}
            print(p["tick"], p["kind"], d.get("ok"), d.get("clearance", ""), flush=True)


def backfill(store):
    while True:
        e, n = store.cursor()
        page = api(COMPANY + f"stream?after_seq={n}&limit=1000")
        if page["stream_epoch"] != e:
            raise ConnectionError("epoch changed")
        store.sync(page)
        for p in page["packets"]:
            store.save(p)
        if not page["has_more"]:
            return
        if store.cursor()[1] <= n:
            raise ConnectionError("stalled cursor")


def watch(store, company):
    delay = 0.5
    while True:
        try:
            ticket = api(COMPANY + "ws-ticket", {})["ticket"]
            query = urlencode(dict(ticket=ticket, after_seq=store.cursor()[1]))
            with connect(
                "wss://space-race.durableintel.com/ws/company/stream?" + query,
                open_timeout=5,
                close_timeout=1,
                max_size=32 << 20,
            ) as ws:
                h = json.loads(ws.recv(timeout=5))
                if h["kind"] != "hello" or h["company_id"] != company:
                    raise RuntimeError("Invalid hello")
                old, n = store.cursor()
                store.sync(h)
                if old != h["stream_epoch"] and n:
                    backfill(store)
                while True:
                    p = json.loads(ws.recv(timeout=12))
                    if p["kind"] == "stream_lagged" or p["seq"] > store.cursor()[1] + 1:
                        backfill(store)
                    if p["kind"] != "stream_lagged":
                        store.save(p)
                    delay = 0.5
        except RuntimeError:
            raise
        except Exception as ex:
            print(
                "Reconnecting", type(ex).__name__, getattr(ex, "code", ""), flush=True
            )
            time.sleep(delay)
            delay = min(5, delay * 2)


def submit(store, company, plan):
    if plan["company_id"] != company or not 1 <= len(plan["actions"]) <= 64:
        raise ValueError("Invalid batch")
    key = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
    body = dict(actions=plan["actions"], idempotency_key=key)
    with store.db:
        store.db.execute(
            "INSERT OR IGNORE INTO submissions VALUES(?,?,?)",
            (key, json.dumps(body), "unconfirmed"),
        )
    result = api(COMPANY + "actions", body)
    with store.db:
        store.db.execute(
            "UPDATE submissions SET status=? WHERE key=?", (json.dumps(result), key)
        )
    print("Queue response only. Check action_receipt packets.", result)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["check", "watch", "submit"])
    parser.add_argument("--plan", type=Path)
    args = parser.parse_args()
    if not os.getenv("SPACERACE_API_TOKEN"):
        parser.error("Export SPACERACE_API_TOKEN first")
    info = api(COMPANY + "whoami")
    company = info["company_id"]
    print(company, info["home_spaceport_id"], info["tick"], flush=True)
    root = Path(".spacerace")
    root.mkdir(exist_ok=True, mode=0o700)
    store = Store(root / (company + ".sqlite"))
    if args.mode == "submit":
        if not args.plan:
            parser.error("--plan required")
        submit(store, company, json.loads(args.plan.read_text()))
        return
    catalog = api("/v1/catalog")
    (root / "catalog.json").write_text(json.dumps(catalog))
    print(len(catalog["earth_spaceports"]), "ports", len(catalog["nodes"]), "nodes")
    if args.mode == "watch":
        watch(store, company)


if __name__ == "__main__":
    main()
