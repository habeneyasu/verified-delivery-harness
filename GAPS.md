# GAPS

Known gaps, shortcuts and what the harness still needs. Kept from day one (SPEC §12); it feeds CLAIMS.md.
Each entry: what, why it matters, status.

## Closed

- G3 world client: done in task 2 (`harness/world.py`).
- G1 deliver stub, G4 no watchdog, G20 no retry loop: done in task 5a (`harness/versions.py`, `harness/app.py`).
- G2 no order worker, G14 discovery not called: done in task 5b (`harness/worker.py`).
- G8 payload shapes, G10 token header, G11 retryable errors, G17 shipping refund: settled by the contract check and rehearsal runs (task 6): real tool names and arguments, Bearer token, service errors as `status: error` envelopes, refunds per order in cents.
- G26 returns history, G27 money-only orders, G28 missing tools: Halden has `helpdesk_customer_returns`, `payments_get_order` with lines, and every tool the desk uses (task 6c, from the practice copy).
- G24 (partly): a failed order can be re-run from its saved conversation with `data/RETRY` and a restart; no question is asked twice (task 6c).
- Run 1 findings (task 6d): webhooks are checked with the run's `webhook_secret` too; a delivery that arrives while a change is going live is answered `deferred` and finished by the new version; every delivery is answered within 30 s; a pending approval is also looked up every 30 s in case its webhook is lost; discovery adds 17 short, single-topic questions (50 in all).
- G15 mold overwritten: each released mold is also kept as `products/<id>/mold.v<N>.yaml`; v1 runs from its own copy (task 5b).

## Open

| # | Gap | Why it matters | Status |
|---|---|---|---|
| G5 | World tokens are stored in plain text in SQLite (`data/`, gitignored) | Anyone with the machine can read them | Accepted for a local harness; revisit for the sandbox |
| G6 | `run_for_product` picks the latest run that ordered a product; two runs of one product at the same time would collide | Wrong run's state | Accepted: runs are sequential |
| G7 | A delivery answered `rejected` by the kill switch stays `rejected` after the switch is turned off | First-result rule of the contract | By design |
| G12 | One short MCP session per world call (an extra round trip each) | Slower bursts | Accepted for Wednesday; reuse sessions if latency shows in the run |
| G13 | Mold values are read from answers with strict patterns (one clear $, %, day figure, or keyword). An answer worded differently falls back to a marked default | A rule the person stated could be missed (shows as a default in the mold) | Read the mold after run 1; a model-based reader is Friday's work |
| G16 | Decision-engine defaults in code, not yet in the mold: a return with any line that is not Halden Trail's error pays the $8 label once, from its highest-value line; shipping is refunded only with a refund, not with a replacement; within the refund window a customer asking for an exchange gets one; R2 always offers (never issues) credit | Possible outcome misses if the scenario expects otherwise | Check against run 1's debrief; move into the mold if confirmed |
| G18 | Reader default models (gemini-2.5-flash / gpt-4.1-mini) are assumptions; `READER_MODEL` overrides | The reading step fails if the model name is wrong (tickets then go to a person) | Check with one live call before run 1 |
| G19 | Items are matched to order lines by name; with one line, that line is the item; no match on a multi-line order asks the customer | A mismatch asks instead of deciding | Watch in run 1 |
| G21 | R11 hand-offs add an internal note and `with_person`, with no reply to the customer (per SPEC §8) | If the scenario expects an acknowledgement, a miss | Check run 1's debrief |
| G22 | The practice test is reduced to `practice_reset`, `view`, `practice_reset` (not fatal). No E1–E10 tickets are run against the practice services | The first real world calls of the desk happen in live traffic | Needs the payload shapes (G8); after the contract check |
| G23 | The gate checks the brief's examples against the mold, so it catches only values those examples exercise: a misread label fee or window fails, but an approval limit of $300 instead of $250 passes (E2 is $412; the boundary test is $250) | A misread limit could ship | Read the mold's `sources` after discovery; add boundary examples per value on Friday |
| G24 | An order the front door restarts in the middle of (discovering … deploying) is not resumed; it stays in that state | A restart during the build loses the order | Don't restart during discovery or deploy; resuming orders is Friday's work |
| G25 | Model cost is not recorded: only model name and tokens per reading (free tier, no price) | §12 asks for cost | Accepted for Wednesday |
| G29 | An exchange needs the new item's sku, which the desk cannot choose (a different size, a different item), so an exchange request goes to a person | Fewer tickets close without the team | Accepted for Wednesday |
| G30 | `payments_label(free=false)` is called and the $8 fee is also taken off the refund (R5). If the label tool itself charges the customer, the fee is taken twice | A refund $8 short | Unverified: a write on the practice copy would settle it |
| G31 | Days are counted from the ticket's `created_at`; the brief counts from `virtual_now`. They differ only when a ticket is delivered on a later local day than it was opened | An off-by-one at a window edge | Accepted for Wednesday |
| G9 | Wednesday's refund desk is written by Claude Code under a person's direction, not by the harness's agents | Not yet a "dark factory" build | Disclosed; Friday's work |

## What the harness needs by Friday (not in scope for Wednesday)

- Agents doing the build (stage loop with routing and a ledger).
- An examiner on a different model writing holdout checks the builders cannot read; mutation testing.
- Discovery for an unknown client (adaptive questions, not a fixed script).
- Product repositories and issues created under the harness's own identity.
- The container running in the Sim Hours sandbox with its model gateway and git remote.
