"""Compare the baseline's allocations to the 37 worked sample answers."""
import json
from baseline import allocate, load

expected = {r["case_id"]: r for r in load("sample_output.csv")}
ok = 0
for req in load("sample_marketing_requests.csv"):
    pairs, left = allocate(req)
    got = sorted((p.ad_id, p.scope_id, p.allocation) for p in pairs if p.allocation)
    exp_row = expected[req["case_id"]]
    exp = sorted((a["ad_variant_id"], a["scope"]["scope_id"], a["allocation_usd"])
                 for a in json.loads(exp_row["allocations_json"]))
    match = got == exp and abs(left - float(exp_row["unallocated_budget_usd"])) < 0.01
    ok += match
    if not match:
        print(f"MISMATCH {req['case_id']}\n  got      {got} unalloc {left:g}\n  expected {exp} unalloc {exp_row['unallocated_budget_usd']}")
print(f"{ok} of {len(expected)} sample cases match")
