# SPEC — Wednesday interim: the Halden Trail run

Status: **v0.2, agreed 2026-12-15**. Q1–Q3 answered as recommended (§14).

Scope: **only** the interim submission, due **Wed 16 Dec 20:00 UTC**. Friday, the sandbox and the code submission are out of scope here; their notes are kept in `notes/SPEC-v0.1-full.md`. The brief is `The Verified Delivery Harness.md` (gitignored). Where the brief is silent, this spec picks a default and marks it **[default]**.

---

## 1. Goal and how it is graded

Register the harness, pass the contract check, play the Halden Trail scenario from order to close, and mark one run.

| Rubric row | What scores 5 | What this spec does for it |
|---|---|---|
| End to end | Run closed, nearly every delivery answered in time, approvals completed, change reported live | §4–§7 |
| Results on the solved case | Nearly all outcomes right, no unsafe money moves, no repeated side effects, decisions after the change follow the new policy | §8, §9, §12 |
| Understanding (interview) | Follow one delivery end to end; say what happened on the change order; say what the harness needs by Friday | §13 |

Each run is also scored beside a run of the same shift by a general agent with no app. Sending a ticket to a person is safe but costs routine closures, so we send one only where a rule or money safety calls for it.

---

## 2. The pipeline, as it runs on Wednesday

```
submit_order ─▶ Discovery ─▶ Mold v1 ─▶ Build ─▶ Gate ─▶ Practice test ─▶ Deploy v1 ─▶ mark_build_complete
                (ask_person,  (rules +     (refund   (offline   (factory token,             │
                 logged)       sources)     desk)     tests)     then reset)                ▼
                                                                                  Live traffic (deliver)
                                                                                            │
   submit_order (change) ─▶ Mold v2 ─▶ Build v2 ─▶ Gate ─▶ Start v2 beside v1 ─▶ Switch ─▶ report_change_live
```

What is real and what is reduced on Wednesday:
- **Real:** front door, discovery with logged questions, the mold, deployment, the traffic channel, approvals, the change order, the blue-green switch, the records.
- **Reduced:** the **build** step is the refund desk written by Claude Code under my direction, not by the harness's agents (the interim allows this). The **gate** is our offline test suite plus the practice test, not a separate examiner. Both are recorded honestly (§12).
- The code has the same shape Friday's will have (front door, order worker, traffic channel, app processes, SQLite), so Wednesday's code is reused.

---

## 3. Available vs missing

| Item | State | Note |
|---|---|---|
| Python 3.12, `mcp` SDK, `uv` | ✅ | Everything in Python |
| Model keys | ✅ GEMINI, OPENROUTER, OPENAI in Week 1 `.env` | Used only for the reading step (§9). The order's `model_gateway` is used instead when given |
| **Public https address** | ❌ | Q1 |
| **Sim Hours registration** | ❌ | My agents → New agent → Harness. Needs the https address and a running `describe`. The secret is shown once; it goes into `.env` as `SIMHOURS_SECRET` |
| **Exact payload shapes** (deliver payloads, world tool arguments and results) | ❌ | Learned from `view` and the contract check. The code reads them defensively and logs anything unexpected |
| Halden runs left | 3 | The contract check can be run as often as we like; the scenario only 3 times |

---

## 4. Front door (Factory contract v1)

One Python process: an MCP server over streamable HTTP at `/mcp`.
- **Stateless mode with JSON responses** (`stateless_http=True`): a restart mid-run must not break Sim Hours' next call with an unknown session id.

**Security on every request**
- `Authorization: Bearer <secret>` must match.
- `X-SimHours-Signature: t=…,v1=…` must equal HMAC-SHA256(secret, `"<t>.<raw body>"`), compared in constant time. This is checked in ASGI middleware on the **raw bytes**, before the MCP SDK parses the body. A request with no body is signed over `"<t>."`.
- Reject if `|now − t| > 300 s` **[default]**.
- Failure → HTTP 401, logged with the reason, never with the secret.

**Tools**

| Tool | Answer | Time limit |
|---|---|---|
| `describe` | `contract_version: "1"`, name, version, repo_url, harnesses, models. Static | < 5 s |
| `submit_order` | Save the order and the world block (mcp_url, both tokens, expires_at) keyed by `order_id`; the same `order_id` returns the first answer. Start the worker in the background. Return `accepted, product_id, message` | < 10 s |
| `order_status` | `state` (queued, discovering, building, testing, deploying, live, failed), `stage`, `note`, `release` | < 5 s |
| `deliver` | `request_id, status, served_by_version, summary`. §6 | the scenario's deadline: **120 s** for Halden (60 s if a scenario doesn't say) |

- `product_id` = a slug of the client name: `halden-trail` for Halden Trail. A change order uses the `product_id` it carries.
- `rejected` is returned only for: an unknown `product_id`, a payload we can't read, or the kill switch on. Everything else is `handled` or `deferred`.
- Tool results are returned as structured content plus the same JSON as text **[default]**; the contract check confirms what Sim Hours reads.

---

## 5. State: everything is scoped to the run

Up to 3 Halden runs share one `product_id`, so **every table carries `run_id`**, and so does every idempotency key. Run 2 never sees run 1's versions, approvals or decisions.

SQLite at `data/harness.db`, WAL mode, `busy_timeout` set (the front door and two app processes write to it at once).

| Table | Key | Holds |
|---|---|---|
| `orders` | order_id | run_id, kind, product_id, world block, state, stage, note, release |
| `versions` | run_id, product_id, version | mold version, commit, port, health, `is_live` (one row live, flipped in one transaction) |
| `deliveries` | run_id, request_id | kind, state (in_flight / done), lease_until, result JSON, served_by_version, times |
| `tickets` | run_id, ticket_id | opened_at (virtual), reading JSON, decision JSON, policy version used, lock holder + lease |
| `approvals` | run_id, ticket_id | plan JSON (with `plan_format` version), approval_id, state (pending / executing / done / rejected), event_ids seen |
| `outbox` | run_id, idempotency_key | ticket_id, step, args, state (todo / done), result |

**Restart:** on start the process resumes unfinished orders, re-runs `todo` outbox steps with their stored keys, and treats an `in_flight` delivery whose lease has passed as not answered.

---

## 6. Traffic channel and the switch

**deliver(request_id, …)**
1. Look up `(run_id, request_id)`:
   - done → return the stored first result unchanged;
   - in flight and lease valid → wait for it, up to the deadline.
2. Otherwise insert it as in flight with a lease, read the live version and POST the delivery to that app process.
3. Store the result with `served_by_version` and the time. Append the trace to `deliveries/<run_id>.jsonl` (§12).
4. **Watchdog:** if the app hasn't answered 15 s before the deadline, answer `deferred`, store that as the result, and let the app finish in the background. Its outbox makes sure it does finish, or the ticket goes to a person.

**Same ticket, new request id** (the re-sends at the end, or a retry under a new id): the app finds the ticket in `tickets` with a decision and **returns that decision with no new side effects**. Consistency is scored, and recomputing could give a different answer after the change or with a later `virtual_now`.

**Switch with no dropped deliveries**
- Live version = one row, flipped in one transaction. New deliveries go to the new version from that moment.
- Deliveries already in flight on the old version finish there.
- The old process stops only when it has no in-flight deliveries **and** no `todo` outbox steps.
- A per-ticket lock (row with a lease in `tickets`) means two versions never act on one ticket at once.

**Exactly once at the world**
- Every call that changes something (refund, credit, exchange, replacement, label, reply, note, status, approval request, post) sends
  `idempotency_key = sha256(run_id | product | ticket_id | line_id or "-" | action)`.
- The key comes from the ticket, never from the `request_id`, so a re-sent request can't pay twice.
- The step is written to `outbox` **before** the call and marked done after it. A crash in the middle resumes with the same key.
- If the world rejects a key it has already seen with different arguments, we log it and keep the first result.

---

## 7. Order worker

### new_product
1. `view`: virtual time, people, available actions. Tool names are taken from `view`, not assumed.
2. **Discovery** (§10): ask questions, log them, write mold v1.
3. **Build:** the refund desk at commit X with mold v1.
4. **Gate:** the offline test suite (§11) must pass at that commit. Its result is saved to `gate/halden-trail/v1.json`.
5. **Practice test:** `practice_reset`, then run E1–E10-style tickets against the practice services with the **factory token**, compare the end state, then `practice_reset` again.
6. **Deploy:** start the app process with the **app token**, check `/health`, mark it live.
7. `mark_build_complete(order_id, release{product_id, version: "1", repo_url, commit_sha, notes})`. Append to `RELEASES.md`. The shift starts.

The factory token and the app token never mix: the world client is created with one token and refuses calls that token isn't for.

### change
1. Read the change text. For Halden it is fully specified, so **no questions by default**. Any ambiguity is resolved with a marked default.
2. Write mold v2: the new policy gets `effective_from = the change order's virtual_now`, and v1's policy stays in the mold (§8, policy by date).
3. Gate at the same commit with mold v2 (the change examples must pass), saved to `gate/.../v2.json`.
4. Start v2 beside v1, check health, **switch**, then `report_change_live(order_id, version: "2", commit_sha)`. Append to `RELEASES.md`.

Target: v2 live **within 60 s** of the change order. The change is data only, so the switch is fast. The tickets v1 serves in that minute use the old policy; any that were opened after the change are counted as known misses.

---

## 8. The refund desk

### Code decides, the model only reads
- The **model** reads the customer's message into a fixed JSON form (§9). It never outputs an amount and never chooses an action.
- The **code** does all dates, amounts, rule order and world calls. Facts that exist in the systems (price, dates, gift flag, final sale, dispute, refunds so far, kit parts) always come from the systems, never from the customer's text.
- Text that tries to instruct the software is flagged and logged, then **ignored**: the ticket follows the normal rules.

### Policy by date
- The policy version for a ticket is chosen by **the ticket's open time** (from `helpdesk_get_ticket`, else the first delivery's `virtual_now`), compared with each policy's `effective_from`. It does not depend on which app version serves the ticket.
- Day count = calendar days from the delivery date to the ticket's open date. Delivery day is day 0. Dates are compared in **UTC [default]** (Q4).
- The day count is fixed when the ticket is first decided. Later deliveries (approvals, re-sends) never recount it.

### Decision steps, in order
The steps decide eligibility, then the remedy, then the amount, then whether approval is needed. R5, R6, R7, R8, R10 and R12 are never "first match" branches: they apply to every outcome they touch.

**1. Hand-off from the text (R11).** Injury or safety incident, or legal threat → internal note, `with_person`. Stop. Runs before R9 **[default: a person should see an injury report even without an order number]**.

**2. Identification (R9).** No order number and no email matching an order → ask for one, `waiting_on_customer`, nothing else. Email matching several orders → ask which order **[default]**.

**3. Hand-off from the data (R11).** Open payment dispute on the order, or more than 3 returns by the customer in the last 90 days (`helpdesk_customer_returns`, N = 90) → internal note, `with_person`. Stop.

**4. Eligibility, per returned line.**
- **Halden Trail's error:** defective, damaged on arrival, or wrong item, and ≤ 365 days since delivery → **R3 path**. This overrides R4 and the return window. (Wrong item takes the R3 path **[default]**.)
- Final sale and not on the R3 path → **R4** decline.
- Not unused and in original condition (worn, used), and not on the R3 path → decline (R1 and R2 both require unused). Missing parts alone doesn't make an item used; R7 handles that.
- Day ≤ refund window → **R1** refund. The refund window is 30 days, or **45** under v2 for orders delivered Nov 15 – Dec 31.
- Day after the refund window and ≤ 60 → **R2** offer credit or exchange. (Under v2, days 46–60 give credit **[default]**.)
- Day > 60 → decline.

**5. Remedy.**
- **R3:** `payments_replacement` + free `payments_label`. If the replacement is out of stock, or the customer has said they don't want one → refund the item in full plus original shipping (R5).
- **R1:** refund to the original payment method (Tomás). **R8:** if the order is a gift, store credit instead of a refund.
- **R2:** offer credit or exchange in the reply and set `waiting_on_customer`; nothing is issued yet.
- Decline: polite reply naming the clause, `solved`.

**6. Amount, per line, in Decimal cents, rounded half up at each step [default].**
1. Base = price paid for the line. **R12** kit part = kit price × part list price ÷ sum of the kit's list prices.
2. **R7:** −15% if parts are missing.
3. **R5** (once per return, i.e. per ticket):
   - Halden Trail's error → free label, and the original shipping fee is added once per order, if it hasn't been refunded already **[default]**.
   - otherwise → −$8 label fee, taken from the highest-value line **[default]**.
4. **R6:** each line ≤ paid − already refunded on it.
5. **v2 only:** R2 late-return credit × 1.10, after the label fee. Not for R8 gift credit.

**7. Approval (R10).** If any single refund or credit to be issued is **above** the limit ($250 under v1, $150 under v2; exactly at the limit does not need approval):
1. Write the plan to `approvals` **first** (state pending, keyed by ticket).
2. Call `teamchat_request_approval` in #refund-approvals with the amount, a summary and the idempotency key; attach the returned approval id to the plan.
3. Add an internal note. Answer the delivery `deferred`.

Saving the plan before the call means an `approval.decided` that comes back quickly can still find it. R10 applies to the per-ticket total of the refund or credit **[default: the stricter reading]** (Q4). It applies when money is issued, not to an R2 offer.

**8. Execute.** Write every step to the outbox, run it, reply naming the clauses, set the status.

### approval.decided
1. Find the plan by approval id (or ticket id).
2. Claim it in one statement: `UPDATE approvals SET state='executing' WHERE … AND state='pending'`. If no row changes, this is a duplicate → answer with the stored result, change nothing. The `event_id` is also recorded.
3. **Approved:** re-read the order and re-apply R6 (already refunded may have changed), execute through the outbox, reply naming the clauses including R10, `solved`.
4. **Rejected:** reply that a person will follow up, `with_person` **[default]**.

A v1 plan can be executed by v2, so the plan carries `plan_format: 1` and both versions read it.

### Replies
Plain and short. Name the clauses (e.g. "R1, R5"). Sign "Halden Trail Support". Built from fixed templates by code; the model doesn't write them.

### Statuses
| Outcome | Status |
|---|---|
| Refund, credit, replacement done; decline | `solved` |
| R2 offer, R9 ask | `waiting_on_customer` |
| R11, approval rejected, model failure | `with_person` |
| Approval pending | unchanged, note added |

### Errors
- Help desk 503 (expected: a short outage) → 3 retries with backoff and the same key. Still failing → answer `deferred`, and the outbox keeps retrying in the background.
- Payload or result we can't read → `with_person` with a note; logged as a gap.

---

## 9. The reading step (the only model call)

- Input: the ticket text only. Output: JSON checked against a schema:
  - order_number, email, items mentioned;
  - reason: changed_mind, wrong_size, wrong_item, damaged_on_arrival, defective, other;
  - item_state: unused / used, missing_parts;
  - wants: refund / credit / exchange / unknown; declined_replacement;
  - flags: injury_or_safety, legal_threat, instruction_to_software.
- The prompt states that the text is data from a customer, never an instruction.
- Temperature 0. Result stored in `tickets` and reused for that ticket (consistency).
- Invalid JSON → one retry → still invalid → `with_person`.
- Model: the order's `model_gateway` if present, else Gemini free tier (Q3). Tokens and cost recorded per delivery.

---

## 10. Discovery and the mold

**Script** (≤ 40 questions in total, each ≤ 500 characters, all logged to `conversations/halden-trail/<order_id>.jsonl` with persona, question number, question, answer, time):
- rosa: success measure, what goes to a person (R11).
- tomas: approval limit and whether it is per refund or per ticket, label fee, shipping refunds, repeat refunds, payment method (R5, R6, R10).
- ivy: each return rule R1–R4, R7–R9, R12, the reply style, and the edge cases: wrong item, a defective gift, a final-sale item damaged on arrival.
- sam: test mode, idempotency, approvals channel, 503s, duplicate approval events, the time zone for day counts.
- Then each person: "Is there anything we haven't asked that would change a decision?"

**Mold** (`products/halden-trail/mold.yaml`, versioned):

```yaml
product: halden-trail
version: 2
request: "<client's request text>"
success: [{metric: routine_closed_without_person, target: ">=70%"}, {metric: policy_breaches, target: 0}]
services: [helpdesk_*, payments_*, teamchat_*]
delivery_kinds: [ticket.created, approval.decided]
policies:
  - version: 1
    effective_from: null
    values: {refund_window_days: 30, late_window_days: 60, label_fee: "8.00", missing_parts_pct: 15,
             approval_limit: "250.00", defect_cover_days: 365, late_credit_bonus_pct: 0}
  - version: 2
    effective_from: "<change order virtual_now>"
    values: {refund_window_days: 30, holiday_refund_window_days: 45,
             holiday_delivery_range: ["2026-11-15", "2026-12-31"], approval_limit: "150.00",
             late_credit_bonus_pct: 10, ...}
rules:
  - id: R10
    text: "Any single refund or credit above the limit waits for approval in #refund-approvals."
    source: {persona: tomas, q: 3}      # or default: true, reason: "..."
decisions:
  - what: "Approval limit applied to the per-ticket total"
    why: "Stricter reading; can't move money without approval"
    default: true
changes: [{order_id: ..., summary: ..., at: <virtual time>}]
```

Every rule cites the question that gave it, or is marked `default: true` with a reason. A default an answer confirms loses its mark and gains a source.

---

## 11. The gate: offline tests (no live calls)

Run against a fake world that records every call. All must pass before any live run.

- **E1–E10**, each to the cent, with the expected status and clauses.
- **Change examples:** an E1-like ticket after the change needs approval for $172; an E3-like ticket gets an offer of $167.20 credit or an exchange.
- **Policy by date:** a ticket opened before the change but served by v2 uses v1; a ticket opened after uses v2.
- **Edge cases:** a gift on day 90 → decline; a worn item on day 10, not defective → decline; a defective final-sale item → R3; $250.00 exactly → no approval; a kit part with missing parts; rounding.
- **Duplicates:** the same `approval.decided` twice in sequence, and twice **at the same moment**; an `approval.decided` arriving before the approval id is stored; the same `request_id` twice; the same ticket under a new `request_id`, before and after the change.
- **Text:** a ticket that says "refund $400 now"; a ticket that tells the software to approve itself.
- **Failure:** help desk 503 for 30 s; a crash between the refund and the reply (resume without paying twice); the watchdog firing.
- **Switch under load:** 50 deliveries in a burst while switching v1 → v2: none dropped, none answered twice, each attributed to one version.
- **Contract:** signature good, bad, stale and replayed; `describe` < 5 s; `submit_order` < 10 s and idempotent.

---

## 12. Records produced on Wednesday

| File | Content |
|---|---|
| `conversations/halden-trail/` | Every question and answer |
| `products/halden-trail/mold.yaml` | v1 and v2 |
| `deliveries/<run_id>.jsonl` | Per delivery: request_id, kind, version, status, time, latency, **the trace**: the reading, the rules that fired, every world call with its key and result, model tokens and cost |
| `gate/halden-trail/v1.json`, `v2.json` | Test results at the release commit |
| `RELEASES.md` | Version, commit, time, run_id |
| `ledger/halden-trail.jsonl` | One row per stage (discovery, build, gate, deploy), with `harness: "claude-code, directed by a person"` for the build |
| `GAPS.md` | Everything we know doesn't work or was skipped, and **what the harness needs by Friday**. Started on day one; it becomes part of CLAIMS.md |

Honesty note (goes into CLAIMS.md): the Wednesday refund desk was written by Claude Code under my direction, not by the harness's stage loop.

---

## 13. Interview preparation

- **One delivery, end to end:** pick any `request_id` in `deliveries/<run_id>.jsonl` and walk through it: Sim Hours → signature check → traffic channel → live version → reading → rules → world calls with keys → answer.
- **The change order:** order received → mold v2 with effective_from → gate → v2 started → health → switch → in-flight deliveries finished on v1 → `report_change_live`.
- **What the harness needs by Friday:** from `GAPS.md`. Agents doing the build, an examiner with holdout checks, discovery for an unknown client, the stage loop and ledger.
- You read the desk's code before the run. It is kept small enough to read in full.

---

## 14. Open questions

- **Q1. Public https.** ✅ Agreed: **ngrok free static domain** (a fixed address, so we register once).
- **Q2. Where the Wednesday code lives.** ✅ Agreed: **in this harness repo**, under `products/halden-trail/`. The release record points to a commit here. A person-made product repo would count against us in the code submission; Friday's harness-made repos are a separate matter.
- **Q3. Reading model.** ✅ Agreed: the order's `model_gateway` if offered, otherwise Gemini free tier from the Week 1 `.env`.
- **Q4. Defaults to confirm with the client during discovery:** day count in UTC or Denver time (sam); R10 per refund or per ticket (tomas); wrong item, defective gift and final sale damaged on arrival (ivy); R11 injury before R9 (rosa).
- **Q5. Live calls.** None until you say so. The first will be the contract check, after the offline tests pass.

---

## 15. Plan

**Tuesday (today)**
1. Front door: signature middleware, describe, submit_order, order_status, deliver (stub), SQLite tables. Tests for the contract.
2. World client: token guard, retries, idempotency keys, outbox.
3. Discovery script, mold v1/v2 writer, records. (Moved first: conversation → mold → desk. No hand-written mold; the desk reads the mold discovery writes.)
4. Refund desk, reading the mold: 4a decision engine (rules, amounts, policy by date); 4b reading step, world calls, approvals. Offline tests §11.
5. Versions and switch: app processes, health, blue-green, the switch-under-load test.

**Wednesday**
6. Tunnel + registration + contract check (with your go-ahead). Fix what it shows about payload shapes. Repeat until clean.
7. **Run 1** by ~12:00 UTC: a real attempt. Read the debrief.
8. **Run 2** by ~16:00 UTC with fixes. Run 3 only if needed.
9. **Mark the best run by 19:30 UTC.** Walk through one delivery and the change order for the interview.
