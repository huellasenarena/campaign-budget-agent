"""Write evaluation/usage_report.md from the recorded usage of every model call.

The agent caches each call's prompt, output and token usage on disk (code/cache/),
so the report covers exactly the calls whose results are in the submitted output.csv.
"""

import os
import csv
import json
from pathlib import Path

CODE = Path(__file__).resolve().parents[1]
DATA = Path(os.environ.get("ORCHESTRATE_DATASET", CODE.parent / "dataset"))
OUT = Path(__file__).resolve().parent / "usage_report.md"

# USD per million tokens (input, output), Anthropic list prices, prompts under 100K tokens.
PRICES = {"claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-5": (2.00, 10.00)}


def load(folder, ids, default_model):
    calls = []
    for cid in ids:
        p = CODE / "traces" / folder / f"{cid}.json"
        if p.exists():
            d = json.loads(p.read_text())
            calls.append((d.get("model", default_model), d["usage"]))
    return calls


def row(label, model, calls):
    i = sum(u["input_tokens"] for _, u in calls)
    o = sum(u["output_tokens"] for _, u in calls)
    pi, po = PRICES[model]
    return label, model, len(calls), i, o, i / 1e6 * pi + o / 1e6 * po


def main():
    ids = [r["case_id"] for r in csv.DictReader(open(DATA / "marketing_requests.csv", encoding="utf-8"))]
    n = len(ids)
    agent = [row("rule reading (phase 2)", "claude-haiku-5-5", load("rules", ids, "claude-haiku-5-5")),
             row("plan writing", "claude-haiku-5-5", load("writing", ids, "claude-haiku-5-5"))]
    judge_h = load("judge/haiku", ids, "claude-haiku-5-5")
    judge_s = load("judge/sonnet", ids, "claude-sonnet-5-5")
    evaluator = [row("judge, all cases", "claude-haiku-5-5", judge_h),
                 row("judge audit, random sample", "claude-sonnet-5-5", judge_s)]

    def table(rows):
        out = ["| step | model | calls | input tokens | output tokens | total tokens | est. cost (USD) |",
               "|---|---|---|---|---|---|---|"]
        for label, model, c, i, o, cost in rows:
            out.append(f"| {label} | {model} | {c} | {i:,} | {o:,} | {i + o:,} | ${cost:.3f} |")
        c, i, o, cost = (sum(r[k] for r in rows) for k in (2, 3, 4, 5))
        out.append(f"| **total** | | **{c}** | **{i:,}** | **{o:,}** | **{i + o:,}** | **${cost:.3f}** |")
        return out, c, i, o, cost

    a_tab, a_calls, a_in, a_out, a_cost = table(agent)
    e_tab, e_calls, e_in, e_out, e_cost = table(evaluator)
    md = ["# Token usage and cost", "",
          f"Run: the full scored dataset, {n} requests (`dataset/marketing_requests.csv`), "
          "the run that produced the submitted `output.csv`.", "",
          "Provider: Anthropic. Models: Claude Haiku 5.5 (`claude-haiku-5-5`) for the agent and the main judge; "
          "Claude Sonnet 5.5 (`claude-sonnet-5-5`) for the judge audit. Prices used: Haiku 5.5 $0.10 / $0.50 and "
          "Sonnet 5.5 $2.00 / $10.00 per million input / output tokens (list prices for prompts under 100K tokens). "
          "Output tokens include the model's internal reasoning.", "",
          "## Agent (produces output.csv)", "", *a_tab, "",
          f"- Average per request: {(a_in + a_out) / n:,.0f} tokens ({a_in / n:,.0f} in, {a_out / n:,.0f} out), "
          f"{a_calls / n:.0f} model calls.",
          f"- Estimated cost: ${a_cost:.3f} total, ${a_cost / n:.5f} per request.", "",
          "## Evaluator (produces evaluation.md)", "", *e_tab, "",
          f"- Average per graded request: {(e_in + e_out) / n:,.0f} tokens; estimated ${e_cost / n:.5f} per request.", "",
          "## Overall", "",
          f"Agent + evaluator: {a_calls + e_calls:,} calls, {a_in + e_in:,} input and {a_out + e_out:,} output tokens "
          f"({a_in + e_in + a_out + e_out:,} total), estimated **${a_cost + e_cost:.2f}** "
          f"(${(a_cost + e_cost) / n:.4f} per request).", "",
          "## Notes", "",
          "- Each call's prompt, output and usage are saved in `traces/`. A rerun "
          "with unchanged prompts reuses them and makes no new calls; the numbers above are the tokens of the "
          "calls whose results are in the submitted files.",
          "- Development runs (37 sample requests, earlier iterations of the full run, and earlier grader runs) "
          "are not included. In total, development and final runs together cost about $5.50.", ""]
    OUT.write_text("\n".join(md), encoding="utf-8")
    print("\n".join(md))


if __name__ == "__main__":
    main()
