"""Run the campaign planner on a requests file and write output.csv.

Usage:
  .venv/bin/python code/main.py                      # 500 scored requests -> output.csv
  .venv/bin/python code/main.py --samples            # 37 samples -> code/cache/sample_run.csv
  .venv/bin/python code/main.py --cases case_01 ...  # just these cases (from either file)
"""

import argparse
import csv
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from baseline import allocations_json, build_pairs, load
from columns import completed_comparisons, decision_metrics, evidence_refs, video_segments
from llm import build_prompt, write_prose
import rules as R

ROOT = Path(__file__).resolve().parent.parent
HEADER = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]


def _j(value):
    """Compact, single-line JSON for an output cell."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def rules_prompt(req):
    """Stage 1 (code): the evidence the rule reader needs."""
    scopes, pairs = build_pairs(req)
    return R.build_prompt(req, scopes, pairs)


def gather(req, extracted):
    """Stage 2 (code): validate the rules, allocate, compute metrics, build the writing prompt."""
    scopes, pairs = build_pairs(req)
    rules, dropped = R.validate(req, scopes, pairs, extracted) if extracted else (R.EMPTY, [])
    scopes, pairs, left = R.allocate_with_rules(req, rules)
    comps = completed_comparisons(req, pairs)
    segs = video_segments(req, pairs)
    prompt = build_prompt(req, scopes, pairs, left, comps, segs, rules)
    return dict(req=req, scopes=scopes, pairs=pairs, left=left, comps=comps, segs=segs, prompt=prompt,
                rules=rules, dropped=dropped)


def assemble(g, ai):
    """Combine the code's numbers with the AI's prose into one output row."""
    req, scopes, pairs, left, comps, segs = (g[k] for k in ("req", "scopes", "pairs", "left", "comps", "segs"))
    out = ai["output"]

    known = {c["comparison_id"] for c in comps}
    comparisons = [{"status": "analyzed", "comparison_id": f["comparison_id"],
                    "arms": [a["arm_id"] for c in comps if c["comparison_id"] == f["comparison_id"] for a in c["arms"]],
                    "varied": f["varied"], "held_fixed": f["held_fixed"], "finding": f["finding"]}
                   for f in out["completed_test_findings"] if f["comparison_id"] in known]
    for t in out["proposed_tests"]:
        entry = {"status": "proposed", "comparison_id": None, "arms": t["arms"], "varied": t["varied"],
                 "held_fixed": t["held_fixed"], "decision_rule": t["decision_rule"]}
        if t["estimated_cost_usd"] is not None:
            # Code, not the model, checks whether the test fits what the rollout leaves over.
            entry.update(estimated_cost_usd=t["estimated_cost_usd"], available_for_test_usd=left,
                         fits_budget=t["estimated_cost_usd"] <= left)
        comparisons.append(entry)

    return {
        "case_id": req["case_id"],
        "allocations_json": _j(allocations_json(pairs)),
        "unallocated_budget_usd": round(left, 2) if left % 1 else int(left),
        "decision_metrics_json": _j(decision_metrics(req, pairs)),
        "creative_recommendations_json": _j(out["creative_recommendations"]),
        "comparisons_json": _j(comparisons),
        "evidence_refs_json": _j(evidence_refs(req, scopes, pairs, comps, segs)),
        "rationale": out["rationale"],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", action="store_true")
    ap.add_argument("--cases", nargs="*")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--no-rules", action="store_true", help="skip phase 2 (written rules)")
    args = ap.parse_args()

    if args.cases:
        pool = {r["case_id"]: r for r in load("sample_marketing_requests.csv") + load("marketing_requests.csv")}
        reqs, dest = [pool[c] for c in args.cases], ROOT / "code" / "cache" / "selected_run.csv"
    elif args.samples:
        reqs, dest = load("sample_marketing_requests.csv"), ROOT / "code" / "cache" / "sample_run.csv"
    else:
        reqs, dest = load("marketing_requests.csv"), ROOT / "output.csv"

    # SQLite connections stay on this thread; only the AI calls run in parallel.
    rows, usage, failed = {}, [], []

    def read_rules(item):
        req, prompt = item
        try:
            return req, R.extract(req, prompt)
        except Exception as e:
            return req, e

    extracted = {}
    if not args.no_rules:
        with ThreadPoolExecutor(args.workers) as ex:
            for req, res in ex.map(read_rules, [(r, rules_prompt(r)) for r in reqs]):
                if isinstance(res, Exception):
                    print("rules failed, using none:", req["case_id"], res, file=sys.stderr)
                else:
                    extracted[req["case_id"]] = res["output"]
                    usage.append(res["usage"])
    gathered = [gather(r, extracted.get(r["case_id"])) for r in reqs]
    n_rules = sum(1 for g in gathered if g["rules"] != R.EMPTY)
    n_dropped = sum(len(g["dropped"]) for g in gathered)
    print(f"written rules applied in {n_rules} cases; {n_dropped} extracted rules failed validation", file=sys.stderr)

    def run(g):
        try:
            return g, write_prose(g["req"], g["prompt"])
        except Exception as e:  # keep going; report at the end
            return g, e

    with ThreadPoolExecutor(args.workers) as ex:
        for i, (g, ai) in enumerate(ex.map(run, gathered), 1):
            cid = g["req"]["case_id"]
            if isinstance(ai, Exception):
                failed.append((cid, repr(ai)))
            else:
                rows[cid] = assemble(g, ai)
                usage.append(ai["usage"])
            if i % 25 == 0:
                print(f"{i}/{len(reqs)} done", file=sys.stderr)

    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(dest, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=HEADER, lineterminator="\n")
        w.writeheader()
        for req in reqs:
            if req["case_id"] in rows:
                w.writerow(rows[req["case_id"]])
    tin = sum(u["input_tokens"] for u in usage)
    tout = sum(u["output_tokens"] for u in usage)
    print(f"wrote {len(rows)} rows to {dest}; {len(failed)} failed; tokens in {tin} out {tout}")
    for cid, err in failed:
        print("FAILED", cid, err)


if __name__ == "__main__":
    main()
