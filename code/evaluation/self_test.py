"""Layer 3: test the grader itself.

1. The contest's own answer key must pass every hard check.
2. Each deliberately broken answer must be caught by the check named for it.
A grader that has never caught anything proves nothing.
"""

import copy
import csv
import json

from hard_checks import DATA, check_case

REQS = {r["case_id"]: r for f in ["sample_marketing_requests.csv", "marketing_requests.csv"]
        for r in csv.DictReader(open(DATA / f, encoding="utf-8"))}
KEY = {r["case_id"]: r for r in csv.DictReader(open(DATA / "sample_output.csv", encoding="utf-8"))}


def mutate(case_id, fn):
    row = copy.deepcopy(KEY[case_id])
    cols = {k: json.loads(v) for k, v in row.items() if k.endswith("_json")}
    fn(row, cols)
    for k, v in cols.items():
        row[k] = json.dumps(v)
    return row


def alloc(ad, scope, amt):
    return {"ad_variant_id": ad, "scope": {"scope_id": scope}, "allocation_usd": amt}


# (description, case, expected check, mutation). case_01: Seattle video $110 (cap 110),
# Boston text $55 (ad cap 55, scope cap 70), $15 unallocated, Seattle text pending.
MUTATIONS = [
    ("spend the $15 leftover past Seattle's $110 cap", "case_01", "scope_cap",
     lambda r, c: (c["allocations_json"][1].update(allocation_usd=125), r.update(unallocated_budget_usd="0"))),
    ("fund the Seattle text ad whose uninstall result is pending", "case_01", "secondary",
     lambda r, c: (c["allocations_json"].append(alloc("ad_12", "scope_29", 15)), r.update(unallocated_budget_usd="0"))),
    ("fund the Boston video that fails the 10% uninstall limit", "case_01", "secondary",
     lambda r, c: (c["allocations_json"].append(alloc("ad_13", "scope_110", 15)), r.update(unallocated_budget_usd="0"))),
    ("give Boston text $60, over its $55 ad limit", "case_01", "ad_cap",
     lambda r, c: (c["allocations_json"][0].update(allocation_usd=60), r.update(unallocated_budget_usd="10"))),
    ("cite the June 8 uninstall report, after the June 5 cutoff", "case_01", "cutoff",
     lambda r, c: c["evidence_refs_json"].append({"source_id": "secondary-report_05", "detail": "0 of 28"})),
    ("cite a report that does not exist", "case_01", "citation",
     lambda r, c: c["evidence_refs_json"].append({"source_id": "outcome-report_99999", "detail": "made up"})),
    ("leftover doesn't add up to the budget", "case_01", "budget",
     lambda r, c: r.update(unallocated_budget_usd="20")),
    ("fund a scope that belongs to another case", "case_01", "eligibility",
     lambda r, c: (c["allocations_json"].append(alloc("ad_13", "scope_115", 15)), r.update(unallocated_budget_usd="0"))),
    ("misstate a cost per order ($6 -> $5)", "case_01", "metrics",
     lambda r, c: c["decision_metrics_json"][2]["primary"].update(value=5.0)),
    ("say 12% uninstalls meets a 10% limit", "case_01", "metrics",
     lambda r, c: c["decision_metrics_json"][0]["secondary"].update(meets_limit=True)),
    ("leave $15 unspent while Boston text still had room", "case_01", "unused_budget",
     lambda r, c: (c["allocations_json"][0].update(allocation_usd=40), r.update(unallocated_budget_usd="30"))),
    ("claim a $50 test fits when only $30 is left", "case_637", "test_budget",
     lambda r, c: next(x for x in c["comparisons_json"] if x["status"] == "proposed").update(fits_budget=True)),
]


def main():
    ok = True
    key_findings = {cid: check_case(REQS[cid], row) for cid, row in KEY.items()}
    fails = {cid: f for cid, f in key_findings.items() if any(s == "fail" for s, _, _ in f)}
    warns = sum(1 for f in key_findings.values() for s, _, _ in f if s == "warn")
    print(f"Answer key: {len(KEY) - len(fails)}/{len(KEY)} cases pass with no failures ({warns} warnings)")
    for cid, f in fails.items():
        ok = False
        print("  UNEXPECTED", cid, f)

    caught = 0
    for desc, cid, expect, fn in MUTATIONS:
        found = check_case(REQS[cid], mutate(cid, fn))
        hit = any(chk == expect for _, chk, _ in found)
        caught += hit
        ok &= hit
        print(f"  {'caught ' if hit else 'MISSED '} {desc}  [{expect}]")
    print(f"Broken answers caught: {caught}/{len(MUTATIONS)}")
    return ok


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)
