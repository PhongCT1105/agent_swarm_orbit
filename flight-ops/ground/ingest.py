"""Persist every company stream packet to SQLite via the $0 HTTP cursor endpoint."""
import json, sqlite3, time, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).parent))
from api import call, ROOT
(ROOT / "data").mkdir(exist_ok=True)
db = sqlite3.connect(ROOT / "data" / "stream.db")
db.execute("PRAGMA journal_mode=WAL")
db.execute("CREATE TABLE IF NOT EXISTS pkt(epoch INT, seq INT, tick INT, kind TEXT, data TEXT, PRIMARY KEY(epoch,seq))")
row = db.execute("SELECT epoch, MAX(seq) FROM pkt WHERE epoch=(SELECT MAX(epoch) FROM pkt)").fetchone()
epoch, last = (row[0], row[1]) if row and row[1] else (None, 0)
while True:
    try:
        s, d = call("GET", f"/v1/company/stream?after_seq={last}&limit=1000")
        if s == 200:
            if epoch is not None and (d["stream_epoch"] != epoch or d["latest_seq"] < last):
                print("epoch reset", epoch, d["stream_epoch"], flush=True); epoch = d["stream_epoch"]; last = 0; continue
            epoch = d["stream_epoch"]
            for p in d["packets"]:
                db.execute("INSERT OR IGNORE INTO pkt VALUES(?,?,?,?,?)", (epoch, p["seq"], p["tick"], p["kind"], json.dumps(p["data"])))
                last = max(last, p["seq"])
                if p["kind"] != "telemetry_pulse": print(p["tick"], p["kind"], json.dumps(p["data"])[:400], flush=True)
            db.commit()
            if d.get("has_more"): continue
        else: print("http", s, str(d)[:200], flush=True)
    except Exception as e: print("err", repr(e)[:200], flush=True)
    time.sleep(3)
