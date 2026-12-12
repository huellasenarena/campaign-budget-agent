"""Phase 2: the AI reads written rules; code validates and applies them.

Many requests and ad-limit notes carry rules in prose: "book at most one complete
block", "the shared cap covers ad_46 and ad_47", "placement approval requires the
Coastal Collection creative", "fund only ads with at least nine outcomes". Haiku
turns them into a small structured form. Code then checks every ID and amount
against the database (the model never picks evidence itself) and applies the
rules to the allocation.
"""

import json
import math
from pathlib import Path

from baseline import DB, build_pairs
from llm import BRIEFS, MODEL, client

CACHE = Path(__file__).resolve().parent / "traces" / "rules"

SYSTEM = """You read a marketing client's request and the ad limit notes, and extract only the
written rules that restrict which ads can be funded or how much. Code will apply them.
Return empty lists and nulls when the text states no such rule. Do not invent rules, and do
not restate rules the data already encodes (eligibility flags, scope caps, the latest ad limit,
the secondary limit, pending results): code handles those.

Extract:
- exclusions: an ad (optionally in one scope) that must not be funded because of a written rule,
  e.g. the placement approval requires a creative element this ad lacks (check its copy, CTA and
  media file name), the placement accepts only text and this ad has a video, an ad limit note says
  availability is zero or withdrawn. Give the reason and the source (a limit ID or "question").
- caps: a dollar ceiling for one ad and/or scope stated in the question text that is stricter than
  the data (with its source).
- shared_caps: one ceiling covering several ads or scopes together. If several values are given
  with dates, use the latest one effective on or before the cutoff.
- min_confirmed_outcomes: a minimum number of confirmed outcomes an ad needs to be funded, or null.
- max_placements: the most ad/scope placements that may be funded (e.g. "one slot left",
  "choose one version"), or null.
- blocks: when the request offers fixed, indivisible bookings (signed block quotes, fixed options
  that cannot be prorated), list each option with its ad, scope and the limit ID holding its signed
  amount (or the amount from the question if no limit holds it), plus max_blocks (how many may be
  booked) and choose_by: "most_outcomes", "lowest_cost_per_outcome" or "highest_net_value",
  following what the question asks to maximize. Otherwise null.
Use only ad IDs, scope IDs and limit IDs that appear in the input."""

_id = {"type": "string"}
_nid = {"type": ["string", "null"]}
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["exclusions", "caps", "shared_caps", "min_confirmed_outcomes", "max_placements", "blocks"],
    "properties": {
        "exclusions": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                       "required": ["ad_id", "scope_id", "reason", "source"],
                       "properties": {"ad_id": _id, "scope_id": _nid, "reason": _id, "source": _id}}},
        "caps": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                 "required": ["ad_id", "scope_id", "max_usd", "source"],
                 "properties": {"ad_id": _nid, "scope_id": _nid, "max_usd": {"type": "number"}, "source": _id}}},
        "shared_caps": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                        "required": ["ad_ids", "scope_ids", "max_usd", "source"],
                        "properties": {"ad_ids": {"type": "array", "items": _id},
                                       "scope_ids": {"type": "array", "items": _id},
                                       "max_usd": {"type": "number"}, "source": _id}}},
        "min_confirmed_outcomes": {"type": ["integer", "null"]},
        "max_placements": {"type": ["integer", "null"]},
        "blocks": {"anyOf": [{"type": "null"}, {
            "type": "object", "additionalProperties": False,
            "required": ["max_blocks", "choose_by", "options"],
            "properties": {
                "max_blocks": {"type": "integer"},
                "choose_by": {"type": "string", "enum": ["most_outcomes", "lowest_cost_per_outcome", "highest_net_value"]},
                "options": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                            "required": ["ad_id", "scope_id", "limit_id", "amount_usd"],
                            "properties": {"ad_id": _id, "scope_id": _id, "limit_id": _nid,
                                           "amount_usd": {"type": ["number", "null"]}}}}}}]},
    },
}

EMPTY = {"exclusions": [], "caps": [], "shared_caps": [], "min_confirmed_outcomes": None,
         "max_placements": None, "blocks": None}


def build_prompt(req, scopes, pairs):
    L = [f"CASE {req['case_id']}  cutoff {req['as_of']}  budget ${float(req['budget_usd']):g}  objective {req['objective']}",
         "", "QUESTION:", req["question"], "", "CANDIDATE PLACEMENTS (eligible scopes):"]
    for p in pairs:
        if p.excluded_because == "scope not eligible":
            continue
        s = scopes[p.scope_id]
        L.append(f"- {p.ad_id} in {p.scope_id} ({s['region'] or s['country']}, {s['channel']}): "
                 f"{p.outcomes} outcomes for ${p.spend:g}; "
                 f"{'qualifies' if not p.excluded_because else 'already excluded: ' + p.excluded_because}")
    ads = sorted({p.ad_id for p in pairs})
    if ads:
        L += ["", "ADS:"]
        for a in DB["ads"].execute(f"select * from ads where ad_id in ({','.join('?' * len(ads))})", ads):
            L.append(f"- {a['ad_id']}: copy \"{a['ad_copy']}\" CTA \"{a['cta']}\" media {a['media_path'] or 'none (text only)'}")
    elig = [sid for sid, s in scopes.items() if s["eligible"]]
    notes = DB["ad_limits"].execute(
        f"select * from ad_limits where scope_id in ({','.join('?' * len(elig))}) and reported_on <= ? "
        f"order by scope_id, ad_id, effective_on", [*elig, req["as_of"]]).fetchall() if elig else []
    if notes:
        L += ["", "AD LIMIT NOTES (reported by the cutoff):"]
        for n in notes:
            L.append(f"- {n['limit_id']} {n['ad_id']} {n['scope_id']} max ${n['max_spend_usd']} "
                     f"effective {n['effective_on']}: {n['reason']}")
    return "\n".join(L)


def extract(req, prompt):
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / f"{req['case_id']}.json"
    if path.exists():
        cached = json.loads(path.read_text())
        if cached.get("prompt") == prompt:
            return cached
    r = client().messages.create(
        model=MODEL, max_tokens=8000, system=SYSTEM,
        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}},
        messages=[{"role": "user", "content": prompt}])
    if r.stop_reason != "end_turn":
        raise RuntimeError(f"{req['case_id']} rules: stop_reason {r.stop_reason}")
    result = {"prompt": prompt, "output": json.loads(next(b.text for b in r.content if b.type == "text")),
              "usage": {"input_tokens": r.usage.input_tokens, "output_tokens": r.usage.output_tokens}}
    path.write_text(json.dumps(result, indent=1, ensure_ascii=False))
    return result


def validate(req, scopes, pairs, rules):
    """Keep only rules whose IDs and amounts check out against the database. Returns (rules, dropped)."""
    ads = {p.ad_id for p in pairs}
    elig = {sid for sid, s in scopes.items() if s["eligible"]}
    limits = {sid: None for sid in elig}
    lim_rows = {r["limit_id"]: r for r in DB["ad_limits"].execute(
        f"select * from ad_limits where scope_id in ({','.join('?' * len(elig))}) and reported_on <= ?",
        [*elig, req["as_of"]])} if elig else {}
    dropped = []
    ok = lambda ad, sid: (ad is None or ad in ads) and (sid is None or sid in elig)
    out = dict(EMPTY)
    out["exclusions"] = [e for e in rules["exclusions"] if ok(e["ad_id"], e["scope_id"]) or dropped.append(("exclusion", e))]
    out["caps"] = [c for c in rules["caps"] if (ok(c["ad_id"], c["scope_id"]) and c["max_usd"] >= 0 and (c["ad_id"] or c["scope_id"]))
                   or dropped.append(("cap", c))]
    out["shared_caps"] = [c for c in rules["shared_caps"]
                          if (all(a in ads for a in c["ad_ids"]) and all(s in elig for s in c["scope_ids"]) and c["max_usd"] >= 0)
                          or dropped.append(("shared_cap", c))]
    out["min_confirmed_outcomes"] = rules["min_confirmed_outcomes"]
    out["max_placements"] = rules["max_placements"] if (rules["max_placements"] or 0) >= 1 else None
    b = rules["blocks"]
    if b:
        opts = []
        for o in b["options"]:
            if not ok(o["ad_id"], o["scope_id"]):
                dropped.append(("block", o)); continue
            if o["limit_id"]:
                row = lim_rows.get(o["limit_id"])
                if not row or row["ad_id"] != o["ad_id"] or row["scope_id"] != o["scope_id"]:
                    dropped.append(("block", o)); continue
                amount = row["max_spend_usd"]  # code reads the signed amount, not the model
            else:
                amount = o["amount_usd"]
            if amount is None or amount <= 0:
                dropped.append(("block", o)); continue
            opts.append({**o, "amount_usd": amount})
        if opts:
            out["blocks"] = {"max_blocks": max(1, b["max_blocks"]), "choose_by": b["choose_by"], "options": opts}
    return out, dropped


def unfunded_reason(left, room, cap, p, shared):
    """Why a qualified ad got $0, stated precisely so the writer can't guess."""
    if left < 1:
        return "the budget was used up by ads with a better primary metric"
    if room < 1:
        return f"the {p.scope_id} scope cap was used up by ads with a better primary metric"
    if shared and cap < 1:
        return "the shared cap was used up by ads with a better primary metric"
    if cap < 1:
        return f"its ad cap is ${max(cap, 0):g}"
    return "less than $1 of room left"


def allocate_with_rules(req, rules):
    """The baseline allocator, plus the validated written rules."""
    scopes, pairs = build_pairs(req)
    budget, left = float(req["budget_usd"]), float(req["budget_usd"])

    for p in pairs:
        if p.excluded_because:
            continue
        for e in rules["exclusions"]:
            if e["ad_id"] == p.ad_id and e["scope_id"] in (None, p.scope_id):
                p.excluded_because = f"written rule ({e['source']}): {e['reason']}"
        if rules["min_confirmed_outcomes"] and p.outcomes < rules["min_confirmed_outcomes"] and not p.excluded_because:
            p.excluded_because = f"fewer than {rules['min_confirmed_outcomes']} confirmed outcomes (written rule)"
    qualified = [p for p in pairs if not p.excluded_because]

    if rules["blocks"]:
        # Fixed, indivisible bookings: score each option, book the best whole blocks only.
        b = rules["blocks"]
        value = float(req["outcome_value_usd"] or 0) - float(req["incentive_cost_usd"] or 0)
        scored = []
        for o in b["options"]:
            p = next((p for p in qualified if p.ad_id == o["ad_id"] and p.scope_id == o["scope_id"]), None)
            if not p:
                continue
            projected = math.floor(o["amount_usd"] / p.spend * p.outcomes)
            key = {"most_outcomes": -projected,
                   "lowest_cost_per_outcome": p.spend / p.outcomes,
                   "highest_net_value": -(projected * value - o["amount_usd"])}[b["choose_by"]]
            scored.append((key, o, p, projected))
        booked = 0
        room = {sid: (s["max_spend_usd"] if s["max_spend_usd"] is not None else math.inf) for sid, s in scopes.items()}
        for _, o, p, projected in sorted(scored, key=lambda t: t[0]):
            cap = p.ad_limit if p.ad_limit is not None else math.inf
            if o["amount_usd"] > min(cap, room[p.scope_id]) + 0.01:
                p.excluded_because = p.excluded_because or (
                    f"fixed block ${o['amount_usd']:g} exceeds its cap (ad ${cap:g}, scope ${room[p.scope_id]:g})")
                continue
            if booked < b["max_blocks"] and o["amount_usd"] <= left and not p.allocation:
                room[p.scope_id] -= o["amount_usd"]
                p.allocation = int(o["amount_usd"]) if float(o["amount_usd"]).is_integer() else o["amount_usd"]
                p.projected_outcomes = projected
                left -= o["amount_usd"]
                booked += 1
        for p in qualified:
            if not p.allocation:
                p.excluded_because = p.excluded_because or "not the chosen fixed block"
        return scopes, pairs, left

    room = {sid: (s["max_spend_usd"] if s["max_spend_usd"] is not None else math.inf) for sid, s in scopes.items()}
    shared = [dict(c, used=0.0) for c in rules["shared_caps"]]
    funded = 0
    for p in sorted(qualified, key=lambda p: p.cost_per_outcome):
        if rules["max_placements"] and funded >= rules["max_placements"]:
            p.excluded_because = f"only {rules['max_placements']} placement(s) allowed (written rule)"
            continue
        cap = p.ad_limit if p.ad_limit is not None else math.inf
        for c in rules["caps"]:
            if c["ad_id"] in (None, p.ad_id) and c["scope_id"] in (None, p.scope_id):
                cap = min(cap, c["max_usd"])
        applicable = [c for c in shared if (not c["ad_ids"] or p.ad_id in c["ad_ids"])
                      and (not c["scope_ids"] or p.scope_id in c["scope_ids"])]
        for c in applicable:
            cap = min(cap, c["max_usd"] - c["used"])
        amount = math.floor(min(left, room[p.scope_id], cap))
        if amount > 0:
            p.allocation = amount
            left -= amount
            room[p.scope_id] -= amount
            for c in applicable:
                c["used"] += amount
            funded += 1
        else:
            p.unfunded_reason = unfunded_reason(left, room[p.scope_id], cap, p, applicable)
        if p.allocation and cap < math.inf and amount + 1 <= min(left + amount, room[p.scope_id] + amount):
            p.unfunded_reason = f"funded only up to its cap (${cap:g})"
    return scopes, pairs, left
