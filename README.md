# Campaign budget planner, with an evaluator that doesn't trust it

An agent that reads 500 marketing budget requests ("divide the $180 using the completed Boston comparison…") and decides which ads to fund, where and how much, with an explanation, creative edits and test designs. Next to it sits an evaluator that grades every answer and was itself tested before its verdicts were trusted.

Built for HackerRank Orchestrate (December 2026). The total model spend for development and the final runs was about **$5.50**.

## Results

| | |
|---|---|
| Money split matches the 37 worked sample answers | **37 / 37** |
| Decision metrics match the sample answers | **270 / 270** entries |
| Hard-rule violations in the 500 scored plans (budget, caps, eligibility, cutoff, cited records) | **0** |
| Deliberately broken answers caught by the grader | **12 / 12** |
| Cost of one full run (500 requests) | **$0.64** for the agent, $0.99 for grading |

## The core idea: the AI reads and writes, code decides

```mermaid
flowchart LR
    Q[Client request<br/>+ database] --> E[Code: gather evidence<br/>at the cutoff date]
    E --> R[AI: read written rules<br/>'book one block only'...]
    R --> V[Code: validate every ID<br/>against the database]
    V --> A[Code: allocate the budget<br/>caps, limits, ranking]
    A --> W[AI: write the explanation,<br/>creative edits, test design]
    W --> O[output.csv row]
    O --> G[Grader: hard checks<br/>+ AI judge]
```

All the arithmetic is done by code: which ads qualify, the cost per outcome, caps, the money split, and whether a proposed test fits the leftover budget. The model (Claude Haiku 5.5) does the two things code can't:

1. **Reading rules written in prose.** About a third of requests (186 of 500) contain rules like *"book at most one complete block at its signed amount"*, *"the shared cap covers ad_46 and ad_47 together"* or *"placement approval requires the Coastal Collection creative"*. Haiku turns them into a fixed schema (exclusions, caps, shared caps, minimum outcomes, max placements, indivisible blocks). Code rejects any rule that cites an ad, scope or limit outside the case, and reads signed block prices from the database rather than trusting the model's number.
2. **Writing.** Haiku writes the rationale, the findings of completed A/B tests, creative recommendations and a proposed test. It gets the final numbers and is told not to change them.

**Why this split?** On the first run, Haiku said in one comparison that the video ad cost *more* per order, when it cost less. Rewording the prompt was not the fix. Code now states which arm won on each metric, and the model only explains it. Likewise, code states the exact reason each unfunded ad got $0 ("the Seattle scope cap was used up by cheaper ads"), so the writer can't guess.

### How the plan is decided

1. Candidates are the client's own ads in eligible scopes, using only reports published on or before the cutoff (`as_of`). The database contains later results on purpose. One example: a perfect uninstall rate dated June 8 for a June 5 decision. They are ignored.
2. An ad qualifies only when both its primary outcome and its secondary metric are **confirmed** (not pending) and the secondary passes the client's limit.
3. Qualified ads are ranked by the primary metric (cost per outcome, net value or confirmed outcomes). Each is filled up to the smallest of: the budget left, the scope cap, the latest ad limit, and any written cap. Amounts are whole dollars.
4. When written rules apply, they change step 3. For fixed blocks, each option is scored by projected outcomes (`floor(block price / historical spend × outcomes)`) and only whole blocks are booked, within caps.
5. Whatever can't be supported stays unallocated.

### How comparison results are used

Completed A/B tests (`ab_tests.sqlite`) are matched to the case through their arms' deliveries. Code computes each arm's primary and secondary metric and decides which arm is better on each. The model then writes what changed, what was held fixed and how both metrics moved, and it may credit a specific element only when the test isolated it. Video segment reports (where viewers drop off and when they click) are passed to the writer to choose what to test next, for example *"open with the 00:03–00:04 phone shot, which drew the most clicks while 42% of viewers had already left in the first 3 seconds"*. Proposed tests get their affordability checked by code against the budget left after the rollout.

## The evaluator

`code/evaluation/` grades every case in three layers.

1. **Hard checks (code).** These are written separately from the agent and import nothing from it, so a logic error in the agent can't be silently shared: budget arithmetic, eligibility, scope and ad caps, confirmed evidence for every funded ad, the secondary limit, every cited source existing and being dated by the cutoff, recomputed metrics, test-budget flags, and money left unspent while a qualified ad still had room.
2. **AI judge (Haiku 5.5).** It sees the request and the raw evidence, built from the database independently of the agent's prompt, and grades five criteria: answers the question, requested items present, claims supported, written constraints respected, test design.
3. **Testing the grader.**
   - The contest's own answer key must pass every hard check. It does: 37/37.
   - Twelve deliberately broken answers must be caught, for example spending past a cap, citing a report from after the cutoff, or calling 12% uninstalls a pass against a 10% limit. The first version caught 11. The miss exposed a bug in the grader (it ignored funded ads that were below their cap), which was fixed: 12/12.
   - A stronger model (Sonnet 5.5) re-grades 40 random cases to measure how far the cheap judge can be trusted.

Each case gets one verdict in `code/evaluation/evaluation.md`: FAIL (a hard check failed or the judge failed it), WARN (minor issues) or PASS.

## Build → grade → fix

Most of what was learned came from reading the grader's failures and fixing the biggest group.

| judge criterion failures (500 cases) | first grader run | after fixing the grader | after phase 2 + writing fixes |
|---|---|---|---|
| broke a written rule | — | 82 | **35** |
| didn't answer the question | — | 110 | **57** |
| skipped something the client asked for | — | 148 | **112** |
| test design | — | 62 | **50** |
| claims not supported | — | 233 | 260 |
| **FAIL verdicts** | 234 | 233 | **190** |

- **The first grader run was partly wrong about the agent.** The judge saw less evidence than the agent: no ineligible scopes, no other ads. So it flagged true statements as "unsupported". Fixing the judge's view raised agreement with Sonnet from 48% to 62% before any change to the agent.
- **Phase 2 (reading written rules) halved rule violations.** Example: case_477 asks for one indivisible block. Before, the plan booked $57 plus a partial $73. Now it books the single $116 block projected to bring the most orders. The first phase-2 run also introduced a new bug, a block booked over its cap (case_293). The hard checks caught it.
- **Agreement per criterion matters more than overall agreement.** Haiku and Sonnet agree on *answers the question* (38/40), *constraints* (37/40), *test design* (33/40) and *requested items* (31/40), but only on 13/40 for *claims supported*. That criterion is close to noise for this judge, so its rise from 233 to 260 is not a reliable signal, and it was not optimized against.

## Reproduce

Requirements: Python 3.12+ and an Anthropic API credential (`ant auth login`, or `ANTHROPIC_API_KEY`).

```bash
# the dataset is not included: copy it from the challenge's public repo into dataset/
git clone --depth 1 https://github.com/interviewstreet/hackerrank-orchestrate-december26.git /tmp/orchestrate
cp -r /tmp/orchestrate/dataset ./dataset

python3 -m venv .venv && .venv/bin/pip install -r code/requirements.txt
.venv/bin/python code/main.py                 # -> output.csv (500 rows)
.venv/bin/python code/evaluation/main.py      # -> code/evaluation/evaluation.md
.venv/bin/python code/evaluation/usage.py     # -> code/evaluation/usage_report.md
```

Set `ORCHESTRATE_DATASET=/path/to/dataset` if the data lives elsewhere. `--samples` runs the 37 sample requests, and `code/check_samples.py` compares the allocator with the sample answers.

**Reproducibility.** Every model call's prompt, output and token usage is saved in `code/traces/` (`rules/`, `writing/`, `judge/`). A rerun reuses a saved result when the prompt is identical, so the command above regenerates the submitted `output.csv` exactly, with no API calls. Delete `code/traces/` to call the models again. Model output is not deterministic, so a live rerun will word the prose differently and may extract slightly different rules. The code-computed columns are deterministic for a given set of rules. A live rerun costs about $0.64 for the agent and $0.99 for grading (see `code/evaluation/usage_report.md`).

## Files

| file (in `code/`) | role |
|---|---|
| `main.py` | pipeline: evidence → rule reading → allocation → writing → `output.csv` |
| `baseline.py` | evidence at the cutoff and the base allocation rule |
| `rules.py` | phase 2: rule-reading prompt and schema, validation, rule-aware allocation |
| `columns.py` | decision metrics, A/B comparisons, video segments, evidence references |
| `llm.py` | writing prompt and schema |
| `evaluation/hard_checks.py`, `judge.py`, `self_test.py`, `main.py`, `usage.py` | the grader and the usage report |
| `traces/` | every model call for the scored run (prompt, output, tokens) |

## Known limitations

- Two requests offer multi-market "bundles". These aren't modelled.
- Creative compliance ("the placement requires X") is judged from ad copy and media file names. No images or video frames are sent to the model.
- About half the plans still have wording problems flagged by the judge, such as a rationale that overstates a claim or skips one of several asks. Those columns are prose. The money columns pass every hard check.
