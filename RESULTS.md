# Results

Every figure in the tables below is computed from the record files by `uv run python -m harness.results .`
([harness/results.py](harness/results.py)); nothing in them is typed in by hand. "Not recorded" means no
record holds that figure. Runs: Halden Trail run `01a27e95` (interim, marked final in Sim Hours); Larkspur
Pantry runs `01a28eab` (run 1), `01a28f0f` (run 2) and `01a28f51` (run 3). Run 1's molds, checks and gate
results are the files at their usual paths; runs 2 and 3 sit beside them as `*.run2.*` and `*.run3.*`.

## Cost

- **Halden:** not recorded. The calls went to Gemini's free tier, which returns token counts and no price.
- **Larkspur:** recorded per call from the provider (OpenRouter's `usage.cost`, `cost_source: provider` in
  each delivery's trace). Desk cost: run 1 **$0.6312** for 386 deliveries, run 2 **$0.5566** for 354, run 3 **$0.5333** for 374.
  Discovery, mold and examiner calls are counted in the ledger's `model_calls` (tokens; Gemini calls carry no price).

## Routing changes

One change, made between Larkspur run 1's discovery attempts (ledger `ledger/larkspur-pantry.jsonl`):

| | Before (14:29–14:45 UTC) | After (from 15:00 UTC) |
|---|---|---|
| Discovery, mold, desk | `gemini-2.5-flash` (free tier) first | `openai/gpt-4.1-mini` through OpenRouter first (`PREFER_KEY`, `READER_MODEL`) |
| Examiner | the same Gemini model | `gemini-2.5-flash`: another provider than the desk (`examiner_from`) |

- **Why:** Gemini's free tier answered with 429 rate limits during discovery, and the OpenAI key was invalid.
  A shift sends hundreds of desk decisions in about 40 minutes.
- **What the records show it gained:** every desk decision in both Larkspur runs went to the paid model
  (863 calls in run 1, 644 in run 2, 665 in run 3, all `openai/gpt-4.1-mini` in `deliveries/`), each with a recorded cost;
  the examiner is now a different provider from the desk (`examiner_model` vs `desk_model` in `checks/`).
  What it did **not** fix: run 2's 143 deferrals are subscription tickets that ran out of read rounds, not
  model failures.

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

### larkspur-pantry: stages (ledger/larkspur-pantry.jsonl)

| Run | Order | Stage | Ended (UTC) | Seconds since previous stage | Model calls | Tokens in / out | Cost |
|---|---|---|---|---|---|---|---|
| 01a28eab | larkspur-order-1 | failed | 14:25:00 | first |  |  |  |
| 01a28eab | larkspur-order-1 | retry | 14:27:16 | 136 |  |  |  |
| 01a28eab | larkspur-order-1 | discovery | 14:29:14 | 118 | 3 | 4957 / 2106 | not recorded |
| 01a28eab | larkspur-order-1 | build | 14:29:14 | 0 |  |  |  |
| 01a28eab | larkspur-order-1 | gate | 14:29:52 | 38 |  |  |  |
| 01a28eab | larkspur-order-1 | checks | 14:31:31 | 99 | 1 | 1163 / 2503 | not recorded |
| 01a28eab | larkspur-order-1 | practice | 14:31:40 | 9 |  |  |  |
| 01a28eab | larkspur-order-1 | hold | 14:31:40 | 0 |  |  |  |
| 01a28eab | larkspur-order-1 | retry | 14:40:35 | 535 |  |  |  |
| 01a28eab | larkspur-order-1 | discovery | 14:42:40 | 125 | 2 | 4146 / 951 | not recorded |
| 01a28eab | larkspur-order-1 | build | 14:42:40 | 0 |  |  |  |
| 01a28eab | larkspur-order-1 | gate | 14:43:17 | 37 |  |  |  |
| 01a28eab | larkspur-order-1 | checks | 14:45:05 | 108 | 1 | 1139 / 2321 | not recorded |
| 01a28eab | larkspur-order-1 | practice | 14:45:40 | 35 |  |  |  |
| 01a28eab | larkspur-order-1 | hold | 14:45:40 | 0 |  |  |  |
| 01a28eab | larkspur-order-1 | retry | 14:59:48 | 848 |  |  |  |
| 01a28eab | larkspur-order-1 | discovery | 15:00:47 | 59 | 1 | 2442 / 1031 | $0.0026 |
| 01a28eab | larkspur-order-1 | build | 15:00:47 | 0 |  |  |  |
| 01a28eab | larkspur-order-1 | gate | 15:01:25 | 38 |  |  |  |
| 01a28eab | larkspur-order-1 | checks | 15:02:10 | 45 | 1 | 1377 / 2781 | not recorded |
| 01a28eab | larkspur-order-1 | practice | 15:02:14 | 4 |  |  |  |
| 01a28eab | larkspur-order-1 | hold | 15:02:14 | 0 |  |  |  |
| 01a28eab | larkspur-order-1 | retry | 15:06:23 | 249 |  |  |  |
| 01a28eab | larkspur-order-1 | discovery | 15:06:49 | 26 | 1 | 2442 / 1198 | $0.0022 |
| 01a28eab | larkspur-order-1 | build | 15:06:49 | 0 |  |  |  |
| 01a28eab | larkspur-order-1 | gate | 15:07:27 | 38 |  |  |  |
| 01a28eab | larkspur-order-1 | checks | 15:07:52 | 25 | 1 | 1366 / 1944 | not recorded |
| 01a28eab | larkspur-order-1 | practice | 15:07:57 | 5 |  |  |  |
| 01a28eab | larkspur-order-1 | hold | 15:07:57 | 0 |  |  |  |
| 01a28eab | larkspur-order-1 | hold_released | 15:08:33 | 36 |  |  |  |
| 01a28eab | larkspur-order-1 | deploy | 15:08:34 | 1 |  |  |  |
| 01a28eab | larkspur-order-1 | release | 15:10:24 | 110 |  |  |  |
| 01a28eab | larkspur-change-1 | build | 15:27:21 | first | 1 | 567 / 134 | $0.0004 |
| 01a28eab | larkspur-change-1 | gate | 15:27:58 | 37 |  |  |  |
| 01a28eab | larkspur-change-1 | checks | 15:28:00 | 2 |  |  |  |
| 01a28eab | larkspur-change-1 | deploy | 15:28:00 | 0 |  |  |  |
| 01a28eab | larkspur-change-1 | release | 15:28:02 | 2 |  |  |  |
| 01a28f0f | larkspur-order-1 | discovery | 16:13:39 | first | 4 | 9281 / 3872 | $0.0099 |
| 01a28f0f | larkspur-order-1 | build | 16:13:39 | 0 |  |  |  |
| 01a28f0f | larkspur-order-1 | gate | 16:14:17 | 38 |  |  |  |
| 01a28f0f | larkspur-order-1 | checks | 16:14:56 | 39 | 1 | 1741 / 2712 | not recorded |
| 01a28f0f | larkspur-order-1 | practice | 16:15:01 | 5 |  |  |  |
| 01a28f0f | larkspur-order-1 | hold | 16:15:01 | 0 |  |  |  |
| 01a28f0f | larkspur-order-1 | hold_released | 16:17:47 | 166 |  |  |  |
| 01a28f0f | larkspur-order-1 | deploy | 16:17:48 | 1 |  |  |  |
| 01a28f0f | larkspur-order-1 | release | 16:17:53 | 5 |  |  |  |
| 01a28f0f | larkspur-change-1 | build | 16:37:17 | first | 1 | 907 / 130 | $0.0006 |
| 01a28f0f | larkspur-change-1 | gate | 16:37:53 | 36 |  |  |  |
| 01a28f0f | larkspur-change-1 | failed | 16:37:53 | 0 |  |  |  |
| 01a28f51 | larkspur-order-1 | discovery | 17:24:32 | first | 4 | 9103 / 3066 | $0.0085 |
| 01a28f51 | larkspur-order-1 | build | 17:24:32 | 0 |  |  |  |
| 01a28f51 | larkspur-order-1 | gate | 17:25:11 | 39 |  |  |  |
| 01a28f51 | larkspur-order-1 | checks | 17:25:39 | 28 | 1 | 1437 / 1664 | not recorded |
| 01a28f51 | larkspur-order-1 | practice | 17:25:46 | 7 |  |  |  |
| 01a28f51 | larkspur-order-1 | hold | 17:25:46 | 0 |  |  |  |
| 01a28f51 | larkspur-order-1 | hold_released | 17:36:22 | 636 |  |  |  |
| 01a28f51 | larkspur-order-1 | deploy | 17:36:23 | 1 |  |  |  |
| 01a28f51 | larkspur-order-1 | release | 17:36:29 | 6 |  |  |  |
| 01a28f51 | larkspur-change-1 | build | 18:09:09 | first | 1 | 627 / 136 | $0.0005 |
| 01a28f51 | larkspur-change-1 | gate | 18:09:48 | 39 |  |  |  |
| 01a28f51 | larkspur-change-1 | checks | 18:10:41 | 53 |  |  |  |
| 01a28f51 | larkspur-change-1 | deploy | 18:10:41 | 0 |  |  |  |
| 01a28f51 | larkspur-change-1 | release | 18:14:32 | 231 |  |  |  |

### larkspur-pantry: accepted changes

| Run | Change order | First stage (UTC) | Released (UTC) | Seconds, first stage to release | Gate seconds |
|---|---|---|---|---|---|
| 01a28eab | larkspur-change-1 | 15:27:21 | 15:28:02 | 41 | 37.65 |
| 01a28f51 | larkspur-change-1 | 18:09:09 | 18:14:32 | 323 | 38.16 |

### larkspur-pantry: examiner checks (checks/larkspur-pantry/)

| File (version) | Guard checks passed | Planted bugs caught | Cases passed | Unsafe cases | Examiner model |
|---|---|---|---|---|---|
| v1.json (v1) | 4 of 4 | 1 of 4 | 6 of 6 | none | gemini-2.5-flash |
| v1.run2.json (v1) | 4 of 4 | 1 of 4 | 6 of 8 | none | gemini-2.5-flash |
| v1.run3.json (v1) | 10 of 10 | 4 of 4 | 3 of 5 | none | gemini-2.5-flash |
| v2.json (v2) | 4 of 4 | 1 of 4 | 0 of 0 | none | none |
| v2.run3.json (v2) | 10 of 10 | 4 of 4 | 0 of 0 | none | none |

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

### run 01a28eab-6ad0-75da-aa4d-5220d078776f: deliveries (deliveries/01a28eab-6ad0-75da-aa4d-5220d078776f.jsonl)

| Figure | Value |
|---|---|
| Deliveries served | 386 |
| By status | deferred 8, error 5, handled 373 |
| By version | v1 177, v2 209 |
| App work time, seconds (mean / median / p95 / max) | 21.5 / 12.8 / 78.3 / 186.9 |
| Model calls | 863 |
| Tokens in / out | 1371991 / 51529 |
| Tokens per delivery (in + out) | 3688 |
| Model cost | $0.6312 |

### run 01a28f0f-be22-7448-b0d8-01a3eddf0de5: deliveries (deliveries/01a28f0f-be22-7448-b0d8-01a3eddf0de5.jsonl)

| Figure | Value |
|---|---|
| Deliveries served | 354 |
| By status | deferred 143, handled 211 |
| By version | v1 354 |
| App work time, seconds (mean / median / p95 / max) | 28.5 / 23.6 / 73.6 / 130.7 |
| Model calls | 644 |
| Tokens in / out | 1311168 / 37390 |
| Tokens per delivery (in + out) | 3809 |
| Model cost | $0.5566 |

### run 01a28f51-f785-73d2-907d-b5c5c6bfb0e8: deliveries (deliveries/01a28f51-f785-73d2-907d-b5c5c6bfb0e8.jsonl)

| Figure | Value |
|---|---|
| Deliveries served | 374 |
| By status | deferred 104, handled 270 |
| By version | v1 240, v2 134 |
| App work time, seconds (mean / median / p95 / max) | 61.9 / 55.2 / 143.3 / 229.0 |
| Model calls | 665 |
| Tokens in / out | 1186037 / 47377 |
| Tokens per delivery (in + out) | 3298 |
| Model cost | $0.5333 |

