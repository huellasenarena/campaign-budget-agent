# Token usage and cost

Run: the full scored dataset, 500 requests (`dataset/marketing_requests.csv`), the run that produced the submitted `output.csv`.

Provider: Anthropic. Models: Claude Haiku 5.5 (`claude-haiku-5-5`) for the agent and the main judge; Claude Sonnet 5.5 (`claude-sonnet-5-5`) for the judge audit. Prices used: Haiku 5.5 $0.10 / $0.50 and Sonnet 5.5 $2.00 / $10.00 per million input / output tokens (list prices for prompts under 100K tokens). Output tokens include the model's internal reasoning.

## Agent (produces output.csv)

| step | model | calls | input tokens | output tokens | total tokens | est. cost (USD) |
|---|---|---|---|---|---|---|
| rule reading (phase 2) | claude-haiku-5-5 | 500 | 1,270,211 | 245,645 | 1,515,856 | $0.250 |
| plan writing | claude-haiku-5-5 | 500 | 1,573,555 | 465,750 | 2,039,305 | $0.390 |
| **total** | | **1000** | **2,843,766** | **711,395** | **3,555,161** | **$0.640** |

- Average per request: 7,110 tokens (5,688 in, 1,423 out), 2 model calls.
- Estimated cost: $0.640 total, $0.00128 per request.

## Evaluator (produces evaluation.md)

| step | model | calls | input tokens | output tokens | total tokens | est. cost (USD) |
|---|---|---|---|---|---|---|
| judge, all cases | claude-haiku-5-5 | 500 | 1,723,071 | 652,255 | 2,375,326 | $0.498 |
| judge audit, random sample | claude-sonnet-5-5 | 40 | 138,928 | 21,728 | 160,656 | $0.495 |
| **total** | | **540** | **1,861,999** | **673,983** | **2,535,982** | **$0.994** |

- Average per graded request: 5,072 tokens; estimated $0.00199 per request.

## Overall

Agent + evaluator: 1,540 calls, 4,705,765 input and 1,385,378 output tokens (6,091,143 total), estimated **$1.63** ($0.0033 per request).

## Notes

- Each call's prompt, output and usage are saved in `traces/`. A rerun with unchanged prompts reuses them and makes no new calls; the numbers above are the tokens of the calls whose results are in the submitted files.
- Development runs (37 sample requests, earlier iterations of the full run, and earlier grader runs) are not included. In total, development and final runs together cost about $5.50.
