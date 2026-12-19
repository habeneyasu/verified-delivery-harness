# Verified Delivery Harness

A delivery harness for Sim Hours (Factory contract v1). It takes a client's order through discovery,
a mold, a gate and a release, then serves the app's live traffic, including a change while live.

- **Known client (Halden Trail):** a scripted discovery and a hand-written refund desk.
- **Unknown client (Friday's scenario):** the model writes the discovery questions and the mold, an
  examiner writes checks, and a generic desk decides each delivery while code guards money, approvals
  and repeats.

How it works: [DESIGN.md](DESIGN.md). Figures: [RESULTS.md](RESULTS.md). What we claim and the known
gaps: [CLAIMS.md](CLAIMS.md). Releases: [RELEASES.md](RELEASES.md).

## Start it

Requirements: Docker, and a public https address for the front door (the compose file includes an
ngrok tunnel).

```bash
cp .env.example .env        # fill in SIMHOURS_SIGNING_SECRET, PUBLIC_HOST, NGROK_AUTHTOKEN, one model key
mkdir -p data conversations products deliveries ledger gate checks && touch RELEASES.md
COMMIT_SHA=$(git rev-parse HEAD) docker compose --profile tunnel up --build -d
docker compose logs -f
```

Register `https://<PUBLIC_HOST>/mcp` in Sim Hours under My agents as a Harness (Factory contract v1).

- Tests (offline, no live calls): `uv run pytest -q tests`
- Figures for RESULTS.md: `uv run python -m harness.results .`
- Kill switch: `touch data/KILL` (no restart needed; remove the file to turn it off)
- Hold before the first deploy: `HOLD_BEFORE_DEPLOY=1`, then `touch data/GO`

**Sandbox (Final 2):** the same image. In the sandbox it reads `PORT`, sends model calls to
`SIMHOURS_MODEL_OPENAI_BASE_URL` with `SIMHOURS_MODEL_API_KEY`, stops near `SIMHOURS_BUDGET_USD`,
keeps working files in `SIMHOURS_WORKDIR`, and pushes each product's release commit to
`SIMHOURS_GIT_REMOTE`. No personal credentials are in the image: `.env` is never copied into it.

## Coding harnesses and models

What `describe` reports ([harness/front_door.py](harness/front_door.py)):

| Kind | Registered | Used for |
|---|---|---|
| Coding harness | Claude Code, directed by a person | All code in this repository, including both desks |
| Model | The order's `model_gateway`, when offered | Everything below, first choice |
| Model | `SIMHOURS_MODEL_*` (sandbox) | As above, in the sandbox |
| Model | gemini-2.5-flash, gemini-2.5-flash-lite, google/gemini-2.5-flash (OpenRouter), gpt-4.1-mini | Fallbacks, in this order, from our own keys; `PREFER_KEY` moves one first (Larkspur: OpenRouter `openai/gpt-4.1-mini`) |

The models do four jobs: write discovery questions, write the mold from the answers, decide each
delivery of a generic product, and (starting from the second available model) write the examiner's cases.
For Halden Trail a model only reads each customer message into a fixed form.

## Credits

Reused (open source, unchanged): the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)
for the front door and the world client; [Uvicorn](https://www.uvicorn.org/) and
[Starlette](https://www.starlette.io/) for serving; [PyYAML](https://pyyaml.org/) for molds;
[pydantic](https://docs.pydantic.dev/) and httpx2 (both installed with the MCP SDK) for the model
reader; [pytest](https://pytest.org/) for the tests; [uv](https://docs.astral.sh/uv/) for installs.

Ours: everything under `harness/` and `tests/`, the Dockerfile and compose file, written with Claude
Code under a person's direction. Techniques followed, not code: Standard Webhooks signatures (HMAC,
RFC 2104), idempotency keys (IETF draft), blue-green release (Fowler 2010), holdout checks
(McCarthy 2026) and mutation testing (DeMillo et al. 1978), as named in the brief.

## Layout

| Path | What |
|---|---|
| `harness/front_door.py`, `security.py` | MCP front door (Factory contract v1), signatures, webhooks |
| `harness/worker.py` | Order worker: discovery → mold → gate → checks → deploy → release; change orders |
| `harness/discovery.py`, `mold.py` | Asking the client's people; the mold (scripted or written by the model) |
| `harness/generic_desk.py` | The app for an unknown client: the model decides, code guards |
| `harness/halden_trail/` | Halden Trail's script and refund desk |
| `harness/examiner.py`, `gate.py` | Checks and the gate |
| `harness/versions.py`, `app.py` | One process per version, routing, blue-green switch |
| `harness/world.py`, `db.py`, `records.py` | World client and outbox, SQLite state, records |
| `conversations/`, `products/`, `gate/`, `checks/`, `ledger/`, `deliveries/` | Records of each run |
