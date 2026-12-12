"""Deterministic output columns: decision metrics, evidence refs, completed A/B tests.

Everything here is computed from the database by code. The AI never touches
these numbers; it only writes prose around them (see llm.py).
"""

import sqlite3

from baseline import DATA, DB, Pair, passes

AB = sqlite3.connect(DATA / "ab_tests.sqlite")
AB.row_factory = sqlite3.Row
SEG = sqlite3.connect(DATA / "video_segment_metrics.sqlite")
SEG.row_factory = sqlite3.Row


def _r2(x):
    return None if x is None else round(x, 2)


def primary_value(req, p: Pair):
    """The client's primary metric for one ad in one scope."""
    if not p.outcomes:
        return None
    obj = req["objective"]
    if obj == "cost_per_outcome":
        return _r2(p.spend / p.outcomes)
    if obj == "max_confirmed_outcomes":
        return p.outcomes
    if obj == "net_value":
        value = float(req["outcome_value_usd"] or 0)
        incentive = float(req["incentive_cost_usd"] or 0)
        return _r2(p.outcomes * (value - incentive) - p.spend)
    return None


def primary_status(p: Pair):
    if p.outcomes is not None:
        return "confirmed"
    return "pending" if p.outcome_report else "unavailable"


def secondary_status(p: Pair):
    if p.sec_rate is not None:
        return "confirmed"
    if p.sec_settles_on:
        return "pending"
    return "unavailable"


def decision_metrics(req, pairs):
    """One entry per ad in an eligible scope (the samples list exactly these)."""
    out = []
    unit = "count" if req["objective"] == "max_confirmed_outcomes" else "USD"
    limit = float(req["secondary_limit_pct"])
    for p in pairs:
        if p.excluded_because == "scope not eligible":
            continue
        rate = _r2(p.sec_rate)
        out.append({
            "ad_variant_id": p.ad_id,
            "scope": {"scope_id": p.scope_id},
            "spend_usd": p.spend,
            "qualifying_outcomes": p.outcomes,
            "primary": {"name": req["objective"], "value": primary_value(req, p),
                        "unit": unit, "status": primary_status(p)},
            "secondary": {
                "name": req["secondary_metric"], "value": rate, "unit": "percent",
                "status": secondary_status(p),
                "numerator": p.sec_num, "denominator": p.sec_den,
                "operator": req["secondary_operator"], "limit": limit,
                "meets_limit": None if rate is None else passes(p.sec_rate, req["secondary_operator"], limit),
            },
        })
    return out


def completed_comparisons(req, pairs):
    """Completed A/B tests whose arms ran in this case's scopes, by the cutoff."""
    by_delivery = {p.delivery_id: p for p in pairs}
    if not by_delivery:
        return []
    marks = ",".join("?" * len(by_delivery))
    rows = AB.execute(
        f"select * from ab_tests where comparison_id in "
        f"(select comparison_id from ab_tests where delivery_id in ({marks})) "
        f"and reported_on <= ? order by comparison_id, arm_id",
        [*by_delivery, req["as_of"]]).fetchall()
    tests = {}
    for r in rows:
        t = tests.setdefault(r["comparison_id"], {"comparison_id": r["comparison_id"], "arms": []})
        p = by_delivery.get(r["delivery_id"])
        t["arms"].append({
            "arm_id": r["arm_id"], "delivery_id": r["delivery_id"],
            "ad_id": p.ad_id if p else None, "scope_id": p.scope_id if p else None,
            "spend_usd": p.spend if p else None,
            "outcomes": p.outcomes if p else None,
            "primary_value": primary_value(req, p) if p else None,
            "secondary_pct": _r2(p.sec_rate) if p else None,
            "changed_element": r["changed_element"], "held_fixed": r["held_fixed"],
            "assignment": r["assignment_method"],
        })
    return list(tests.values())


def video_segments(req, pairs):
    dids = [p.delivery_id for p in pairs if p.excluded_because != "scope not eligible"]
    if not dids:
        return []
    marks = ",".join("?" * len(dids))
    return [dict(r) for r in SEG.execute(
        f"select * from video_segment_metrics where delivery_id in ({marks}) "
        f"and reported_on <= ? order by delivery_id, segment_start_ms",
        [*dids, req["as_of"]])]


def evidence_refs(req, scopes, pairs, comparisons, segments):
    refs = [{"source_id": req["case_id"],
             "detail": f"${float(req['budget_usd']):g} budget; {req['secondary_metric']} "
                       f"{req['secondary_operator']} {float(req['secondary_limit_pct']):g}%; cutoff {req['as_of']}"}]
    for sid, s in scopes.items():
        if s["eligible"] and s["max_spend_usd"] is not None:
            refs.append({"source_id": sid, "detail": f"{s['region'] or s['country']} spend limit ${s['max_spend_usd']:g}"})
    for p in pairs:
        if p.excluded_because == "scope not eligible":
            continue
        where = scopes[p.scope_id]["region"] or scopes[p.scope_id]["country"]
        refs.append({"source_id": p.delivery_id,
                     "detail": f"{p.ad_id} in {where}: ${p.spend:g} spent"})
        if p.outcome_report:
            refs.append({"source_id": p.outcome_report,
                         "detail": f"{p.ad_id} in {where}: {p.outcomes} qualifying outcomes"})
        if p.sec_report:
            detail = (f"{p.ad_id} in {where}: {p.sec_num} of {p.sec_den}"
                      if p.sec_rate is not None else
                      f"{p.ad_id} in {where}: pending, settles {p.sec_settles_on}")
            refs.append({"source_id": p.sec_report, "detail": detail})
        if p.ad_limit_id:
            refs.append({"source_id": p.ad_limit_id,
                         "detail": f"{p.ad_id} in {where} capped at ${p.ad_limit:g}"})
    for c in comparisons:
        refs.append({"source_id": c["comparison_id"],
                     "detail": "completed comparison of " + " vs ".join(a["ad_id"] or a["delivery_id"] for a in c["arms"])})
    for s in segments:
        refs.append({"source_id": s["segment_report_id"],
                     "detail": f"{s['delivery_id']} {s['segment_start_ms']/1000:g}-{s['segment_end_ms']/1000:g}s: "
                               f"{s['playbacks_at_start']}->{s['playbacks_at_end']} viewers, {s['cta_clicks']} clicks"})
    return refs
