# Results

Every figure below is computed from the record files by `uv run python -m harness.results .`
([harness/results.py](harness/results.py)); nothing is typed in by hand. "Not recorded" means no record
holds that figure. Submitted runs: Halden Trail run `01a27e95` (marked final in Sim Hours). Friday's
scenario: added after its runs.

## Cost

Model cost is **not recorded** for the Halden runs: the calls went to Gemini's free tier, which returns
token counts and no price, and no operator price table (`MODEL_PRICES`) was set. Tokens are recorded per
call. From the Friday runs on, a cost is recorded when the provider returns one or `MODEL_PRICES` is set;
when the order's `model_gateway` is used, Sim Hours measures the cost per delivery itself (debrief).

## Routing changes

None. Every stage that calls a model uses the same fixed order with fallback (order gateway, sandbox
service, Gemini, OpenRouter, OpenAI), and no run changed it. The examiner starts from the second
available model by design, not as a change. With no routing change, there is no reason or measured
effect to report.

## Figures

### halden-trail: stages (ledger/halden-trail.jsonl)

| Run | Order | Stage | Ended (UTC) | Seconds since previous stage | Model calls | Tokens in / out | Cost |
|---|---|---|---|---|---|---|---|
| 01a27e95 | halden-order-1 | discovery | 11:28:31 | first |  |  |  |
| 01a27e95 | halden-order-1 | build | 11:28:31 | 0 |  |  |  |
| 01a27e95 | halden-order-1 | gate | 11:29:05 | 34 |  |  |  |
| 01a27e95 | halden-order-1 | practice | 11:29:15 | 10 |  |  |  |
| 01a27e95 | halden-order-1 | hold | 11:29:15 | 0 |  |  |  |
| 01a27e95 | halden-order-1 | hold_released | 11:30:09 | 54 |  |  |  |
| 01a27e95 | halden-order-1 | deploy | 11:30:10 | 1 |  |  |  |
| 01a27e95 | halden-order-1 | release | 11:30:14 | 4 |  |  |  |
| 01a27e95 | halden-change-1 | build | 11:34:26 | first |  |  |  |
| 01a27e95 | halden-change-1 | gate | 11:35:00 | 34 |  |  |  |
| 01a27e95 | halden-change-1 | deploy | 11:35:00 | 0 |  |  |  |
| 01a27e95 | halden-change-1 | release | 11:35:06 | 6 |  |  |  |

### halden-trail: accepted changes

| Run | Change order | First stage (UTC) | Released (UTC) | Seconds, first stage to release | Gate seconds |
|---|---|---|---|---|---|
| 01a27e95 | halden-change-1 | 11:34:26 | 11:35:06 | 40 | 33.88 |

### halden-trail: no examiner checks recorded (the Halden desk is gated by the test suite only)

### run 01a27e95-1604-77bc-9a3c-fe8ff7f649af: deliveries (deliveries/01a27e95-1604-77bc-9a3c-fe8ff7f649af.jsonl)

| Figure | Value |
|---|---|
| Deliveries served | 72 |
| By status | deferred 5, handled 67 |
| By version | v1 34, v2 38 |
| App work time, seconds (mean / median / p95 / max) | 20.1 / 16.4 / 57.5 / 95.3 |
| Model calls | 51 |
| Tokens in / out | 22844 / 7251 |
| Tokens per delivery (in + out) | 418 |
| Model cost | not recorded |

