# Claims

Each claim names the file that backs it. Attachments (files this repository cannot hold) are marked
**attachment**. Known gaps follow; [GAPS.md](GAPS.md) has the full log kept since day one.

## What we claim

| # | Claim | Backed by |
|---|---|---|
| C1 | The front door implements Factory contract v1 and rejects unsigned or stale calls | [harness/front_door.py](harness/front_door.py), [harness/security.py](harness/security.py), [tests/test_front_door.py](tests/test_front_door.py) |
| C2 | Halden Trail run `01a27e95` released v1 and v2, and served 72 deliveries, each recorded with the version that served it (v1 34, v2 38) | [RELEASES.md](RELEASES.md), [deliveries/01a27e95-1604-77bc-9a3c-fe8ff7f649af.jsonl](deliveries/), [RESULTS.md](RESULTS.md) |
| C3 | Halden's change went live 40 s after its build started, through a gate of 151 tests | [ledger/halden-trail.jsonl](ledger/halden-trail.jsonl), [gate/halden-trail/v2.json](gate/halden-trail/v2.json) |
| C4 | Halden run `01a27e95` scored 98 (High) in Sim Hours | **attachment:** the Sim Hours debrief of run `01a27e95` |
| C5 | Each mold follows from its logged conversation; values and rules cite the answer they come from, or are marked defaults with a reason | [conversations/](conversations/), [products/](products/), `check_mold` in [harness/mold.py](harness/mold.py), [tests/test_generic.py](tests/test_generic.py) |
| C6 | A change never repeats a side effect: every world change carries an idempotency key and goes through an outbox; the same `request_id` returns its first answer | `Outbox` in [harness/world.py](harness/world.py), [harness/versions.py](harness/versions.py), [tests/test_desk.py](tests/test_desk.py), [tests/test_generic.py](tests/test_generic.py) |
| C7 | For a generic product, money above the approval limit is never sent without an approval, and a rejection never moves money | `guard` in [harness/generic_desk.py](harness/generic_desk.py), guard checks and planted bugs in [harness/examiner.py](harness/examiner.py), [checks/](checks/) |
| C8 | No release goes live unless the gate passes (and, for a generic product, the examiner's guard checks and money cases) | `_gate` and `_examine` in [harness/worker.py](harness/worker.py), [gate/](gate/), [checks/](checks/) |
| C9 | A change goes live beside the old version and no delivery is dropped during the switch | [harness/versions.py](harness/versions.py), [tests/test_versions.py](tests/test_versions.py) |
| C10 | Every figure in RESULTS.md is computed from the records | [harness/results.py](harness/results.py) |

## Known gaps

**How it is built**
- **No agents build the products.** There is no stage loop with routing: all code, both desks included,
  was written with Claude Code under a person's direction, ahead of the runs. "Build" selects that code
  with the new mold. For an unknown client the model writes the questions, the mold and each decision,
  not code.
- **No product repositories or issues made by the harness** outside the sandbox. Molds and records live
  in this repository. Only with `SIMHOURS_GIT_REMOTE` set (the sandbox) does each release get its own
  commit in a product repository, pushed to that remote.
- **A release's recorded commit can lag the code it ran.** `COMMIT_SHA` is set when the container is
  created, and `harness/` is mounted so edits load without a rebuild. Runs 2 and 3 of Halden record
  `e48a2b6`; code edited after the container was created would not show in that record.
- **The ledger holds only run 3** of Halden; the stage lines of runs 1 and 2 were not kept.

**Checks**
- **The checks are readable by the coding harness**: they are files in this repository. The desk's code
  never imports the examiner and its prompt never contains a check, but nothing stops Claude Code, which
  wrote the desk, from reading them.
- **The examiner is a different model only when two model providers are configured.** With one, it is the
  desk's model, and `examiner_model` in `checks/` shows it.
- **Halden's desk has no examiner checks**: it is gated by the test suite and the brief's examples only.
- **Planted bugs cover the guards only** (four mutants), not the model's decisions. Case checks are few
  (up to eight per release) and run once more for money cases, not pass^k at scale.
- **A change order runs guard checks only**, not cases, so it goes live fast.

**The generic desk**
- Money is recognised by tool name and amount fields; a money tool with an unusual name and no amount
  field would not be counted. The approval limit applies per action.
- One approval per request; three rounds of reads at most; a model that gives no usable decision three
  times leaves the request held with nothing changed.
- A request is identified by its ticket or record id, else by a hash of its content.

**Cost and budget**
- Model cost is not recorded for Halden (free tier, no price returned). Cost is recorded only from the
  provider or `MODEL_PRICES`. The budget counts known costs only, per process.

**The sandbox (untested against the real one)**
- Only the OpenAI-compatible model address is used (not `SIMHOURS_MODEL_ANTHROPIC_BASE_URL`); the model
  name is `SIMHOURS_MODEL`, else `gpt-4.1-mini`, an assumption.
- Each product is pushed to a branch named after it on `SIMHOURS_GIT_REMOTE`, assuming one repository URL.
- The image needs `SIMHOURS_SIGNING_SECRET` to start.

**Carried from GAPS.md**: world tokens stored in plain text in SQLite (G5); an order interrupted mid-build
by a restart is not resumed (G24); no scripted tests on the practice copy before deploy (G22); record
filenames contain `:`, so the repository cannot be checked out on Windows.

## To a client

Trust what the records show, not what we say. Before relying on it, a client would need to:

1. **Read the mold** for their product (`products/<id>/mold.yaml`) and confirm every value marked
   `default: true`: those are our decisions, not their people's.
2. **Run it in their own environment** with their own model budget: the image is the same one we run
   (the sandbox submission).
3. **Read the checks** (`checks/<id>/`) and add the rules they care most about. A person should read the
   money and approval checks; the examiner model wrote the cases.
4. **Watch the first shift**: every delivery is in `deliveries/` with the version that served it and every
   world call, and the kill switch (`data/KILL`) stops all changes at once.
