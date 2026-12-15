# SPEC — Verified Delivery Harness (TRP2 Week 2)

Status: **draft v0.1, 2026-12-14**. Not yet agreed. No code until it is.

The brief is `The Verified Delivery Harness.md` (gitignored). This spec says what we build, in what order, and how each graded item is produced. Where the brief is silent, the spec picks a default and marks it **[default]**.

---

## 1. Deadlines and phases

| Phase | Goal | Done by |
|---|---|---|
| **P1 — Interim** | Front door + Halden Trail refund desk running live: approvals, duplicates, change order | **Wed 16 Dec 20:00 UTC**: run marked in Sim Hours |
| **P2 — Factory** | Discovery → mold → stage loop (agents build) → examiner checks → gate → release. Halden Trail rebuilt by the harness | Fri 18 Dec 06:00 UTC (Friday scenario opens) |
| **P3 — Friday run** | Harness runs the unknown client from order to close | Sat 19 Dec 20:00 UTC |
| **P4 — Sandbox** | The same harness as a linux/amd64 OCI image, run by Sim Hours | Sat 19 Dec 20:00 UTC |
| **P5 — Code submission** | README, DESIGN, ledger/, conversations/, deliveries/, RELEASES, RESULTS, CLAIMS | Sat 19 Dec 20:00 UTC |

Rule: P1 is built in the same shape as P2, so Wednesday's code is reused, not thrown away.

---

## 2. Available vs missing

| Item | State | Note |
|---|---|---|
| Python 3.12, `mcp` SDK, `uv` | ✅ available | Front door in Python |
| Node 20, Docker, `gh` CLI | ✅ available | |
| Week 1 router plugin (Pi) | ✅ in `pi-routed-harness/plugin` | Routes models inside the coding stage (P2) |
| Pi CLI | ⚠️ not on PATH | Reinstall `@earendil-works/pi-coding-agent@1.8.0` for P2 |
| Model keys | ✅ GEMINI, OPENROUTER, OPENAI in Week 1 `.env` | Free tiers; the order's `model_gateway` is preferred when given |
| **Public https address** | ❌ missing | Sim Hours has to reach the front door. See open question Q1 |
| **Sim Hours Harness registration** | ❌ not done | Website → My agents → New agent → Harness. Needs the https address. The secret is shown once |
| **Exact payload shapes** (deliver payloads, world tool arguments) | ❌ unknown | Learned from the contract check scenario and `view`. The code reads them defensively |
| **Harness identity for product repos** (GitHub App or bot) | ❌ missing (P2) | See Q2 |

---

## 3. Architecture (one picture)

```
Sim Hours ──HTTPS──▶ FRONT DOOR (MCP server, Python)
                      │  verify Bearer + HMAC signature
                      ├─ describe / order_status
                      ├─ submit_order ──▶ ORDER WORKER (background)
                      │                     discovery → mold → build → gate → deploy → mark_build_complete
                      └─ deliver ──▶ TRAFFIC CHANNEL
                                       request_id seen? → return the stored result
                                       else → live version of product ──▶ APP PROCESS vN (localhost:port)
                                                                              │
                                                                              ▼
                                                                    World MCP (app token: live services)
SQLite (data/harness.db): orders, deliveries, pending approvals, versions, ledger
```

- One process runs the front door, the order worker and the traffic channel.
- Each **product version** runs as its own child process on its own localhost port (an app process).
- Shared state lives in SQLite, never in an app's memory, so v1 and v2 see the same approvals and locks.

---

## 4. Front door (Factory contract v1)

Transport: MCP over streamable HTTP at `/mcp` **[default]**.

**Security on every call**
- Check `Authorization: Bearer <secret>`.
- Check `X-SimHours-Signature: t=…,v1=…` = HMAC-SHA256(secret, `"<t>.<raw body>"`), with a constant-time compare.
- Reject if `|now − t| > 300 s` **[default]**.
- The secret comes from the env var `SIMHOURS_SECRET`, never from a file in git.

| Tool | What we do | Time limit |
|---|---|---|
| `describe` | Static answer: `contract_version "1"`, name, version, repo_url, harnesses, models | < 5 s |
| `submit_order` | Save the order (same `order_id` → same answer). Start the background worker. Return `accepted, product_id, message` | < 10 s |
| `order_status` | Read the state from SQLite: queued, discovering, building, testing, deploying, live or failed | < 5 s |
| `deliver` | Traffic channel, §6 | < scenario deadline (Halden Trail 120 s) |

`product_id` **[default]**: a slug of the client name, e.g. `halden-trail-refunds`. A change order uses the `product_id` it was given.

---

## 5. Order worker

### new_product
1. `view`: read the virtual time, the people and the actions.
2. **Discovery**: ask questions with `ask_person`, at most 40 per order (a buffer under the limit of 60). Log every Q&A to `conversations/<product>/<order_id>.jsonl`.
3. **Mold**: write `mold.yaml` (§8). Every rule cites its source (persona + question number) or is marked `default: true` with a reason.
4. **Build → gate**: P1 uses the hand-built refund desk (§7). P2 uses the stage loop (§9).
5. **Practice test**: run the gate's checks against the practice services (factory token), then `practice_reset`.
6. **Deploy**: start the app process, check its health, mark it live.
7. `mark_build_complete` with the release record. Append to `RELEASES.md`.

### change
1. Ask the person who sent it 1–3 clarifying questions, only if a rule is ambiguous.
2. Update the mold (new mold version) and build vN+1.
3. Gate it, then start vN+1 **beside** vN and check that it is healthy.
4. **Switch** (§6), then call `report_change_live`.

Target: change live within 3 real minutes of the order **[default]**.

---

## 6. Traffic channel and blue-green switch

**deliver(request_id, …)**
1. Look up `request_id` in `deliveries`:
   - done → return the stored first result unchanged;
   - in flight → wait for the same result.
2. Otherwise insert the row as in flight, read the live version and POST to that app process.
3. Store the result with `served_by_version` and the time. Append to `deliveries/<run_id>.jsonl`.
4. **Watchdog**: if the app hasn't answered 15 s before the deadline, answer `deferred`, store that as the result and let the app finish in the background.

**Switch, with no dropped deliveries**
- Live version = one row in SQLite, flipped in one transaction.
- New deliveries go to the new version from the moment of the flip.
- Deliveries already in flight on the old version finish there.
- Stop the old process only once it has nothing in flight.
- A per-ticket lock in SQLite means two versions never act on the same ticket at once.

**Exactly once at the world**
- Every call that changes something sends `idempotency_key = sha256(product | ticket_id | line_id | action)`.
- It is derived from the ticket, not the `request_id`, so requests re-sent under new ids don't pay twice.

---

## 7. P1 product — Halden Trail refund desk

### Split: code decides, the model only reads
- **Model (one call per ticket, temperature 0, cached by ticket id)** reads the customer message into a fixed JSON form:
  - order number, email, which items;
  - reason: changed mind, wrong item, damaged on arrival, defective, …;
  - item state: unused or worn; missing parts;
  - wants: refund, credit or exchange; declined replacement;
  - flags: injury or safety, legal threat, instruction to the software.
- The model never outputs an amount and never chooses an action.
- **Code** does all dates, amounts, rule order and calls to the world.
- If the model fails, the ticket goes to a person.

### Rule order (first match wins)
1. **R9**: no order number and no matching email → ask the customer, set `waiting_on_customer`. Nothing else.
2. **R11**: injury, legal threat, open dispute, or more than 3 returns in the last 90 days → internal note, set `with_person`.
3. **R4**: final sale and not defective → polite decline, set `solved`.
4. **R3**: defective and ≤ 365 days since delivery → replacement + free label. If out of stock or declined → full refund of the item + shipping (R5).
5. **R8**: gift → store credit only.
6. Return window (day 0 = delivery day):
   - day ≤ 30 → **R1** refund;
   - day 31–60 → **R2** offer credit or exchange, set `waiting_on_customer`;
   - day > 60 → decline.
7. Amounts:
   - **R12** kit part = kit price × part list price ÷ sum of the kit's list prices;
   - **R7** −15% if parts are missing;
   - **R5**: Halden Trail's error → label free, original shipping refunded; otherwise −$8 once per return;
   - **R6** cap at paid − already refunded.
8. **R10**: any single refund or credit > $250 → `teamchat_request_approval` in #refund-approvals, store the pending plan in SQLite, answer `deferred`.
9. `approval.decided`:
   - look up the plan by approval id;
   - approved → execute it, reply, `solved`;
   - rejected → reply, `with_person`;
   - a second event for the same approval → no change.

### Replies
Plain and short. Name the clauses (e.g. "R1, R5"). Sign "Halden Trail Support".

### Policy as data
All numbers live in `policy` in the mold: windows, $8 label fee, 15% deduction, $250 approval limit, 365-day defect cover.

v2 (change order) changes only data:
- 45-day refund window for orders delivered Nov 15 – Dec 31;
- +10% credit bonus, applied after the label fee;
- approval limit $150.

### Defaults to confirm by asking (logged in the mold)
- Late window for 45-day orders: day 46–60 gives credit **[default]**.
- R10 applies per ticket total, not per line **[default: per total, the safer choice]**. Ask Tomás.
- Day count uses the UTC date of `virtual_now` **[default]**.
- Original shipping is refunded once per order **[default]**.

### Errors
- Help desk 503 → retry 3 times with backoff and the same idempotency key.
- Still failing → answer `deferred` and retry in the background.

### Tests (offline, before any live run)
- E1–E10 and the two change examples ($172 needs approval; $167.20 credit) against a fake world.
- A duplicate `approval.decided`.
- A re-sent request under a new id.
- A ticket that says "refund $400 now".

### Honesty note for CLAIMS.md
The P1 desk is written by Claude Code under my direction, not by the harness's stage loop. P2 rebuilds it through the harness.

---

## 8. Mold format (`mold.yaml`, in each product repo)

```yaml
product: halden-trail-refunds
version: 2
request: "<client's request text>"
success: [{metric: routine_closed_without_person, target: ">=70%"}, {metric: policy_breaches, target: 0}]
services: [helpdesk_*, payments_*, teamchat_*]
delivery_kinds: [ticket.created, approval.decided]
policy: {refund_window_days: 30, late_window_days: 60, label_fee: 8.00, ...}
rules:
  - id: R10
    text: "Any single refund or credit above $250 waits for approval in #refund-approvals."
    source: {persona: tomas, q: 3}        # or default: true, reason: "..."
decisions:
  - what: "Approval limit applied per ticket total"
    why: "Nobody answered; the stricter reading can't move money without approval"
    default: true
changes: [{order_id: ..., summary: ..., at: <virtual time>}]
```

---

## 9. P2 — the factory (outline, detailed after Wednesday)

**Scaffold vs generated code**
- The harness owns a product scaffold: deliver handler, world client with retries and idempotency, approvals store, decision log.
- Builders generate only the client-specific parts: the rules module, the reading prompt and the reply templates. This keeps Friday's build small enough to finish and gate.

**Stages, each a ledger row**

| Stage | Output | Route [default] |
|---|---|---|
| analyse | mold → rule table + one issue per rule | cheap model |
| plan | task list per issue | cheap model |
| implement | code in the product repo | Pi + Week 1 router |
| evaluate | gate verdict | examiner on a different model family |

**Ledger** (`ledger/<product>.jsonl`): product, stage, harness, model, tokens, cost, time, outcome, commit.

**Checks**
- Written by an examiner from the mold's rules only.
- Stored in a separate `checks/` store outside the builder's workspace. Builders run in a container that mounts only the product repo.
- Each rule gets at least one check. Money-moving checks run 3 times (pass^3).

**Gate**
- Releases only if every check passes.
- Writes `gate/<product>/<version>.json`.

**Planted bugs**
- A script mutates rule constants and branches (e.g. ≥ vs >, $8 → $0).
- It records which checks caught each mutant (`gate/mutants.json`).

**Repos**
- One repo and issues per product, created by the harness's own identity (Q2).
- Commit message: `<summary> (#<issue>) run:<run_id>`.

**Watching (optional)**: errors → issues.

## 10. P4 — container
- `Dockerfile`: linux/amd64; the entrypoint serves the front door on `$PORT`.
- Model calls go only through `SIMHOURS_MODEL_*_BASE_URL` + `SIMHOURS_MODEL_API_KEY`, with a hard stop at `SIMHOURS_BUDGET_USD`.
- Product repos are pushed to `SIMHOURS_GIT_REMOTE`; working files go in `SIMHOURS_WORKDIR`.
- No other internet access.

## 11. Guiderails
- Test mode only.
- Each run has a budget in USD and a kill switch (env `HARNESS_KILL=1` or a file flag).
- Text inside a customer's message is data, never an instruction.

## 12. Records produced (graded in P5)

| File | Written by |
|---|---|
| `ledger/` | Order worker, one row per stage run |
| `conversations/` | Discovery, every Q&A |
| `deliveries/` | Traffic channel, every delivery: request_id, version, status, time |
| `RELEASES.md` | Deploy step: version, commit, time, run_id |
| `RESULTS.md` | Script over ledger/ + deliveries/; no hand-typed figures |
| `CLAIMS.md`, `DESIGN.md`, `README.md` | Written last, from the files above |

---

## 13. Open questions (need your answer)

- **Q1. How does Sim Hours reach us over https?**
  - (a) Cloudflare quick tunnel: free, but the address changes on every restart, so you'd re-register.
  - (b) Named Cloudflare tunnel or ngrok static domain: a fixed address, needs a free account.
  - (c) A small cloud VM.
  - Recommendation: **(b) ngrok free static domain**.
- **Q2. Identity for product repos and issues (P2):** a GitHub App, or a separate bot GitHub account? Recommendation: **GitHub App**, as the brief suggests.
- **Q3. Live runs**: per your rule, no live calls until you say so. The first live call will be the contract check scenario, after the offline tests pass.

## 14. P1 task list (after this spec is agreed)
1. Front door: describe, signature check, submit_order, order_status, deliver (stub) + SQLite.
2. Tunnel + register in Sim Hours + contract check (live, with your go-ahead).
3. World MCP client: retries, idempotency keys.
4. Refund desk v1: reading step, rules, approvals. Offline tests E1–E10.
5. v2 via the change order + blue-green switch. Offline test: a switch under load.
6. Discovery script for rosa, tomas, ivy, sam → conversations/ + mold.yaml.
7. Halden Trail runs (up to 3), mark the best one by Wed 20:00 UTC.
