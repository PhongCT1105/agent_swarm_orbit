"""Cross-department handoffs that fall through the cracks.

A launch ends when Launch sees "ORBIT ACHIEVED", but the kits it carried still need a
``deploy_kit`` (Launch), and every deployed asset needs ``bind_site_autonomy`` and a
``set_policy`` (Ops).  ``Handoff.pending()`` rebuilds that chain from local receipts,
flights and the outbox and returns the exact next action batch, with the owning department.
Read-only: never submits anything."""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from .tools import ToolSpec, _schema, _wrap

RE_ORBIT = re.compile(r"ORBIT ACHIEVED \((flt-[\w-]+)\)")
RE_ARRIVED = re.compile(r"arrived at ([A-Za-z0-9_]+)")
RE_ASM = re.compile(r"\b(asm[-_][A-Za-z0-9_-]+)")
RE_PACKED = re.compile(r"packed payload kit '([^']*)' \((kit-[\w-]+)(?:, blueprint ([^,)]+))?")
RE_DEPLOYED = re.compile(r"deployed kit (\S+) as '([^']*)' \((asm[-_][\w-]+)\) at (\S+)")
RE_BOUND = re.compile(r"bound Edge Site Autonomy '([^']*)' \((edge-[\w-]+)\) to (\S+)")
RE_UPLOADED = re.compile(r"compiled & uploaded Edge Site Autonomy '([^']*)' \((edge-[\w-]+)\)")
RE_DELETED = re.compile(r"delet\w* .*?(edge-\d+)", re.IGNORECASE)

DEFAULT_DUTY_CYCLE = 1.0
_FALLBACK_OWNERS = {"deploy_kit": "launch", "bind_site_autonomy": "ops", "set_policy": "ops",
                    "upload_site_autonomy": "engineering"}


def _owner(kind: str) -> str:
    try:
        from .org import action_owners
        owners = action_owners().get(kind)
        if owners:
            return owners[0]
    except Exception:
        pass
    return _FALLBACK_OWNERS.get(kind, "unknown")


def _conn(state: Any):
    store = getattr(state, "store", state)
    return store.conn


class Handoff:
    """Derives pending deploy/bind/policy handoffs from the local database.

    ``state`` is a GameState (or anything with ``.store.conn`` / ``.conn``).  ``as_of_tick``
    replays history up to that tick (inclusive); None means everything recorded."""

    def __init__(self, state: Any, as_of_tick: Optional[int] = None, duty_cycle: float = DEFAULT_DUTY_CYCLE):
        self.state = state
        self.as_of_tick = as_of_tick
        self.duty_cycle = float(duty_cycle)

    # ------------------------------------------------------------ data
    def _receipts(self) -> list[dict]:
        q = "SELECT tick, ok, summary, created_id FROM action_receipts"
        args: list = []
        if self.as_of_tick is not None:
            q += " WHERE tick <= ?"
            args.append(int(self.as_of_tick))
        q += " ORDER BY tick, stream_epoch, seq"
        return [dict(r) for r in _conn(self.state).execute(q, args).fetchall()]

    def _launches(self) -> list[dict]:
        """Queued launch_transit actions carrying kits: {tick, assembly_id, kits, destination_node}."""
        q = "SELECT created_tick, actions FROM outbox WHERE status = 'queued' AND actions LIKE '%launch_transit%'"
        args: list = []
        if self.as_of_tick is not None:
            q += " AND created_tick <= ?"
            args.append(int(self.as_of_tick))
        out = []
        for r in _conn(self.state).execute(q + " ORDER BY created_tick", args).fetchall():
            try:
                acts = json.loads(r["actions"] or "[]")
            except ValueError:
                continue
            for a in acts if isinstance(acts, list) else []:
                if isinstance(a, dict) and a.get("kind") == "launch_transit" and a.get("kits"):
                    out.append({"tick": r["created_tick"] or 0, "assembly_id": a.get("assembly_id"),
                                "kits": [str(k) for k in a.get("kits") or []],
                                "destination_node": a.get("destination_node")})
        return out

    def _flight(self, flight_id: str) -> Optional[dict]:
        try:
            r = _conn(self.state).execute("SELECT assembly_id, to_node FROM flights WHERE id = ?",
                                          (flight_id,)).fetchone()
        except Exception:
            return None
        return dict(r) if r else None

    def latest_edge_program(self, receipts: Optional[list] = None) -> Optional[dict]:
        receipts = self._receipts() if receipts is None else receipts
        deleted = set()
        latest = None
        for r in receipts:
            s = r.get("summary") or ""
            if not r.get("ok"):
                continue
            m = RE_UPLOADED.search(s)
            if m:
                latest = {"name": m.group(1), "program_id": m.group(2), "tick": r["tick"]}
                deleted.discard(m.group(2))
                continue
            m = RE_DELETED.search(s)
            if m and "Site Autonomy" in s:
                deleted.add(m.group(1))
        if latest and latest["program_id"] in deleted:
            # fall back to the newest program that was not deleted
            latest = None
            for r in receipts:
                m = RE_UPLOADED.search(r.get("summary") or "") if r.get("ok") else None
                if m and m.group(2) not in deleted:
                    latest = {"name": m.group(1), "program_id": m.group(2), "tick": r["tick"]}
        return latest

    # ---------------------------------------------------------- actions
    def _autonomy_steps(self, assembly_id: str, program: Optional[dict]) -> list[dict]:
        steps = []
        if program is None:
            steps.append({"owner": _owner("upload_site_autonomy"),
                          "note": "no Edge Site Autonomy program uploaded: upload_site_autonomy first",
                          "action": None})
        steps.append({"owner": _owner("bind_site_autonomy"),
                      "action": {"kind": "bind_site_autonomy", "assembly_id": assembly_id,
                                 "program_id": program["program_id"] if program else "<edge-id>"}})
        steps.append({"owner": _owner("set_policy"),
                      "action": {"kind": "set_policy", "assembly_id": assembly_id,
                                 "duty_cycle": self.duty_cycle}})
        return steps

    def pending(self) -> list[dict]:
        receipts = self._receipts()
        launches = self._launches()
        program = self.latest_edge_program(receipts)

        packed: dict[str, dict] = {}
        deployed_kits: set = set()
        deployed: dict[str, dict] = {}
        bound: dict[str, int] = {}
        arrivals: list[dict] = []
        for r in receipts:
            if not r.get("ok"):
                continue
            s = r.get("summary") or ""
            t = r["tick"]
            m = RE_PACKED.search(s)
            if m:
                packed[m.group(2)] = {"label": m.group(1), "blueprint": (m.group(3) or "").strip() or None}
                continue
            m = RE_DEPLOYED.search(s)
            if m:
                deployed_kits.add(m.group(1))
                deployed[m.group(3)] = {"kit_id": m.group(1), "label": m.group(2), "node": m.group(4), "tick": t}
                continue
            m = RE_BOUND.search(s)
            if m:
                bound[m.group(3)] = max(bound.get(m.group(3), -1), t)
                continue
            m = RE_ORBIT.search(s)
            if m:
                fl = self._flight(m.group(1)) or {}
                arrivals.append({"tick": t, "assembly_id": fl.get("assembly_id"), "node": fl.get("to_node"),
                                 "evidence": f"ORBIT ACHIEVED ({m.group(1)})"})
                continue
            m = RE_ARRIVED.search(s)
            if m:
                a = RE_ASM.search(s)
                arrivals.append({"tick": t, "assembly_id": a.group(1) if a else None, "node": m.group(1),
                                 "evidence": f"arrived at {m.group(1)}"})

        out: list[dict] = []
        kit_seen: dict[str, dict] = {}
        for arr in arrivals:
            prior = [l for l in launches if l["tick"] <= arr["tick"]
                     and (arr["assembly_id"] is None or l["assembly_id"] == arr["assembly_id"])]
            if not prior:
                continue
            launch = prior[-1]
            asm = arr["assembly_id"] or launch["assembly_id"]
            node = arr["node"] or launch["destination_node"]
            for kit in launch["kits"]:
                if kit in deployed_kits:
                    continue
                info = packed.get(kit, {})
                action: dict = {"kind": "deploy_kit", "kit_id": kit}
                if info.get("label"):
                    action["label"] = info["label"]
                kit_seen[kit] = {
                    "type": "deploy_kit", "assembly_id": asm, "node": node, "tick": arr["tick"],
                    "kit_id": kit, "kit_label": info.get("label"), "blueprint": info.get("blueprint"),
                    "evidence": arr["evidence"],
                    "steps": [{"owner": _owner("deploy_kit"), "action": action}],
                    "followups": self._autonomy_steps("<created_id of deploy_kit receipt>", program),
                }
        out.extend(kit_seen.values())

        for asm, d in deployed.items():
            if bound.get(asm, -1) >= d["tick"]:
                continue
            out.append({"type": "bind_site_autonomy", "assembly_id": asm, "node": d["node"], "tick": d["tick"],
                        "kit_id": d["kit_id"], "kit_label": d["label"],
                        "evidence": f"deployed kit {d['kit_id']} as '{d['label']}' ({asm}) at {d['node']}",
                        "steps": self._autonomy_steps(asm, program), "followups": []})
        out.sort(key=lambda x: x["tick"])
        return out


def handoff_text(h: Handoff) -> str:
    """One-line prompt banner (<600 chars); "" when nothing is pending or on any failure."""
    try:
        items = h.pending()
    except Exception:
        return ""
    if not items:
        return ""
    parts = []
    for it in items:
        if it["type"] == "deploy_kit":
            parts.append(f"{it['kit_id']} '{it.get('kit_label') or '?'}' on {it['assembly_id']} @{it['node']} "
                         f"-> {it['steps'][0]['owner']}: deploy_kit, then ops bind_site_autonomy+set_policy")
        else:
            acts = [s for s in it["steps"] if s.get("action")]
            prog = acts[0]["action"].get("program_id") if acts else "?"
            parts.append(f"{it['assembly_id']} @{it['node']} has no site autonomy -> "
                         f"{acts[0]['owner'] if acts else 'ops'}: bind_site_autonomy {prog} + set_policy duty_cycle")
    text = "HANDOFFS PENDING: " + "; ".join(parts)
    if len(text) >= 600:
        text = text[:592].rstrip() + " [more]"
    return text


def handoff_tools(h: Handoff) -> list[ToolSpec]:
    def _pending(args: dict) -> dict:
        items = h.pending()
        return {"count": len(items), "pending": items, "text": handoff_text(h)}

    return [ToolSpec(
        name="pending_handoffs",
        description="Vehicles in orbit still carrying undeployed kits, and deployed assets with no site "
                    "autonomy bound. Each item lists the exact next action JSON batch in order, with the "
                    "owning department (Launch: deploy_kit; Ops: bind_site_autonomy, set_policy).",
        input_schema=_schema(),
        handler=_wrap(_pending),
    )]
