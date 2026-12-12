"""Layer 1 of the grader: rule checks with one right answer.

Written separately from the agent (it imports nothing from code/), straight from
the contest rules, so a logic error in the agent is not silently shared here.
Each check returns a list of findings: (severity, check_name, message).
severity is "fail" (breaks a rule) or "warn" (suspicious, may be legitimate).
"""

import os
import json
import sqlite3
from collections import defaultdict
from pathlib import Path

DATA = Path(os.environ.get("ORCHESTRATE_DATASET", Path(__file__).resolve().parents[2] / "dataset"))


def _connect():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    for name in ["case_scopes", "ads", "delivery_report", "outcome_reports", "secondary_reports",
                 "ad_limits", "ab_tests", "video_segment_metrics"]:
        con.execute(f"attach database '{DATA / (name + '.sqlite')}' as {name.replace('_', '')}")
    return con


DB = _connect()


def q(sql, *args):
    return DB.execute(sql, args).fetchall()


def q1(sql, *args):
    return DB.execute(sql, args).fetchone()


def _ops(op):
    return {"<=": lambda a, b: a <= b, ">=": lambda a, b: a >= b,
            "<": lambda a, b: a < b, ">": lambda a, b: a > b}[op]


def latest_report(table, delivery_id, field, value, as_of):
    return q1(f"select * from {table} where delivery_id=? and {field}=? and reported_on<=? "
              f"order by reported_on desc limit 1", delivery_id, value, as_of)


def deliveries(ad_id, scope_id, as_of):
    return q("select * from deliveryreport.delivery_report where ad_id=? and scope_id=? and delivery_date<=?",
             ad_id, scope_id, as_of)


def confirmed_evidence(req, delivery_id):
    """(outcomes, secondary_rate) if both are confirmed by the cutoff, else None for the missing part."""
    o = latest_report("outcomereports.outcome_reports", delivery_id, "event", req["success_event"], req["as_of"])
    s = latest_report("secondaryreports.secondary_reports", delivery_id, "metric", req["secondary_metric"], req["as_of"])
    outcomes = o["count"] if o and o["count"] is not None else None
    rate = 100 * s["numerator"] / s["denominator"] if s and s["numerator"] is not None and s["denominator"] else None
    return outcomes, rate


def active_ad_limit(ad_id, scope_id, as_of):
    return q1("select * from adlimits.ad_limits where ad_id=? and scope_id=? and effective_on<=? and reported_on<=? "
              "order by effective_on desc, reported_on desc limit 1", ad_id, scope_id, as_of, as_of)


# --- where a cited source ID lives, and its date -------------------------------------------
SOURCES = {
    "scope": ("select scope_id as id, case_id, null as day from casescopes.case_scopes where scope_id=?"),
    "delivery": ("select d.delivery_id as id, c.case_id, d.delivery_date as day from deliveryreport.delivery_report d "
                 "join casescopes.case_scopes c using(scope_id) where d.delivery_id=?"),
    "outcome-report": ("select r.report_id as id, c.case_id, r.reported_on as day from outcomereports.outcome_reports r "
                       "join deliveryreport.delivery_report d using(delivery_id) join casescopes.case_scopes c using(scope_id) "
                       "where r.report_id=?"),
    "secondary-report": ("select r.report_id as id, c.case_id, r.reported_on as day from secondaryreports.secondary_reports r "
                         "join deliveryreport.delivery_report d using(delivery_id) join casescopes.case_scopes c using(scope_id) "
                         "where r.report_id=?"),
    "ad-limit": ("select l.limit_id as id, c.case_id, l.reported_on as day from adlimits.ad_limits l "
                 "join casescopes.case_scopes c using(scope_id) where l.limit_id=?"),
    "ab-test": ("select t.comparison_id as id, c.case_id, t.reported_on as day from abtests.ab_tests t "
                "join deliveryreport.delivery_report d using(delivery_id) join casescopes.case_scopes c using(scope_id) "
                "where t.comparison_id=?"),
    "video-segment": ("select v.segment_report_id as id, c.case_id, v.reported_on as day "
                      "from videosegmentmetrics.video_segment_metrics v join deliveryreport.delivery_report d using(delivery_id) "
                      "join casescopes.case_scopes c using(scope_id) where v.segment_report_id=?"),
    "ad": ("select ad_id as id, null as case_id, null as day from ads.ads where ad_id=?"),
}


def check_case(req, row):
    """All hard checks for one case. Returns a list of (severity, check, message)."""
    F = []
    cid, as_of, budget = req["case_id"], req["as_of"], float(req["budget_usd"])
    op, limit = _ops(req["secondary_operator"]), float(req["secondary_limit_pct"])

    try:
        allocs = json.loads(row["allocations_json"])
        cols = {k: json.loads(row[k]) for k in row if k.endswith("_json")}
        unalloc = float(row["unallocated_budget_usd"])
    except (ValueError, TypeError) as e:
        return [("fail", "format", f"unparseable cell: {e}")]
    for k, v in cols.items():
        if not isinstance(v, list):
            F.append(("fail", "format", f"{k} is not an array"))

    # Budget arithmetic
    total = sum(float(a.get("allocation_usd", 0)) for a in allocs)
    if abs(total + unalloc - budget) > 0.01:
        F.append(("fail", "budget", f"allocations {total:g} + unallocated {unalloc:g} != budget {budget:g}"))
    if total > budget + 0.01:
        F.append(("fail", "budget", f"allocated {total:g} exceeds budget {budget:g}"))
    if unalloc < -0.01:
        F.append(("fail", "budget", "negative unallocated budget"))

    # Each funded placement
    per_scope = defaultdict(float)
    per_pair = defaultdict(float)
    seen = set()
    for a in allocs:
        ad, sid, amt = a.get("ad_variant_id"), (a.get("scope") or {}).get("scope_id"), float(a.get("allocation_usd", 0))
        tag = f"{ad}@{sid}"
        if (ad, sid) in seen:
            F.append(("warn", "duplicate", f"{tag} funded in more than one entry"))
        seen.add((ad, sid))
        if amt <= 0:
            F.append(("warn", "format", f"{tag} has a non-positive amount"))
        scope = q1("select * from casescopes.case_scopes where scope_id=?", sid)
        if not scope or scope["case_id"] != cid:
            F.append(("fail", "eligibility", f"{tag}: scope does not belong to {cid}"))
            continue
        if not scope["eligible"]:
            F.append(("fail", "eligibility", f"{tag}: scope is not eligible"))
        ad_row = q1("select * from ads.ads where ad_id=?", ad)
        if not ad_row or ad_row["campaign_id"] != req["campaign_id"] or ad_row["ad_source"] != "campaign":
            F.append(("fail", "eligibility", f"{tag}: not one of the client's own campaign ads"))
        per_scope[sid] += amt
        per_pair[(ad, sid)] += amt

        lim = active_ad_limit(ad, sid, as_of)
        if lim and lim["max_spend_usd"] is not None and amt > lim["max_spend_usd"] + 0.01:
            F.append(("fail", "ad_cap", f"{tag}: ${amt:g} over ad limit ${lim['max_spend_usd']:g} ({lim['limit_id']})"))

        dels = deliveries(ad, sid, as_of)
        if not dels:
            F.append(("fail", "evidence", f"{tag}: no delivery of this ad in this scope by the cutoff"))
            continue
        ev = [confirmed_evidence(req, d["delivery_id"]) for d in dels]
        if not any(o is not None and o > 0 for o, _ in ev):
            F.append(("fail", "evidence", f"{tag}: no confirmed qualifying outcomes by the cutoff"))
        if not any(r is not None for _, r in ev):
            F.append(("fail", "secondary", f"{tag}: secondary metric not confirmed by the cutoff"))
        elif not any(r is not None and op(r, limit) for _, r in ev):
            F.append(("fail", "secondary", f"{tag}: secondary fails {req['secondary_operator']} {limit:g}%"))

    for sid, amt in per_scope.items():
        cap = q1("select max_spend_usd from casescopes.case_scopes where scope_id=?", sid)[0]
        if cap is not None and amt > cap + 0.01:
            F.append(("fail", "scope_cap", f"{sid}: ${amt:g} over scope cap ${cap:g}"))

    # Money left on the table: unallocated budget while a qualified placement still has room.
    if unalloc >= 1:
        for s in q("select * from casescopes.case_scopes where case_id=? and eligible=1", cid):
            room = (s["max_spend_usd"] if s["max_spend_usd"] is not None else float("inf")) - per_scope.get(s["scope_id"], 0)
            if room < 1:
                continue
            for d in q("select * from deliveryreport.delivery_report where scope_id=? and delivery_date<=?", s["scope_id"], as_of):
                ad_row = q1("select * from ads.ads where ad_id=?", d["ad_id"])
                if not ad_row or ad_row["ad_source"] != "campaign":
                    continue
                o, r = confirmed_evidence(req, d["delivery_id"])
                lim = active_ad_limit(d["ad_id"], s["scope_id"], as_of)
                cap = lim["max_spend_usd"] if lim and lim["max_spend_usd"] is not None else float("inf")
                pair_room = min(room, cap - per_pair.get((d["ad_id"], s["scope_id"]), 0))
                if o and r is not None and op(r, limit) and pair_room >= 1:
                    F.append(("warn", "unused_budget", f"${unalloc:g} unallocated but {d['ad_id']}@{s['scope_id']} qualifies and has room"))

    # Cited sources: they must exist, belong to this case, and be dated by the cutoff.
    for ref in cols.get("evidence_refs_json", []):
        src = str(ref.get("source_id", ""))
        if src == cid:
            continue
        kind = src.rsplit("_", 1)[0]
        if kind not in SOURCES:
            F.append(("warn", "citation", f"unknown source type {src}"))
            continue
        rec = q1(SOURCES[kind], src)
        if not rec:
            F.append(("fail", "citation", f"{src} does not exist"))
        elif rec["case_id"] and rec["case_id"] != cid and kind != "ab-test":
            F.append(("warn", "citation", f"{src} belongs to {rec['case_id']}, not {cid}"))
        elif rec["day"] and rec["day"] > as_of:
            F.append(("fail", "cutoff", f"{src} is dated {rec['day']}, after the {as_of} cutoff"))

    # Decision metrics: recompute the primary value and the limit check.
    for m in cols.get("decision_metrics_json", []):
        ad, sid = m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id")
        sec = m.get("secondary") or {}
        if sec.get("value") is not None and sec.get("meets_limit") is not None:
            if op(float(sec["value"]), limit) != sec["meets_limit"]:
                F.append(("fail", "metrics", f"{ad}@{sid}: meets_limit contradicts value {sec['value']}"))
        prim = m.get("primary") or {}
        if prim.get("value") is None:
            continue
        candidates = []
        for d in deliveries(ad, sid, as_of):
            o, _ = confirmed_evidence(req, d["delivery_id"])
            if not o:
                continue
            if req["objective"] == "cost_per_outcome":
                candidates.append(d["spend_usd"] / o)
            elif req["objective"] == "max_confirmed_outcomes":
                candidates.append(o)
            else:
                v = float(req["outcome_value_usd"] or 0) - float(req["incentive_cost_usd"] or 0)
                candidates.append(o * v - d["spend_usd"])
        if candidates and not any(abs(c - float(prim["value"])) <= 0.011 for c in candidates):
            F.append(("fail", "metrics", f"{ad}@{sid}: primary {prim['value']} does not recompute ({candidates[0]:.2f})"))

    # Proposed tests: the affordability flag must follow from the numbers.
    for c in cols.get("comparisons_json", []):
        if c.get("status") == "proposed" and c.get("estimated_cost_usd") is not None:
            avail = c.get("available_for_test_usd")
            if avail is not None and c.get("fits_budget") is not None:
                if (float(c["estimated_cost_usd"]) <= float(avail)) != c["fits_budget"]:
                    F.append(("fail", "test_budget", "fits_budget contradicts estimated cost vs available"))
                if abs(float(avail) - unalloc) > 0.01:
                    F.append(("warn", "test_budget", f"available_for_test {avail} differs from unallocated {unalloc:g}"))
    return F
