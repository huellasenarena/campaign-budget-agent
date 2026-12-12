"""Baseline allocator: no AI model, just the rule we traced by hand on case_01.

For one request:
  1. Candidates = (ad, scope) pairs: a campaign ad that ran in one of the
     case's eligible scopes.
  2. For each pair, take the latest outcome report and the latest secondary
     report published on or before as_of.
  3. Keep the pair only if both are confirmed (a real count, not pending),
     outcomes > 0, and the secondary rate passes the client's limit.
  4. Rank pairs by cost per outcome (cheapest first).
  5. Fill each pair with min(budget left, scope room left, ad limit),
     in whole dollars.
  6. Whatever is left is unallocated.
"""

import os
import csv
import json
import math
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

DATA = Path(os.environ.get("ORCHESTRATE_DATASET", Path(__file__).resolve().parent.parent / "dataset"))


def _db(name):
    con = sqlite3.connect(DATA / f"{name}.sqlite")
    con.row_factory = sqlite3.Row
    return con


DB = {n: _db(n) for n in [
    "case_scopes", "ads", "delivery_report", "outcome_reports",
    "secondary_reports", "ad_limits",
]}


@dataclass
class Pair:
    """One box of the grid: an ad in a scope, with the numbers behind it."""
    ad_id: str
    scope_id: str
    delivery_id: str
    spend: float
    outcomes: int | None = None
    outcome_report: str | None = None
    sec_num: int | None = None
    sec_den: int | None = None
    sec_report: str | None = None
    sec_settles_on: str | None = None
    ad_limit: float | None = None
    ad_limit_id: str | None = None
    excluded_because: str | None = None
    allocation: int = 0
    projected_outcomes: int | None = None
    unfunded_reason: str | None = None

    @property
    def cost_per_outcome(self):
        return self.spend / self.outcomes if self.outcomes else None

    @property
    def sec_rate(self):
        if self.sec_num is None or not self.sec_den:
            return None
        return 100 * self.sec_num / self.sec_den


def passes(rate, op, limit):
    return {"<=": rate <= limit, ">=": rate >= limit,
            "<": rate < limit, ">": rate > limit}[op]


def latest(rows, as_of):
    """Latest row published on or before the cutoff, or None."""
    rows = [r for r in rows if r["reported_on"] <= as_of]
    return max(rows, key=lambda r: r["reported_on"]) if rows else None


def build_pairs(req):
    as_of = req["as_of"]
    scopes = {r["scope_id"]: r for r in DB["case_scopes"].execute(
        "select * from case_scopes where case_id=?", (req["case_id"],))}
    campaign_ads = {r["ad_id"] for r in DB["ads"].execute(
        "select ad_id from ads where campaign_id=? and ad_source='campaign'",
        (req["campaign_id"],))}

    pairs = []
    for scope_id, scope in scopes.items():
        deliveries = DB["delivery_report"].execute(
            "select * from delivery_report where scope_id=? and delivery_date<=?",
            (scope_id, as_of)).fetchall()
        for d in deliveries:
            if d["ad_id"] not in campaign_ads:
                continue
            p = Pair(d["ad_id"], scope_id, d["delivery_id"], d["spend_usd"])
            pairs.append(p)

            if not scope["eligible"]:
                p.excluded_because = "scope not eligible"
                continue

            o = latest(DB["outcome_reports"].execute(
                "select * from outcome_reports where delivery_id=? and event=?",
                (d["delivery_id"], req["success_event"])).fetchall(), as_of)
            if o:
                p.outcomes, p.outcome_report = o["count"], o["report_id"]

            s = latest(DB["secondary_reports"].execute(
                "select * from secondary_reports where delivery_id=? and metric=?",
                (d["delivery_id"], req["secondary_metric"])).fetchall(), as_of)
            if s:
                p.sec_num, p.sec_den = s["numerator"], s["denominator"]
                p.sec_report, p.sec_settles_on = s["report_id"], s["settles_on"]

            lim = latest([r for r in DB["ad_limits"].execute(
                "select * from ad_limits where scope_id=? and ad_id=?",
                (scope_id, d["ad_id"])).fetchall()
                if r["effective_on"] <= as_of], as_of)
            if lim and lim["max_spend_usd"] is not None:
                p.ad_limit, p.ad_limit_id = lim["max_spend_usd"], lim["limit_id"]

            if p.outcomes is None:
                p.excluded_because = "no confirmed outcome by cutoff"
            elif p.outcomes == 0:
                p.excluded_because = "zero outcomes"
            elif p.sec_rate is None:
                p.excluded_because = "secondary pending or missing"
            elif not passes(p.sec_rate, req["secondary_operator"],
                            float(req["secondary_limit_pct"])):
                p.excluded_because = (f"secondary {p.sec_rate:.1f}% fails "
                                      f"{req['secondary_operator']} {req['secondary_limit_pct']}%")
    return scopes, pairs


def allocate(req):
    scopes, pairs = build_pairs(req)
    budget = float(req["budget_usd"])
    room = {sid: (s["max_spend_usd"] if s["max_spend_usd"] is not None else math.inf)
            for sid, s in scopes.items()}
    left = budget
    for p in sorted((p for p in pairs if not p.excluded_because),
                    key=lambda p: p.cost_per_outcome):
        cap = p.ad_limit if p.ad_limit is not None else math.inf
        amount = math.floor(min(left, room[p.scope_id], cap))
        if amount > 0:
            p.allocation = amount
            left -= amount
            room[p.scope_id] -= amount
    return pairs, left


def allocations_json(pairs):
    return [{"ad_variant_id": p.ad_id, "scope": {"scope_id": p.scope_id},
             "allocation_usd": p.allocation} for p in pairs if p.allocation]


def explain(req):
    """Print the walkthrough for one case, like we did by hand."""
    pairs, left = allocate(req)
    print(f"{req['case_id']}  budget ${req['budget_usd']}  as_of {req['as_of']}  "
          f"limit: {req['secondary_metric']} {req['secondary_operator']} "
          f"{req['secondary_limit_pct']}%")
    for p in pairs:
        cpo = f"${p.cost_per_outcome:.2f}/outcome" if p.cost_per_outcome else "no cost/outcome"
        sec = f"{p.sec_rate:.1f}%" if p.sec_rate is not None else "pending/missing"
        cap = f" ad cap ${p.ad_limit:g}" if p.ad_limit is not None else ""
        status = f"OUT: {p.excluded_because}" if p.excluded_because else f"GETS ${p.allocation}"
        print(f"  {p.ad_id:7} {p.scope_id:10} {cpo:20} secondary {sec:16}{cap:14}  {status}")
    print(f"  unallocated: ${left:g}")


def load(name):
    return list(csv.DictReader(open(DATA / name, encoding="utf-8")))


if __name__ == "__main__":
    import sys
    reqs = {r["case_id"]: r for r in load("sample_marketing_requests.csv") + load("marketing_requests.csv")}
    for cid in sys.argv[1:] or ["case_01"]:
        explain(reqs[cid])
