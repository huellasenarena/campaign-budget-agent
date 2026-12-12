"""Grade the agent's output.csv and write evaluation/evaluation.md.

  .venv/bin/python code/evaluation/main.py            # grade output.csv (500 scored cases)
  .venv/bin/python code/evaluation/main.py --audit 40 # Sonnet re-judges 40 random cases (default)

Per case: hard checks (code) + Haiku judge. Verdict:
  FAIL  a hard check fails, or the judge's overall is "fail"
  WARN  a hard-check warning, or the judge reports minor issues
  PASS  otherwise
"""

import argparse
import csv
import io
import json
import random
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path

from hard_checks import DATA, check_case
from judge import CRITERIA, answer_text, evidence_packet, judge
import self_test

ROOT = Path(__file__).resolve().parents[2]
OUT_MD = Path(__file__).resolve().parent / "evaluation.md"


def verdict(hard, j):
    if any(s == "fail" for s, _, _ in hard) or j["overall"] == "fail":
        return "FAIL"
    if hard or j["overall"] == "minor_issues":
        return "WARN"
    return "PASS"


def cell(s):
    return str(s).replace("|", "/").replace("\n", " ")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--audit", type=int, default=40)
    ap.add_argument("--workers", type=int, default=16)
    args = ap.parse_args()

    reqs = {r["case_id"]: r for r in csv.DictReader(open(DATA / "marketing_requests.csv", encoding="utf-8"))}
    rows = list(csv.DictReader(open(ROOT / "output.csv", encoding="utf-8")))
    missing = sorted(set(reqs) - {r["case_id"] for r in rows})

    # Layer 3 first: the grader must pass its own test before its verdicts mean anything.
    buf = io.StringIO()
    with redirect_stdout(buf):
        grader_ok = self_test.main()
    print(buf.getvalue())

    # Layer 1 (main thread: SQLite) and judge prompts.
    hard = {r["case_id"]: check_case(reqs[r["case_id"]], r) for r in rows}
    jobs = [(r["case_id"], evidence_packet(reqs[r["case_id"]]), answer_text(r)) for r in rows]
    audit_ids = set(random.Random(7).sample(sorted(hard), min(args.audit, len(hard))))

    # Layer 2 in parallel.
    def run(job, which):
        try:
            return job[0], judge(*job, which=which)
        except Exception as e:
            return job[0], e

    with ThreadPoolExecutor(args.workers) as ex:
        haiku = dict(ex.map(lambda j: run(j, "haiku"), jobs))
        sonnet = dict(ex.map(lambda j: run(j, "sonnet"), [j for j in jobs if j[0] in audit_ids]))
    errors = {k: v for d in (haiku, sonnet) for k, v in d.items() if isinstance(v, Exception)}
    for k, e in errors.items():
        print("judge error", k, e, file=sys.stderr)

    verdicts = {cid: verdict(hard[cid], haiku[cid]["output"]) if cid not in errors else "ERROR" for cid in hard}
    counts = Counter(verdicts.values())

    # Agreement between the cheap judge and the stronger one.
    agree_overall, agree_crit, n_audit = 0, Counter(), 0
    disagreements = []
    for cid in sorted(audit_ids):
        if cid in errors:
            continue
        h, s = haiku[cid]["output"], sonnet[cid]["output"]
        n_audit += 1
        agree_overall += h["overall"] == s["overall"]
        for c in CRITERIA:
            agree_crit[c] += h[c]["verdict"] == s[c]["verdict"]
        if h["overall"] != s["overall"]:
            disagreements.append((cid, h["overall"], s["overall"], s["summary"]))

    crit_fail = Counter(c for cid in hard if cid not in errors for c in CRITERIA
                        if haiku[cid]["output"][c]["verdict"] == "fail")
    hard_counts = Counter((s, c) for f in hard.values() for s, c, _ in f)
    usage = {w: [d[cid]["usage"] for cid in d if not isinstance(d[cid], Exception)]
             for w, d in (("haiku", haiku), ("sonnet", sonnet))}

    md = ["# Evaluation of the campaign planner", "",
          f"Graded `output.csv`: {len(rows)} rows for {len(reqs)} scored requests"
          + (f"; missing: {', '.join(missing)}" if missing else "; every case ID present") + ".", "",
          "## How the grader works", "",
          "1. **Hard checks (code).** Written separately from the agent, straight from the contest rules: budget "
          "arithmetic, eligibility, scope and ad caps, confirmed evidence for every funded ad, secondary limit, "
          "cutoff dates and existence of every cited source, recomputed metrics, test-budget flags, and budget "
          "left unspent while a qualified placement had room.",
          "2. **AI judge (Claude Haiku 5.5).** Sees the request and the raw evidence at the cutoff (built from the "
          "database, not from the agent's prompt) and grades five criteria: answers the question, requested items "
          "present, claims supported by evidence, written constraints respected, test design.",
          "3. **Testing the grader.** The contest answer key must pass every hard check, and deliberately broken "
          "answers must be caught. A stronger judge (Claude Sonnet 5.5) re-grades a random sample to measure how "
          "far the cheap judge can be trusted.", "",
          "Verdict: **FAIL** if a hard check fails or the judge's overall is fail; **WARN** for a hard-check "
          "warning or minor issues; else **PASS**.", "",
          "## Grader self-test", "", "```", buf.getvalue().strip(), "```",
          "", f"Self-test {'passed' if grader_ok else 'FAILED'}.", "",
          "## Results", "",
          f"| verdict | cases |", "|---|---|",
          *[f"| {k} | {counts.get(k, 0)} |" for k in ["PASS", "WARN", "FAIL", "ERROR"] if counts.get(k)], "",
          "Hard-check findings on output.csv: " + (", ".join(f"{c} ({s}) x{n}" for (s, c), n in hard_counts.most_common())
                                                   or "none") + ".", "",
          "Judge criterion failures (Haiku, all cases):", "",
          "| criterion | cases failed |", "|---|---|",
          *[f"| {c} | {crit_fail.get(c, 0)} |" for c in CRITERIA], "",
          "## Judge agreement (Haiku vs Sonnet)", "",
          f"Random sample of {n_audit} cases (seed 7). Overall verdict agreement: "
          f"**{agree_overall}/{n_audit} ({100 * agree_overall / max(n_audit, 1):.0f}%)**.", "",
          "| criterion | agreement |", "|---|---|",
          *[f"| {c} | {agree_crit[c]}/{n_audit} |" for c in CRITERIA], ""]
    if disagreements:
        md += ["Cases where the judges disagree on the overall verdict:", "",
               "| case | Haiku | Sonnet | Sonnet's summary |", "|---|---|---|---|",
               *[f"| {c} | {h} | {s} | {cell(t)} |" for c, h, s, t in disagreements], ""]
    md += ["## Judge token usage", "",
           "| judge | model | calls | input tokens | output tokens |", "|---|---|---|---|---|",
           *[f"| {w} | {('claude-haiku-5-5' if w == 'haiku' else 'claude-sonnet-5-5')} | {len(u)} | "
             f"{sum(x['input_tokens'] for x in u)} | {sum(x['output_tokens'] for x in u)} |"
             for w, u in usage.items()], "",
           "## Verdict per case", "",
           "| case_id | verdict | hard checks | judge (Haiku) | note |", "|---|---|---|---|---|"]
    for r in rows:
        cid = r["case_id"]
        h = "; ".join(f"{s}: {m}" for s, _, m in hard[cid]) or "all pass"
        if cid in errors:
            md.append(f"| {cid} | ERROR | {cell(h)} | error | {cell(errors[cid])} |")
            continue
        j = haiku[cid]["output"]
        fails = [c for c in CRITERIA if j[c]["verdict"] == "fail"]
        note = j["summary"] if not fails else " ".join(f"{c}: {j[c]['note']}" for c in fails)
        md.append(f"| {cid} | {verdicts[cid]} | {cell(h)} | {j['overall']} | {cell(note)} |")
    OUT_MD.write_text("\n".join(md) + "\n", encoding="utf-8")

    print(f"verdicts: {dict(counts)}")
    print(f"judge agreement: {agree_overall}/{n_audit}; criterion failures: {dict(crit_fail)}")
    print(f"wrote {OUT_MD}")


if __name__ == "__main__":
    main()
