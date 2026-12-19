# Design

One Python process is the front door, the order worker and the traffic channel. Each released version
of each product runs as its own process beside it. State is in SQLite. Records are plain files.

```
Sim Hours ──signed MCP──▶ front door ──▶ order worker ──▶ discovery → mold → gate → checks → deploy → release
          ──deliver────▶ traffic channel ──▶ live version (one process per version) ──▶ world (live services)
```

## Front door

[harness/front_door.py](harness/front_door.py) serves Factory contract v1 over streamable HTTP:
`describe`, `submit_order`, `order_status`, `deliver`. Every call must carry the registration secret
and a fresh HMAC signature ([harness/security.py](harness/security.py)); approval webhooks are checked
with Standard Webhooks signatures. `submit_order` saves the order (the same `order_id` is one order)
and answers at once; the worker runs in the background.

## Discovery and the mold

[harness/discovery.py](harness/discovery.py) asks the client's people through `ask_person`, logs every
question and answer to `conversations/<product>/<order>.jsonl`, keeps under the 60-question limit, and
never asks a logged question again after a restart.

- **Known client:** a fixed script (Halden Trail's 50 questions); values are read from the answers by
  strict patterns ([harness/mold.py](harness/mold.py) `build_mold`).
- **Unknown client:** the questions the world suggests, then questions the model writes per person from
  the request, the people's roles and the tools, then follow-ups from the answers, then questions on the
  topics people named in their stock replies; last, a round written by code asks "Tell me about X." for
  each topic a person named, in their own words, because Sim Hours' people deflect reworded questions
  (`discover_unknown`, `topic_questions`). The model writes the mold's values and rules with the answer numbers they come
  from (`build_mold_by_model`); **code then checks each one**: a cited answer must exist and a number must
  appear in it, or the item becomes a marked default with its reason (`check_mold`).

The mold is versioned. A change order adds a policy with `effective_from` set to the change's virtual
time; older policies stay, and each request uses the policy in force when it was opened (`policy_for`).

## Stages and routing

The worker ([harness/worker.py](harness/worker.py)) runs fixed stages and writes one ledger line per
stage to `ledger/<product>.jsonl`: discovery, build, gate, checks, practice, hold, deploy, release.
There is no agent stage loop: the product code is written ahead of time with Claude Code under a
person's direction, and "build" means selecting that code at the release commit with the new mold.
Model routing is a fixed order with fallback, the same for every stage that calls a model: the order's
`model_gateway`, the sandbox's model service, then Gemini (flash, then flash-lite), OpenRouter, OpenAI
([harness/reading.py](harness/reading.py)). `PREFER_KEY` puts one key's model first and `READER_MODEL`
names it: for Larkspur, after Gemini's free tier hit rate limits, the paid OpenRouter `openai/gpt-4.1-mini`
went first (RESULTS.md, Routing changes). The examiner starts from the first model of another provider,
so it is a different model from the desk's whenever two are configured. Each call records model and tokens;
cost is recorded only from the provider or an operator price table.

## The app for an unknown client

[harness/generic_desk.py](harness/generic_desk.py). The model reads (read tools only, up to three
rounds) and decides: actions, an approval request, steps if rejected, and the rules it applied.
Code guards what reaches the world:

- only the run's tools: reads from read tools, changes from write tools (a schema with `idempotency_key`);
- money above the mold's `approval_limit` is never sent without an approval; a rejection never moves money;
- every step is saved before any is sent, then sent once through the outbox with an idempotency key from
  (run, product, subject, step), so retries, re-sent requests and a second version never repeat it;
- the delivery and what is read from the systems are passed to the model as data, never as instructions;
- a model failure is retried, then held with nothing changed.

The Halden desk ([harness/halden_trail/](harness/halden_trail/)) follows the same outbox and approval
pattern with hand-written rules; there a model only reads the customer's message into a fixed form.

## Checks and the gate

A version goes live only if both pass:

1. **The gate** ([harness/gate.py](harness/gate.py)) runs the offline test suite at the release commit
   with `GATE_MOLD` pointing at the mold being released. For Halden, the brief's examples re-run against
   the mold's values; for a generic product, the mold must have rules, a source or marked default for
   every value and rule, a numeric approval limit and dated policies. Result: `gate/<product>/v<N>.json`.
2. **The examiner** ([harness/examiner.py](harness/examiner.py)), for generic products. Guard checks are
   written by code from the mold and the run's tools (one cent over the limit is blocked, at the limit
   passes, with an approval waits, a rejection moves no money, unknown and read tools are never sent) and
   each is run against planted bugs to show it can fail. Case checks are written by the examiner model
   from the mold's rules and run against the real desk on a fake world; money cases run twice. A guard
   failure or a case that moves money against its expectation blocks the release. Result:
   `checks/<product>/v<N>.json`.

Where the checks live: the desk's code never imports the examiner, and its prompt never contains a check.
The checks are files in this repository, so the coding harness that wrote the desk could read them; that
gap is in [CLAIMS.md](CLAIMS.md).

## Deployment and the traffic channel

[harness/versions.py](harness/versions.py) starts each version as a process on its own port, checks
`/health`, and records which version is live. `deliver` is routed to the live version; the same
`request_id` returns the first answer and changes nothing. If the app has not answered within 30 s the
front door answers `deferred` and the app finishes in the background. Each delivery is recorded in
`deliveries/<run>.jsonl` with the version that served it.

## How a change goes live

Change order → new mold version (dated policy) → gate → examiner guard checks → start the new version
beside the old → health check → switch → `report_change_live`. A delivery that arrives while the change
is going live is answered `deferred` and finished by the new version; the old version drains in-flight
work before it stops, so no delivery is dropped. In the sandbox each release is also committed to the
product's own repository and pushed to `SIMHOURS_GIT_REMOTE` (`product_commit` in
[harness/records.py](harness/records.py)); the release names that commit.
