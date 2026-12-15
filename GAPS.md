# GAPS

Known gaps, shortcuts and what the harness still needs. Kept from day one (SPEC §12); it feeds CLAIMS.md.
Each entry: what, why it matters, status.

## Closed

- G3 world client: done in task 2 (`harness/world.py`).

## Open

| # | Gap | Why it matters | Status |
|---|---|---|---|
| G1 | `deliver` is a stub: every product answers `rejected` (no live version yet) | No live traffic is handled | Task 4 |
| G2 | No order worker: `submit_order` records the order, nothing runs it | No discovery, build or release | Tasks 2–5 |
| G4 | No watchdog on `deliver`: a slow app could exceed the deadline | Missed deliveries | Task 4 |
| G5 | World tokens are stored in plain text in SQLite (`data/`, gitignored) | Anyone with the machine can read them | Accepted for a local harness; revisit for the sandbox |
| G6 | `run_for_product` picks the latest run that ordered a product; two runs of one product at the same time would collide | Wrong run's state | Accepted: runs are sequential |
| G7 | A delivery answered `rejected` by the kill switch stays `rejected` after the switch is turned off | First-result rule of the contract | By design |
| G8 | Real payload shapes (deliver payloads, world tool arguments) are unknown until the contract check | Code reads them defensively, but may miss fields | Task 6 |
| G10 | The world token is sent as `Authorization: Bearer <token>`; the brief does not say how | Every world call fails if wrong | Confirm in the contract check |
| G11 | "Retryable" is recognised by text (503, unavailable, timeout) or a transport error | A differently worded outage would not be retried | Confirm the real 503 shape in the contract check |
| G12 | One short MCP session per world call (an extra round trip each) | Slower bursts | Accepted for Wednesday; reuse sessions if latency shows in the run |
| G13 | Mold values are read from answers with strict patterns (one clear $, %, day figure, or keyword). An answer worded differently falls back to a marked default | A rule the person stated could be missed (shows as a default in the mold) | Read the mold after run 1; a model-based reader is Friday's work |
| G14 | Discovery and the mold writer exist but are not yet called by an order worker | No discovery happens in a run yet | Task 5 |
| G15 | One `mold.yaml` per product: a new run overwrites the previous run's mold (each run's conversation log is kept) | Only the last run's mold is on disk | Commit the mold of the marked run |
| G16 | Decision-engine defaults in code, not yet in the mold: a return with any line that is not Halden Trail's error pays the $8 label once, from its highest-value line; shipping is refunded only with a refund, not with a replacement; within the refund window a customer asking for an exchange gets one; R2 always offers (never issues) credit | Possible outcome misses if the scenario expects otherwise | Check against run 1's debrief; move into the mold if confirmed |
| G17 | The shipping refund is a separate `refund_shipping` action, because `payments_refund` refuses more than a line's remaining amount | How the world refunds shipping is unknown | Confirm in the contract check / practice copy |
| G18 | Reader default models (gemini-2.5-flash / gpt-4.1-mini) are assumptions; `READER_MODEL` overrides | The reading step fails if the model name is wrong (tickets then go to a person) | Check with one live call before run 1 |
| G19 | Items are matched to order lines by name; with one line, that line is the item; no match on a multi-line order asks the customer | A mismatch asks instead of deciding | Watch in run 1 |
| G20 | `Desk.retry_pending()` (finish deferred work after an outage) exists but nothing calls it on a timer yet | Deferred tickets stay unfinished | Task 5 (background loop) |
| G21 | R11 hand-offs add an internal note and `with_person`, with no reply to the customer (per SPEC §8) | If the scenario expects an acknowledgement, a miss | Check run 1's debrief |
| G9 | Wednesday's refund desk is written by Claude Code under a person's direction, not by the harness's agents | Not yet a "dark factory" build | Disclosed; Friday's work |

## What the harness needs by Friday (not in scope for Wednesday)

- Agents doing the build (stage loop with routing and a ledger).
- An examiner on a different model writing holdout checks the builders cannot read; mutation testing.
- Discovery for an unknown client (adaptive questions, not a fixed script).
- Product repositories and issues created under the harness's own identity.
- The container running in the Sim Hours sandbox with its model gateway and git remote.
