"""Layer 2 of the grader: an AI judge for what code can't check.

The judge sees the client's request and the raw evidence available at the cutoff
(built here from the database, not from the agent's prompt), plus the agent's
answer. It grades five criteria. Numbers and rules are already checked by code
(hard_checks.py), so the judge focuses on whether the answer addresses the
question, stays faithful to the evidence, and respects written constraints.
"""

import json
import re
import threading
from pathlib import Path

import anthropic

from hard_checks import DATA, q

CACHE = Path(__file__).resolve().parents[1] / "traces" / "judge"
MODELS = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5"}
CRITERIA = ["answers_question", "requested_items_present", "claims_supported",
            "constraints_respected", "test_design"]

_client, _lock = None, threading.Lock()

BRIEFS = {}
for f in (DATA / "campaign_briefs").glob("*.md"):
    m = re.search(r"campaign_\d+", f.read_text(encoding="utf-8"))
    if m:
        BRIEFS[m.group(0)] = f.read_text(encoding="utf-8")

SYSTEM = """You grade a marketing agent's budget plan for one client request.
Code has already verified the arithmetic, caps, eligibility, cutoff dates and cited IDs, so do
not re-grade those. Grade only these five criteria, each "pass", "fail" or "na":

1. answers_question: the rationale and plan address what the client actually asked.
2. requested_items_present: everything the request explicitly asks for is in the answer
   (e.g. a proposed test, a timestamp, a cost or shortfall figure, an explanation of a pending
   result, a creative brief). "na" if the request asks for nothing beyond the allocation.
3. claims_supported: statements in the rationale, findings and creative recommendations agree
   with the evidence (numbers, which arm did better, dates, what a test isolated). Fail on any
   claim that contradicts the evidence or credits an element a test did not isolate.
4. constraints_respected: the plan obeys written rules in the request and in the ad limit notes
   (e.g. book at most one block, no partial blocks, a limit that only takes effect later, a
   placement that accepts only text). "na" if there are no such written rules.
5. test_design: a proposed test names two arms, varies one thing, holds the rest fixed, and has a
   decision rule using the primary metric and the secondary limit; cost and timing are addressed
   when the request gives them. "na" if no test is proposed and none was requested.

overall: "fail" if any criterion fails on something that would mislead the client, "minor_issues"
for small gaps, else "pass". Keep each note to one sentence; cite the specific problem."""

_verdict = {"type": "object", "additionalProperties": False, "required": ["verdict", "note"],
            "properties": {"verdict": {"type": "string", "enum": ["pass", "fail", "na"]},
                           "note": {"type": "string"}}}
SCHEMA = {"type": "object", "additionalProperties": False,
          "required": CRITERIA + ["overall", "summary"],
          "properties": {**{c: _verdict for c in CRITERIA},
                         "overall": {"type": "string", "enum": ["pass", "minor_issues", "fail"]},
                         "summary": {"type": "string"}}}


def client():
    global _client
    with _lock:
        if _client is None:
            _client = anthropic.Anthropic()
    return _client


def evidence_packet(req):
    """Raw evidence visible at the cutoff, for the client's own ads in eligible scopes."""
    cid, as_of = req["case_id"], req["as_of"]
    L = [f"REQUEST {cid} (cutoff {as_of}, decision deadline {req['decision_deadline']})",
         f"Budget ${float(req['budget_usd']):g}; objective {req['objective']}; success event {req['success_event']}; "
         f"limit {req['secondary_metric']} {req['secondary_operator']} {float(req['secondary_limit_pct']):g}%"
         + (f"; value per outcome ${req['outcome_value_usd']}, incentive ${req['incentive_cost_usd'] or 0}"
            if req["outcome_value_usd"] else ""),
         "Question: " + req["question"], "", "Brief:", BRIEFS.get(req["campaign_id"], "(none)").strip(), "",
         "EVIDENCE AT CUTOFF:"]
    scopes = q("select * from casescopes.case_scopes where case_id=?", cid)
    ads = set()
    inel = [s for s in scopes if not s["eligible"]]
    if inel:
        L.append("Ineligible scopes (not fundable; results not listed):")
        for s in inel:
            ran = q("select d.delivery_id, d.ad_id, d.spend_usd from deliveryreport.delivery_report d join ads.ads a using(ad_id) "
                    "where d.scope_id=? and d.delivery_date<=? and a.ad_source='campaign'", s["scope_id"], as_of)
            ads.update(r["ad_id"] for r in ran)
            L.append(f"  {s['scope_id']}: {s['region'] or s['country']}, {s['channel']}, {s['audience']}"
                     + (f"; ads that ran there: {', '.join(f"{r['ad_id']} ({r['delivery_id']}, ${r['spend_usd']:g})" for r in ran)}"
                        if ran else ""))
    for s in scopes:
        if not s["eligible"]:
            continue
        L.append(f"Scope {s['scope_id']}: {s['region'] or s['country']}, {s['channel']}, {s['audience']}, "
                 f"cap {'$%g' % s['max_spend_usd'] if s['max_spend_usd'] is not None else 'none'}")
        for d in q("select d.* from deliveryreport.delivery_report d join ads.ads a using(ad_id) "
                   "where d.scope_id=? and d.delivery_date<=? and a.ad_source='campaign'", s["scope_id"], as_of):
            ads.add(d["ad_id"])
            L.append(f"  {d['delivery_id']} {d['ad_id']} on {d['delivery_date']}: ${d['spend_usd']:g}, "
                     f"{d['impressions']} impressions, {d['clicks']} clicks")
            for r in q("select * from outcomereports.outcome_reports where delivery_id=? and reported_on<=? "
                       "order by reported_on", d["delivery_id"], as_of):
                L.append(f"    {r['report_id']} {r['event']}: "
                         + (f"{r['count']}" if r["count"] is not None else f"pending, settles {r['settles_on']}")
                         + f" (reported {r['reported_on']})")
            for r in q("select * from secondaryreports.secondary_reports where delivery_id=? and reported_on<=? "
                       "order by reported_on", d["delivery_id"], as_of):
                L.append(f"    {r['report_id']} {r['metric']}: "
                         + (f"{r['numerator']}/{r['denominator']}" if r["numerator"] is not None
                            else f"pending, settles {r['settles_on']}") + f" (reported {r['reported_on']})")
        for n in q("select * from adlimits.ad_limits where scope_id=? and reported_on<=? order by effective_on",
                   s["scope_id"], as_of):
            L.append(f"  {n['limit_id']} {n['ad_id']}: max ${n['max_spend_usd']}, capacity {n['remaining_capacity']}, "
                     f"effective {n['effective_on']}: {n['reason']}")
    if ads:
        marks = ",".join("?" * len(ads))
        for a in q(f"select * from ads.ads where ad_id in ({marks})", *sorted(ads)):
            L.append(f"Ad {a['ad_id']}: \"{a['ad_copy']}\" CTA \"{a['cta']}\" media {a['media_path'] or 'none'}")
        for t in q(f"select t.* from abtests.ab_tests t join deliveryreport.delivery_report d using(delivery_id) "
                   f"where d.ad_id in ({marks}) and d.scope_id in (select scope_id from casescopes.case_scopes "
                   f"where case_id=?) and t.reported_on<=?", *sorted(ads), cid, as_of):
            L.append(f"A/B {t['comparison_id']} {t['arm_id']} = {t['delivery_id']}: {t['changed_element']} "
                     f"Held fixed: {t['held_fixed']}")
        for v in q(f"select v.* from videosegmentmetrics.video_segment_metrics v join deliveryreport.delivery_report d "
                   f"using(delivery_id) join casescopes.case_scopes c using(scope_id) where c.case_id=? "
                   f"and v.reported_on<=?", cid, as_of):
            L.append(f"Segment {v['segment_report_id']} {v['delivery_id']} {v['segment_start_ms']/1000:g}-"
                     f"{v['segment_end_ms']/1000:g}s: viewers {v['playbacks_at_start']}->{v['playbacks_at_end']}, "
                     f"{v['cta_clicks']} CTA clicks")
    return "\n".join(L)


def answer_text(row):
    keep = ["allocations_json", "unallocated_budget_usd", "creative_recommendations_json",
            "comparisons_json", "rationale"]
    # Normalize JSON cells so the judge's view doesn't depend on the CSV's spacing.
    norm = lambda k: json.dumps(json.loads(row[k]), ensure_ascii=False) if k.endswith("_json") else row[k]
    return "\n".join(f"{k}: {norm(k)}" for k in keep)


def judge(case_id, evidence, answer, which="haiku"):
    """One judge call, cached on disk by (model, case, content)."""
    model = MODELS[which]
    prompt = f"{evidence}\n\nAGENT'S ANSWER:\n{answer}"
    path = CACHE / which / f"{case_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        cached = json.loads(path.read_text())
        if cached.get("prompt") == prompt:
            return cached
    kwargs = dict(model=model, max_tokens=8000, system=SYSTEM,
                  output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
                  messages=[{"role": "user", "content": prompt}])
    if which == "sonnet":
        # Server-side fallback: if a safety classifier declines, another model answers in the same call.
        r = client().beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
    else:
        r = client().messages.create(**kwargs)
    if r.stop_reason != "end_turn":
        raise RuntimeError(f"{case_id} {which}: stop_reason {r.stop_reason}")
    text = next(b.text for b in r.content if b.type == "text")
    result = {"prompt": prompt, "model": r.model, "output": json.loads(text),
              "usage": {"input_tokens": r.usage.input_tokens, "output_tokens": r.usage.output_tokens}}
    path.write_text(json.dumps(result, indent=1, ensure_ascii=False))
    return result
