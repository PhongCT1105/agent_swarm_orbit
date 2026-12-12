"""BizDev comms desk: read direct messages from other teams and turn them, open RFPs and other
teams' P2P service listings into ranked deal ideas with ready-to-send action JSON.

Works from the local store only (``dms`` table filled by the ingestor from ``dm_received`` packets,
``market_snapshots`` sources ``rfps`` / ``listings``, and our own ``outbox`` to tell which DMs we
already answered with ``send_comms``).  Never calls the network, never submits actions."""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from .tools import ToolSpec, _int, _schema, _wrap

# exact enums from the v18 action schema
COMMODITIES = ('regolith', 'water_ice', 'lox', 'lh2', 'rp1', 'lch4', 'xenon', 'metals', 'silicon', 'rare_earths',
               'refined_rare', 'structural_parts', 'avionics', 'thorium_isotopes', 'pgms', 'zero_g_semiconductors',
               'zblan_fiber', 'zero_g_biopharma')
SERVICE_KINDS = ('haulage', 'power_supply', 'refining', 'survey_intel', 'commodity_supply', 'launch_rideshare',
                 'depot_fuel', 'software_license')
# keyword -> service kind, checked after the exact service-kind names
_SERVICE_WORDS = (
    (r"licen[cs]e|\bgnc\b|software|autonomy|step_site", "software_license"),
    (r"rideshare|launch|\bpad\b|spaceport", "launch_rideshare"),
    (r"\bpower\b|\bkwh?\b|\bsla\b|beam", "power_supply"),
    (r"haul|deliver|transport|tug", "haulage"),
    (r"survey|scan|assay|intel", "survey_intel"),
    (r"depot|propellant|refuel", "depot_fuel"),
    (r"refin|shipyard|repair", "refining"),
)
_SENT_OK = ("queued", "pending", "ambiguous")     # outbox states that mean our reply went (or may have gone) out
DEFAULT_DURATION_TICKS = 40
RFP_ASK_FRACTION = 0.85                           # sealed reverse auction: 35%..100% of ceiling
_MONEY = re.compile(r"\$\s*([\d][\d,]*(?:\.\d+)?)\s*([kKmM])?\b")
_TONNES = re.compile(r"(\d+(?:\.\d+)?)\s*(?:t|tonnes?|tons?|mt)\b", re.I)
_REFS = re.compile(r"\b((?:lst|gnc|edge|prog|bp|flt|ctr|rfp|asm)-\d+)\b")
_PROGRAM = re.compile(r"\b((?:gnc|edge|prog)-\d+)\b")


def _num(x: Any) -> Optional[float]:
    try:
        return float(x) if x is not None else None
    except (TypeError, ValueError):
        return None


def parse_offer(text: str) -> dict:
    """Offer terms found in free text: price (first $ amount), tonnes, commodity, service, refs."""
    text = text or ""
    low = text.lower()
    out: dict = {"price": None, "tonnes": None, "commodity": None, "service": None, "refs": []}
    m = _MONEY.search(text)
    if m:
        v = float(m.group(1).replace(",", ""))
        mult = {"k": 1e3, "m": 1e6}.get((m.group(2) or "").lower(), 1.0)
        out["price"] = v * mult
    m = _TONNES.search(text)
    if m:
        out["tonnes"] = float(m.group(1))
    for c in sorted(COMMODITIES, key=len, reverse=True):
        if re.search(r"\b" + re.escape(c) + r"\b", low) or (("_" in c) and c.replace("_", " ") in low):
            out["commodity"] = c
            break
    for s in SERVICE_KINDS:
        if s in low:
            out["service"] = s
            break
    if out["service"] is None:
        for pat, s in _SERVICE_WORDS:
            if re.search(pat, low):
                out["service"] = s
                break
    out["refs"] = list(dict.fromkeys(_REFS.findall(text)))
    return out


def _reply_action(recipient: str, topic: Optional[str], body: str) -> dict:
    t = (topic or "").strip() or "re: your message"
    if not t.lower().startswith("re:"):
        t = "re: " + t
    return {"kind": "send_comms", "recipient_id": recipient, "topic": t[:80], "body": body}


def listing_terms(listing: dict) -> Optional[dict]:
    """P2pTerms for buying from a listing, or None when no P2P terms variant fits its service kind."""
    kind = listing.get("service_kind")
    node = listing.get("node_id")
    desc = str(listing.get("description") or "")
    if kind == "software_license":
        m = _PROGRAM.search(desc)
        return {"kind": "software_license", "program_id": m.group(1)} if m else None
    if kind == "power_supply" and node:
        return {"kind": "power_sla", "node_id": node, "min_kw": 10.0, "sustain_ticks": DEFAULT_DURATION_TICKS}
    if kind == "survey_intel" and node:
        return {"kind": "survey_data_transfer", "node_id": node}
    if kind == "commodity_supply" and node:
        offer = parse_offer(desc)
        if offer["commodity"]:
            return {"kind": "commodity_delivery", "commodity": offer["commodity"], "node_id": node, "quantity": 1.0}
    if kind == "haulage" and node and listing.get("destination_node"):
        offer = parse_offer(desc)
        if offer["commodity"]:
            return {"kind": "haulage", "commodity": offer["commodity"], "from_node": node,
                    "to_node": listing["destination_node"], "quantity": 1.0}
    return None


class CommsDesk:
    def __init__(self, store, state):
        self.store = store
        self.state = state

    # ------------------------------------------------------------ helpers
    def now(self) -> int:
        try:
            t = self.state.tick()
            return int(t) if t is not None else 0
        except Exception:
            return 0

    def company_id(self) -> Optional[str]:
        try:
            snap = self.state.cached_snapshot() or {}
            cid = snap.get("company_id") or (snap.get("score") or {}).get("company_id")
            if cid:
                return str(cid)
        except Exception:
            pass
        r = self.store.conn.execute("SELECT data FROM dms ORDER BY tick DESC LIMIT 20").fetchall()
        for row in r:
            try:
                rid = json.loads(row[0]).get("recipient_id")
            except (ValueError, TypeError, AttributeError):
                rid = None
            if rid:
                return str(rid)
        return None

    def _replies(self) -> dict[str, int]:
        """recipient_id -> latest tick we sent them a send_comms (from the outbox)."""
        out: dict[str, int] = {}
        rows = self.store.conn.execute(
            "SELECT created_tick, actions, status FROM outbox WHERE actions LIKE '%send_comms%'").fetchall()
        for tick, actions, status in rows:
            if status not in _SENT_OK:
                continue
            try:
                acts = json.loads(actions)
            except (ValueError, TypeError):
                continue
            for a in acts if isinstance(acts, list) else []:
                if isinstance(a, dict) and a.get("kind") == "send_comms" and a.get("recipient_id"):
                    rid = str(a["recipient_id"])
                    out[rid] = max(out.get(rid, -1), int(tick or 0))
        return out

    def _market(self, source: str) -> dict:
        try:
            data = self.state.market(source)
        except Exception:
            data = None
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------------ inbox
    def inbox(self, limit: int = 20, unanswered_only: bool = False) -> list[dict]:
        replies = self._replies()
        rows = self.store.conn.execute(
            "SELECT id, tick, sender_id, topic, body, data FROM dms ORDER BY tick DESC, id DESC").fetchall()
        out = []
        for r in rows:
            sender = r[2]
            tick = r[1] if r[1] is not None else 0
            answered = sender is not None and replies.get(str(sender), -1) >= tick
            if unanswered_only and answered:
                continue
            text = r[4] or ""
            out.append({"id": r[0], "tick": tick, "from": sender, "topic": r[3], "text": text,
                        "answered": answered, "offer": parse_offer(f"{r[3] or ''} {text}")})
            if len(out) >= max(1, int(limit)):
                break
        return out

    # ------------------------------------------------------------ opportunities
    def opportunities(self, limit: int = 15) -> list[dict]:
        now = self.now()
        me = self.company_id()
        ideas: list[dict] = []

        for dm in self.inbox(limit=50, unanswered_only=True):
            o = dm["offer"]
            sender = dm["from"]
            if not sender:
                continue
            what = o["service"] or o["commodity"] or "your offer"
            body = (f"Thanks for reaching out about {what}. SpaceY is interested"
                    + (f"; is ${o['price']:,.0f} your best price" if o["price"] else "; what are your terms")
                    + "? Please send a propose_p2p_contract with exact terms and we will review it.")
            value = o["price"] or 0.0
            ideas.append({"source": "dm", "ref": dm["id"], "counterparty": sender, "tick": dm["tick"],
                          "summary": f"Unanswered DM '{dm['topic']}' from {sender}: {dm['text'][:160]}",
                          "value_usd": value, "score": 1_000_000 + value / 10,
                          "action": _reply_action(sender, dm["topic"], body), "offer": o})

        rfps = self._market("rfps").get("rfps") or []
        for r in rfps:
            if not isinstance(r, dict):
                continue
            dl = r.get("bid_deadline_tick")
            payout = _num(r.get("payout")) or 0.0
            if dl is None or int(dl) <= now or r.get("my_bid") or payout <= 0:
                continue
            ask = round(payout * RFP_ASK_FRACTION, 2)
            ideas.append({"source": "rfp", "ref": r.get("id"), "counterparty": None, "tick": now,
                          "summary": (f"RFP {r.get('id')} ({r.get('kind')}) ceiling ${payout:,.0f}, bids "
                                      f"{r.get('bid_count', 0)}, bid by t{dl}, deliver by t{r.get('deadline_tick')}; "
                                      f"10% bond ${ask * 0.1:,.0f}. Only bid if Launch/Ops can deliver."),
                          "value_usd": ask, "score": ask / (1 + int(r.get("bid_count") or 0)),
                          "action": {"kind": "submit_rfp_bid", "rfp_id": r.get("id"), "ask_payout": ask}})

        listings = self._market("listings").get("listings") or []
        for ls in listings:
            if not isinstance(ls, dict) or not ls.get("company_id") or ls.get("company_id") == me:
                continue
            price = _num(ls.get("unit_price")) or 0.0
            terms = listing_terms(ls)
            if terms is not None:
                qty = _num(terms.get("quantity")) or 1.0
                pay = price * qty if terms["kind"] != "power_sla" else price * terms["min_kw"] * terms["sustain_ticks"]
                action = {"kind": "propose_p2p_contract", "counterparty_id": ls["company_id"], "terms": terms,
                          "payment": round(pay, 2), "duration_ticks": DEFAULT_DURATION_TICKS}
            else:
                pay = price
                action = _reply_action(ls["company_id"], f"listing {ls.get('id')}",
                                       f"Interested in your {ls.get('service_kind')} listing {ls.get('id')} at "
                                       f"{ls.get('node_id')} (${price:,.2f}/unit). What terms can you offer SpaceY?")
            ideas.append({"source": "listing", "ref": ls.get("id"), "counterparty": ls["company_id"],
                          "tick": ls.get("updated_tick"),
                          "summary": (f"Buy {ls.get('service_kind')} from {ls['company_id']} at {ls.get('node_id')} "
                                      f"${price:,.2f}/unit: {str(ls.get('description') or '')[:120]}"),
                          "value_usd": -round(pay, 2), "score": 1.0 / (1.0 + pay), "action": action})

        ideas.sort(key=lambda i: i["score"], reverse=True)
        for n, i in enumerate(ideas, 1):
            i["rank"] = n
        return ideas[:max(1, int(limit))]


def comms_text(c: CommsDesk) -> str:
    """One digest line (<500 chars), "" when there is nothing to act on."""
    try:
        dms = c.inbox(limit=50, unanswered_only=True)
        now = c.now()
        rfps = [r for r in (c._market("rfps").get("rfps") or []) if isinstance(r, dict)
                and r.get("bid_deadline_tick") is not None and int(r["bid_deadline_tick"]) > now and not r.get("my_bid")]
    except Exception:
        return ""
    if not dms and not rfps:
        return ""
    parts = []
    if dms:
        heads = "; ".join(f"{d['from']}: {(d['topic'] or d['text'])[:40]}" for d in dms[:3])
        parts.append(f"INBOX: {len(dms)} unanswered DMs ({heads})")
    else:
        parts.append("INBOX: 0 unanswered DMs")
    if rfps:
        best = max(rfps, key=lambda r: _num(r.get("payout")) or 0)
        parts.append(f"{len(rfps)} open RFPs, top {best.get('id')} ${_num(best.get('payout')) or 0:,.0f} "
                     f"bid by t{best.get('bid_deadline_tick')}")
    text = "; ".join(parts) + ". BizDev: read_inbox / deal_opportunities."
    return text if len(text) < 500 else text[:496] + "..."


def comms_tools(c: CommsDesk) -> list[ToolSpec]:
    def read_inbox(a: dict) -> Any:
        rows = c.inbox(limit=_int(a, "limit", 20, 1, 100), unanswered_only=bool(a.get("unanswered_only", False)))
        return {"tick": c.now(), "count": len(rows), "dms": rows}

    def deal_opportunities(a: dict) -> Any:
        ideas = c.opportunities(limit=_int(a, "limit", 15, 1, 50))
        return {"tick": c.now(), "count": len(ideas), "ideas": ideas}

    return [
        ToolSpec("read_inbox",
                 "Direct messages other teams sent us, newest first: from (company id), topic, text, tick, answered "
                 "(we sent them send_comms since), and parsed offer terms (price, tonnes, commodity, service, refs). "
                 "Reply with a send_comms action {kind, recipient_id, topic, body}.",
                 _schema({"limit": {"type": "integer", "minimum": 1, "maximum": 100},
                          "unanswered_only": {"type": "boolean"}}),
                 _wrap(read_inbox)),
        ToolSpec("deal_opportunities",
                 "Ranked deal ideas combining unanswered DMs, open RFPs (bid deadline not passed, no bid yet) and other "
                 "teams' P2P service listings. Each idea has source, ref, counterparty, summary, value_usd (negative = "
                 "cost) and the exact action JSON to submit (send_comms, submit_rfp_bid or propose_p2p_contract). "
                 "Review amounts before sending.",
                 _schema({"limit": {"type": "integer", "minimum": 1, "maximum": 50}}),
                 _wrap(deal_opportunities)),
    ]
