# Campaign budget agent

Recommends which ads to fund, where, and how much, for each client request, using only evidence available at the request's `as_of` date.

## Setup

```bash
pip install -r code/requirements.txt          # requests, Pillow (ffmpeg/ffprobe needed only for video frames)
cp code/.env.example code/.env                # then set OPENROUTER_API_KEY and MODEL
```

## Run

```bash
python3 code/main.py                          # all 500 requests -> ./output.csv (resumable; saved traces are reused)
python3 code/main.py --fresh                  # ignore saved traces, reset usage log (use for the final submitted run)
python3 code/main.py --sample                 # 37 sample requests -> ./sample_run_output.csv
python3 code/main.py --dry-run --sample       # offline mock LLM, no API key, smoke test only
python3 code/main.py --list-models            # which models MODEL=auto would use
python3 code/evaluation/main.py [--judge]     # writes code/evaluation/evaluation.md + usage_report.md
python3 code/evaluation/main.py --sample --output sample_run_output.csv
```

## Choosing the model (OpenRouter)

Set in `code/.env`:

| `MODEL=` | Behaviour |
|---|---|
| `auto` | Builds a pool of tool-capable models from OpenRouter's catalogue (filtered by `AUTO_MAX_OUTPUT_PRICE_PER_M`, `AUTO_FREE_ONLY`, `AUTO_INCLUDE/EXCLUDE`, `AUTO_POOL_SIZE`), or uses your explicit `AUTO_MODELS=a,b,c`. The first model not on cooldown is used; a rate limit (429), exhausted credits (402), timeout or 5xx parks that model and the next one takes over; models that reject tools/images are dropped for the run. |
| `vendor/slug` | Exactly that model. |
| `slugA,slugB` | Your own failover order. |

`VISION_MODEL` (default `same`) picks the model that describes images and video frames; `off` disables it. If every model is rate limited for `LLM_CALL_DEADLINE` seconds, that case uses the deterministic plan and is flagged `mode=fallback` in its trace, so a run always completes.

## How it works

1. **Tools** (`tools/`): brief, case overview (eligible scopes, caps, every ad x scope pair with spend, outcomes, primary and secondary metric, limit check, ad limits), completed A/B comparisons, peer benchmarks, creative inspection (copy, image, timestamped video frames described by a vision model and cached, video segment engagement), net-value and date/cost calculators. Every query is cut off at `as_of`; newer report versions, future-effective limits and later comparisons are invisible.
2. **Agent loop** (`agent/agent.py`): a tool-calling LLM reads the request, retrieves evidence, and calls `submit_plan`. A deterministic baseline plan (lowest cost per confirmed outcome among eligible pairs whose confirmed secondary result meets the limit, within scope caps and ad limits) is supplied as a starting point.
3. **Validation** (`agent/plan.py`): a submitted plan is rejected with specific errors if it funds an ineligible scope, exceeds a cap or the budget, funds a pair whose secondary result is not confirmed-and-within-limit, or breaks a minimum-outcomes rule. The model retries; after `MAX_PLAN_ATTEMPTS` the deterministic plan is used.
4. **Assembly**: allocations, unallocated budget, decision metrics and evidence refs are generated from tool data, not model text. Model-cited IDs that were never retrieved are dropped.

### How comparisons are used

Completed A/B tests are returned with both arms' deliveries, pooled spend and outcomes, secondary counts and limit result. The model must credit a specific creative element only when the test isolates it, otherwise compare the full ads. Analyzed entries are checked against the dataset and `as_of`, and arm results are attached from the data. Where more evidence would change the decision the model proposes a test (arms, varied, held fixed, decision rule); with test prices in the question, cost, budget left after rollout (`available_for_test_usd`, equal to `unallocated_budget_usd`) and `fits_budget` are computed in code.

### How the evaluator reviews decisions

`evaluation/main.py` re-derives spend, outcomes, secondary rates, caps and limits straight from the SQLite files (separate code from the agent's tools) and checks, per case: schema, budget reconciliation, eligibility, caps, secondary limit, minimum outcomes, citation existence / retrieval / date, comparison validity, proposed-test completeness, whether creative claims have an inspected ad behind them, and trace order. `--judge` adds an LLM pass scoring groundedness of rationale, comparison and creative claims. The sample set (`--sample`) can also be diffed against `dataset/sample_output.csv`.

## Reproducibility and cost

LLM output is nondeterministic (temperature 0.1, model availability changes under `MODEL=auto`, so different cases may be answered by different models). Allocation numbers, metrics and citations are deterministic functions of the data; the narrative, creative recommendations and test designs vary. Vision descriptions are cached in `code/cache/creative/`. Token and cost totals for the submitted run are in `evaluation/usage_report.md`.
