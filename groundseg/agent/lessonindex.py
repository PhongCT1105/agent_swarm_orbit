"""Department-scoped lesson index.

The digest used to dump every active lesson into every agent's prompt. This module picks, for one
department, the lessons that matter to it: tagged by keyword, near-duplicates merged (newest kept),
ranked by recency and by how often the same lesson keeps being re-learned. It also proposes stale
lessons to retire. Pure read-side helpers: nothing here writes to the store.

``store`` may be an ``AgentMemory`` (anything with ``.lessons()``), a ``groundseg.db.Store`` /
sqlite3 connection (anything with ``.conn`` or ``.execute``), or a plain list of lesson objects/dicts.
"""
from __future__ import annotations

import math
import re
from typing import Any, Iterable

# Department key -> keyword regexes (matched case-insensitively at a word start, so "refuel" also
# matches "refueling"). Keep these short; anything untagged is shown to everyone.
DEPARTMENT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "market": (r"market", r"demand", r"supply", r"oversuppl", r"saturat", r"macro"),
    "engineering": (r"flight software", r"flight program", r"gnc", r"ascent", r"booster", r"blueprint",
                    r"bp[-_]", r"fdir", r"stand", r"program", r"seco\b", r"landing", r"edge-"),
    "launch": (r"launch_transit", r"launch", r"transit", r"fuel", r"refuel", r"propellant", r"orbit",
               r"staging", r"stage", r"reentry", r"parking", r"preflight", r"payload"),
    "ops": (r"thermal", r"duty", r"repair", r"health", r"wear", r"fault", r"fdir", r"site autonomy",
            r"bind_site_autonomy", r"cryo", r"boil", r"vent", r"collision", r"debris", r"burn(?:ed|s)? out"),
    "treasury": (r"caps?\b", r"hour cap", r"spend", r"cash", r"price", r"orders?\b", r"budget", r"margin"),
    "bizdev": (r"contract", r"tariff", r"listing", r"rfp", r"comms", r"customer", r"sell", r"revenue"),
    "exploration": (r"scan", r"prospect", r"test", r"survey", r"research"),
}
ALL_DEPARTMENTS = ("review", "ceo")          # see every lesson
SUPERVISOR_PREFIX = {"sup": "ops", "flt": "launch"}  # swarm supervisor keys like "sup:leo_return"

_COMPILED = {d: [re.compile(r"(?<![a-z0-9_])" + p, re.I) for p in pats] for d, pats in DEPARTMENT_KEYWORDS.items()}
# A department is tagged only if it has at least this share of the best department's distinct keyword
# hits, so a booster-landing lesson that mentions "payload" once is Engineering's, not Launch's too.
PRIMARY_SHARE = 0.5

# Similarity thresholds on the content-token set (see _similarity).
DUP_THRESHOLD = 0.33      # near-duplicate: merge, keep newest (tuned on live lessons: 0.36-0.42 are restatements)
RELATED_THRESHOLD = 0.2   # same topic recurring: boosts rank
MAX_LINE = 220

_STOP = set("""a an the and or of to in on at by for from with without into onto is are was were be been being it its
this that these those as if then than so not no only any all each per via there their them they we our us you your
can cannot can't do does did done has have had will would should must may might up down out over under about after
before when while which who what where how also more most less very about e g i.e eg now same other another just""".split())
_TOKEN = re.compile(r"[a-z0-9][a-z0-9_\-.]*[a-z0-9]|[a-z0-9]")


# ------------------------------------------------------------------ loading
def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _load(store: Any) -> list[dict]:
    """Active lessons as dicts {id, text, evidence, created_tick}, oldest id first."""
    if isinstance(store, (list, tuple)):
        rows: Iterable[Any] = store
    elif hasattr(store, "lessons") and callable(store.lessons):
        rows = store.lessons()
    else:
        conn = getattr(store, "conn", store)
        rows = conn.execute("SELECT id, text, evidence, created_tick FROM agent_lessons WHERE active=1 "
                            "ORDER BY id ASC").fetchall()
        rows = [dict(zip(("id", "text", "evidence", "created_tick"), tuple(r))) for r in rows]
    out = []
    for r in rows:
        if _field(r, "active", 1) in (0, False):
            continue
        out.append({"id": int(_field(r, "id")), "text": str(_field(r, "text", "") or ""),
                    "evidence": str(_field(r, "evidence", "") or ""), "created_tick": _field(r, "created_tick")})
    out.sort(key=lambda l: l["id"])
    return out


# ------------------------------------------------------------------ tagging / similarity
def tag_scores(text: str) -> dict[str, int]:
    """Distinct keyword hits per department (departments with no hit omitted)."""
    t = text or ""
    scores = {d: sum(1 for p in pats if p.search(t)) for d, pats in _COMPILED.items()}
    return {d: n for d, n in scores.items() if n}


def tag_lesson(text: str) -> set[str]:
    """Department keys a lesson is relevant to (empty set: no keyword hit, treat as general).

    Keeps every department with at least PRIMARY_SHARE of the top department's hit count."""
    scores = tag_scores(text)
    if not scores:
        return set()
    top = max(scores.values())
    return {d for d, n in scores.items() if n >= max(1, PRIMARY_SHARE * top)}


def _tokens(text: str) -> set[str]:
    toks = set()
    for tok in _TOKEN.findall((text or "").lower()):
        tok = tok.strip("-.")
        if not tok or tok in _STOP or (len(tok) < 3 and not tok.isdigit()):
            continue
        if re.fullmatch(r"[\d.]+", tok):   # bare numbers vary between restatements; ignore
            continue
        if len(tok) > 4 and tok.endswith("s") and not tok.endswith("ss"):
            tok = tok[:-1]
        toks.add(tok)
    return toks


def _similarity(a: set[str], b: set[str]) -> float:
    """Blend of Jaccard and overlap coefficient: robust when one restatement is much longer."""
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return 0.5 * inter / len(a | b) + 0.5 * inter / min(len(a), len(b))


def _tick(l: dict) -> float:
    t = l.get("created_tick")
    return float(t) if t is not None else -1.0   # seeded lessons have no tick: oldest


def _newer(a: dict, b: dict) -> bool:
    return (_tick(a), a["id"]) > (_tick(b), b["id"])


def _analyse(lessons: list[dict]) -> list[dict]:
    """Annotate each lesson with tags, near-duplicate group (by union-find) and recurrence count."""
    toks = [_tokens(l["text"]) for l in lessons]
    n = len(lessons)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    related = [0] * n
    for i in range(n):
        for j in range(i + 1, n):
            s = _similarity(toks[i], toks[j])
            if s >= RELATED_THRESHOLD:
                related[i] += 1
                related[j] += 1
            if s >= DUP_THRESHOLD:
                parent[find(i)] = find(j)
    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    out = []
    for i, l in enumerate(lessons):
        members = groups[find(i)]
        keeper = max(members, key=lambda k: (_tick(lessons[k]), lessons[k]["id"]))
        out.append(dict(l, tags=tag_lesson(l["text"]), keeper=lessons[keeper]["id"],
                        group=sorted(lessons[k]["id"] for k in members), recurrence=related[i]))
    return out


def _norm_department(department: str) -> str:
    d = (department or "").strip().lower()
    if ":" in d:
        d = SUPERVISOR_PREFIX.get(d.split(":", 1)[0], d)
    return d


# ------------------------------------------------------------------ public API
def select_lessons(store: Any, department: str, limit: int = 8) -> list[dict]:
    """Active lessons relevant to ``department``, near-duplicates merged, best first.

    Each dict: id, text, evidence, created_tick, tags (sorted list), merged_ids (older near-duplicates
    folded into this one), recurrence (how many other lessons cover the same topic), score.
    """
    lessons = _analyse(_load(store))
    if not lessons:
        return []
    dept = _norm_department(department)
    see_all = dept in ALL_DEPARTMENTS or dept not in DEPARTMENT_KEYWORDS
    # Recency is the lesson's rank by (tick, id), scaled to 0..1, so unticked seed lessons are not
    # pushed infinitely far back and a burst of lessons in one tick doesn't flatten the scale.
    order = sorted(lessons, key=lambda m: (_tick(m), m["id"]))
    rank = {m["id"]: i / max(1, len(order) - 1) for i, m in enumerate(order)}
    picked = []
    for l in lessons:
        if l["id"] != l["keeper"]:
            continue
        group = [m for m in lessons if m["id"] in l["group"]]
        tags = set().union(*(m["tags"] for m in group))
        if not see_all and tags and dept not in tags:
            continue
        recurrence = max(m["recurrence"] for m in group) + len(group) - 1
        recency = rank[l["id"]]
        # Recency dominates; a topic re-learned several times gets up to +0.6; a lesson squarely in
        # this department (no other tags) gets up to +0.4, shared lessons proportionally less.
        focus = 0.0 if see_all or not tags else 0.4 / len(tags)
        score = recency + 0.6 * min(1.0, math.log1p(recurrence) / math.log(6)) + focus
        picked.append({"id": l["id"], "text": l["text"], "evidence": l["evidence"],
                       "created_tick": l["created_tick"], "tags": sorted(tags),
                       "merged_ids": [i for i in l["group"] if i != l["id"]],
                       "recurrence": recurrence, "score": round(score, 3)})
    picked.sort(key=lambda p: (-p["score"], -p["id"]))
    return picked[:max(0, int(limit))]


def _clip(text: str, room: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= room else text[:max(0, room - 3)].rstrip() + "..."


def lessons_text(store: Any, department: str, limit: int = 8) -> str:
    """Compact digest block: header plus one '- [Lid] text' line (<= 220 chars) per lesson."""
    total = len(_load(store))
    picked = select_lessons(store, department, limit)
    label = (department or "all").upper()
    lines = [f"LESSONS FOR {label} ({len(picked)} of {total} active):"]
    for p in picked:
        prefix = f"- [L{p['id']}] "
        suffix = f" (merges {','.join('L%d' % i for i in p['merged_ids'])})" if p["merged_ids"] else ""
        room = MAX_LINE - len(prefix) - len(suffix)
        if room < 40:                       # absurdly many merged ids: drop the suffix
            suffix, room = "", MAX_LINE - len(prefix)
        lines.append(prefix + _clip(p["text"], room) + suffix)
    if not picked:
        lines.append("- none")
    return "\n".join(lines)


def stale_report(store: Any, now_tick: int, max_age: int = 1500) -> list[dict]:
    """Retirement candidates with a reason: 'superseded by Lx' or 'older than max_age, never reinforced'."""
    lessons = _analyse(_load(store))
    by_id = {l["id"]: l for l in lessons}
    out = []
    for l in lessons:
        if l["id"] != l["keeper"]:
            out.append({"id": l["id"], "reason": f"superseded by newer near-duplicate L{l['keeper']}",
                        "keeper": l["keeper"]})
            continue
        age = now_tick - (l["created_tick"] if l["created_tick"] is not None else 0)
        if age > max_age and l["recurrence"] == 0 and len(by_id[l["id"]]["group"]) == 1:
            out.append({"id": l["id"], "reason": f"age {age} > {max_age} ticks and no related lesson",
                        "keeper": None})
    return out


def stale_lessons(store: Any, now_tick: int, max_age: int = 1500) -> list[int]:
    """Ids of active lessons to consider retiring: superseded by a newer near-duplicate, or older than
    ``max_age`` ticks with no related lesson reinforcing them (seeded lessons with no tick count as tick 0)."""
    return [r["id"] for r in stale_report(store, now_tick, max_age)]
