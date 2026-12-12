"""The AI step (phase 1): Claude Haiku writes the prose around the code's numbers.

The model receives one case's evidence, already computed by code, and returns
JSON with: a rationale, creative recommendations, findings for completed A/B
tests, and proposed tests. It never changes an allocation or a metric.
"""

import json
import re
import threading
from pathlib import Path

import anthropic

from baseline import DATA, DB

MODEL = "claude-haiku-5-5"
EFFORT = "low"
CACHE = Path(__file__).resolve().parent / "traces" / "writing"

_client = None
_lock = threading.Lock()

BRIEFS = {}
for f in (DATA / "campaign_briefs").glob("*.md"):
    m = re.search(r"campaign_\d+", f.read_text(encoding="utf-8"))
    if m:
        BRIEFS[m.group(0)] = f.read_text(encoding="utf-8")

SYSTEM = """You are a marketing analyst writing the explanation for a budget plan.
Code has already decided the plan and computed every metric from the client's reports.
Treat those numbers as final: never change an allocation, a metric, or a pass/fail result.
Only use evidence shown to you, and only evidence dated on or before the cutoff.

Write:
- rationale: 3-6 plain sentences addressed to the client (never mention "code" or "the system")
  on how the plan fits the client's goal, budget and secondary limit.
  First list for yourself every explicit ask in the client's question (e.g. "explain which
  breakdown matters", "say what blocks X", "give the amount that can be committed today", "explain
  why the pending result cannot change today's booking"); the rationale must answer each one.
  For every ad that got no money, give exactly the reason shown in the plan (after EXCLUDED or
  NOT FUNDED); never call an ad "the only one that passed" unless no other ad passed.
  Say why any budget is unspent. If written rules were applied, say how they shaped the plan.
- completed_test_findings: one entry per completed A/B test listed. Say what changed between
  arms, what stayed fixed, and how both metrics moved. Use the "better on" lines as given. Credit a specific element only when the
  test isolates it.
- creative_recommendations: at most 2. Each names the ad, the element (e.g. "video opening",
  "headline", "CTA"), the change, and the evidence. Cite a timestamp (mm:ss-mm:ss), image detail
  or exact line of copy in `reference` when one informed the idea (reference holds only the
  timestamp like "00:03-00:04" or the quoted copy, nothing else), and its source ID in `source_id`.
  Use video segment drop-off and clicks to choose what to test.
- proposed_tests: at most 1, only when more evidence would change the decision or the client asks
  for a test. Base it on a funded ad in a scope where it passes the limit. State the two arms, the one thing that varies, what stays fixed, and a decision rule
  that names the primary metric and the secondary limit. If the request gives test prices, put the
  total cost of both arms plus any fees in estimated_cost_usd, else null.
Be concise. Use source IDs exactly as given."""

_str_list = {"type": "array", "items": {"type": "string"}}
_nullable_str = {"type": ["string", "null"]}
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["rationale", "completed_test_findings", "creative_recommendations", "proposed_tests"],
    "properties": {
        "rationale": {"type": "string"},
        "completed_test_findings": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["comparison_id", "varied", "held_fixed", "finding"],
            "properties": {"comparison_id": {"type": "string"}, "varied": _str_list,
                           "held_fixed": _str_list, "finding": {"type": "string"}}}},
        "creative_recommendations": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["ad_variant_id", "element", "proposed_change", "reference", "reason", "source_id"],
            "properties": {"ad_variant_id": _nullable_str, "element": {"type": "string"},
                           "proposed_change": {"type": "string"}, "reference": _nullable_str,
                           "reason": {"type": "string"}, "source_id": _nullable_str}}},
        "proposed_tests": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["arms", "varied", "held_fixed", "decision_rule", "estimated_cost_usd"],
            "properties": {"arms": _str_list, "varied": _str_list, "held_fixed": _str_list,
                           "decision_rule": {"type": "string"},
                           "estimated_cost_usd": {"type": ["number", "null"]}}}},
    },
}


def client():
    global _client
    with _lock:
        if _client is None:
            _client = anthropic.Anthropic()
    return _client


def build_prompt(req, scopes, pairs, left, comparisons, segments, rules=None):
    """A compact, plain-text evidence packet for one case."""
    L = [f"CASE {req['case_id']}  cutoff {req['as_of']}  decision deadline {req['decision_deadline']}",
         f"Budget ${float(req['budget_usd']):g}. Objective: {req['objective']}. "
         f"Success event: {req['success_event']}. Secondary limit: {req['secondary_metric']} "
         f"{req['secondary_operator']} {float(req['secondary_limit_pct']):g}%."]
    better = {"cost_per_outcome": "lower is better", "net_value": "higher is better",
              "max_confirmed_outcomes": "higher is better"}[req["objective"]]
    sec_better = "lower is better" if req["secondary_operator"].startswith("<") else "higher is better"
    L.append(f"Primary metric: {better}. Secondary metric: {sec_better}.")
    if req["outcome_value_usd"]:
        L.append(f"Value per outcome ${req['outcome_value_usd']}; incentive cost ${req['incentive_cost_usd'] or 0}.")
    L += ["", "CLIENT QUESTION:", req["question"], "", "CAMPAIGN BRIEF:",
          BRIEFS.get(req["campaign_id"], "(none)").strip(), "", "PLAN AND METRICS (computed by code, final):"]
    for p in pairs:
        s = scopes[p.scope_id]
        where = f"{s['region'] or s['country']} ({p.scope_id}, {s['channel']}, scope cap "
        where += f"${s['max_spend_usd']:g})" if s["max_spend_usd"] is not None else "none)"
        cpo = f"${p.spend / p.outcomes:.2f}/outcome" if p.outcomes else "no confirmed outcomes"
        sec = (f"{p.sec_rate:.2f}% ({p.sec_num}/{p.sec_den}, {p.sec_report})" if p.sec_rate is not None
               else f"pending until {p.sec_settles_on} ({p.sec_report})" if p.sec_settles_on else "missing")
        verdict = (f"FUNDED ${p.allocation}" + (f" as a fixed block, projected {p.projected_outcomes} outcomes"
                   if p.projected_outcomes is not None else "")) if p.allocation else \
                  f"EXCLUDED: {p.excluded_because}" if p.excluded_because else f"NOT FUNDED: {p.unfunded_reason}"
        if p.allocation and p.unfunded_reason:
            verdict += f" ({p.unfunded_reason})"
        L.append(f"- {p.ad_id} in {where}: spent ${p.spend:g} ({p.delivery_id}), {p.outcomes} outcomes "
                 f"({p.outcome_report}), {cpo}; secondary {sec}"
                 + (f"; ad cap ${p.ad_limit:g} ({p.ad_limit_id})" if p.ad_limit_id else "") + f" -> {verdict}")
    L.append(f"Unallocated: ${left:g}")
    if rules and any(rules.values()):
        L += ["", "WRITTEN RULES APPLIED (read from the request and limit notes):", json.dumps(rules)]

    ad_ids = sorted({p.ad_id for p in pairs})
    if ad_ids:
        L += ["", "ADS:"]
        for a in DB["ads"].execute(f"select * from ads where ad_id in ({','.join('?' * len(ad_ids))})", ad_ids):
            L.append(f"- {a['ad_id']}: copy \"{a['ad_copy']}\" CTA \"{a['cta']}\" media {a['media_path'] or 'none (text only)'}")

    elig = [sid for sid, s in scopes.items() if s["eligible"]]
    if elig:
        notes = DB["ad_limits"].execute(
            f"select * from ad_limits where scope_id in ({','.join('?' * len(elig))}) and reported_on <= ? "
            f"order by scope_id, ad_id, effective_on", [*elig, req["as_of"]]).fetchall()
        if notes:
            L += ["", "AD LIMIT NOTES (as reported by the cutoff):"]
            for n in notes:
                L.append(f"- {n['limit_id']} {n['ad_id']} {n['scope_id']} max ${n['max_spend_usd']} "
                         f"capacity {n['remaining_capacity']} effective {n['effective_on']}: {n['reason']}")

    if comparisons:
        L += ["", "COMPLETED A/B TESTS:"]
        for c in comparisons:
            L.append(f"- {c['comparison_id']}:")
            for a in c["arms"]:
                L.append(f"  {a['arm_id']} {a['ad_id']} {a['scope_id']}: spend ${a['spend_usd']}, "
                         f"{a['outcomes']} outcomes, primary {a['primary_value']}, secondary {a['secondary_pct']}%. "
                         f"{a['changed_element']} Held fixed: {a['held_fixed']}")
            L.extend(_winner_lines(req, c["arms"]))
    if segments:
        L += ["", "VIDEO SEGMENTS (timestamps from the start of the original video):"]
        for s in segments:
            L.append(f"- {s['segment_report_id']} {s['delivery_id']} {s['segment_start_ms'] / 1000:g}-"
                     f"{s['segment_end_ms'] / 1000:g}s: viewers {s['playbacks_at_start']}->{s['playbacks_at_end']}, "
                     f"{s['cta_clicks']} CTA clicks")
    return "\n".join(L)


def _winner_lines(req, arms):
    """Code, not the model, decides which arm did better on each metric."""
    arms = [a for a in arms if a["primary_value"] is not None]
    if len(arms) != 2:
        return []
    a, b = arms
    out = []
    lower_better = req["objective"] == "cost_per_outcome"
    if a["primary_value"] != b["primary_value"]:
        win = a if (a["primary_value"] < b["primary_value"]) == lower_better else b
        out.append(f"  better on primary ({req['objective']}): {win['arm_id']} {win['ad_id']}")
    if a["secondary_pct"] is not None and b["secondary_pct"] is not None and a["secondary_pct"] != b["secondary_pct"]:
        lower = req["secondary_operator"].startswith("<")
        win = a if (a["secondary_pct"] < b["secondary_pct"]) == lower else b
        out.append(f"  better on secondary ({req['secondary_metric']}): {win['arm_id']} {win['ad_id']}")
    return out


def write_prose(req, prompt):
    """Call Haiku once per case; cache the result on disk so reruns are free."""
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / f"{req['case_id']}.json"
    if path.exists():
        cached = json.loads(path.read_text())
        if cached.get("prompt") == prompt:
            return cached
    r = client().messages.create(
        model=MODEL, max_tokens=12000,
        system=SYSTEM,
        output_config={"effort": EFFORT, "format": {"type": "json_schema", "schema": SCHEMA}},
        messages=[{"role": "user", "content": prompt}],
    )
    if r.stop_reason != "end_turn":
        raise RuntimeError(f"{req['case_id']}: stop_reason {r.stop_reason}")
    text = next(b.text for b in r.content if b.type == "text")
    result = {"prompt": prompt, "output": json.loads(text), "model": MODEL,
              "usage": {"input_tokens": r.usage.input_tokens, "output_tokens": r.usage.output_tokens}}
    path.write_text(json.dumps(result, indent=1, ensure_ascii=False))
    return result
