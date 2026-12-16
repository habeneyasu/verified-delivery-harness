"""Unit tests: settings, signature check, SQLite store."""

from __future__ import annotations

import asyncio
import multiprocessing as mp
import sqlite3
from pathlib import Path

import httpx
import pytest

from harness.config import ConfigError, Settings, load_settings
from harness.db import Store
from harness.security import SignatureMiddleware, sign, sign_webhook

# ---- settings ----------------------------------------------------------------


def test_dotenv_is_read_and_environment_wins(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text('# comment\nSIMHOURS_SECRET="from-file"\nPORT=9001\n')
    s = load_settings(env={"PORT": "8123"}, dotenv_path=tmp_path / ".env")
    assert (s.secret, s.port) == ("from-file", 8123)


def test_signing_secret_name_wins_over_the_old_name(tmp_path: Path) -> None:
    env = {"SIMHOURS_SIGNING_SECRET": "from-sim-hours", "SIMHOURS_SECRET": "old"}
    assert load_settings(env=env, dotenv_path=tmp_path / "none").secret == "from-sim-hours"


@pytest.mark.parametrize(
    "env",
    [{}, {"SIMHOURS_SECRET": "replace-me"}, {"SIMHOURS_SIGNING_SECRET": "replace-me"}, {"SIMHOURS_SECRET": "x", "PORT": "abc"}, {"SIMHOURS_SECRET": "x", "PORT": "0"}],
)
def test_bad_settings_refuse_to_start(env: dict[str, str], tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_settings(env=env, dotenv_path=tmp_path / "none")


def test_kill_switch_from_file_and_from_start(tmp_path: Path) -> None:
    s = Settings(secret="x", kill_file=tmp_path / "KILL")
    assert not s.kill_switch_on()
    (tmp_path / "KILL").touch()
    assert s.kill_switch_on()
    assert Settings(secret="x", kill_at_start=True, kill_file=tmp_path / "none").kill_switch_on()


# ---- signature check ---------------------------------------------------------

SECRET, NOW = "unit-secret", 1_800_000_000
BODY = b'{"jsonrpc":"2.0","id":1,"method":"tools/call"}'


async def _echo(scope, receive, send):
    message = await receive()
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": message["body"]})


def _post(path: str = "/mcp", body: bytes = BODY, headers: dict[str, str] | None = None) -> httpx.Response:
    app = SignatureMiddleware(_echo, SECRET, clock=lambda: NOW)

    async def go() -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            return await c.post(path, content=body, headers=headers or {})

    return asyncio.run(go())


def _headers(body: bytes = BODY, t: int = NOW, secret: str = SECRET, bearer: str = SECRET) -> dict[str, str]:
    return {"authorization": f"Bearer {bearer}", "x-simhours-signature": sign(secret, body, t)}


def test_good_request_passes_with_body_intact() -> None:
    r = _post(headers=_headers())
    assert r.status_code == 200 and r.content == BODY


def test_empty_body_and_lowercase_bearer_pass() -> None:
    h = _headers(body=b"")
    h["authorization"] = f"bearer {SECRET}"
    assert _post(body=b"", headers=h).status_code == 200


def test_300_seconds_old_is_still_fresh() -> None:
    assert _post(headers=_headers(t=NOW - 300)).status_code == 200


@pytest.mark.parametrize(
    "headers, reason",
    [
        ({"x-simhours-signature": sign(SECRET, BODY, NOW)}, "bad bearer token"),
        (_headers(bearer="wrong"), "bad bearer token"),
        ({"authorization": f"Bearer {SECRET}"}, "missing signature"),
        ({"authorization": f"Bearer {SECRET}", "x-simhours-signature": "t=abc,v1=00"}, "malformed signature"),
        (_headers(t=NOW - 301), "stale signature"),
        (_headers(t=NOW + 301), "stale signature"),
        (_headers(secret="other"), "bad signature"),
    ],
)
def test_bad_requests_get_401(headers: dict[str, str], reason: str) -> None:
    r = _post(headers=headers)
    assert r.status_code == 401 and r.json()["reason"] == reason


def test_tampered_body_gets_401() -> None:
    assert _post(body=BODY + b" ", headers=_headers()).status_code == 401


def test_health_needs_no_credentials() -> None:
    assert _post(path="/health", headers={}).status_code == 200


# ---- Standard Webhooks (what Sim Hours actually sends) ----------------------------

WH_SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"


def _wh_app(calls: list[bytes]) -> SignatureMiddleware:
    async def counting(scope, receive, send):
        message = await receive()
        calls.append(message["body"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"answer-%d" % len(calls)})

    return SignatureMiddleware(counting, WH_SECRET, clock=lambda: NOW)


def _wh_posts(app: SignatureMiddleware, *requests: tuple[bytes, dict[str, str]]) -> list[httpx.Response]:
    async def go() -> list[httpx.Response]:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            return [await c.post("/mcp", content=b, headers=h) for b, h in requests]

    return asyncio.run(go())


def test_standard_webhook_passes_and_bad_ones_get_401() -> None:
    calls: list[bytes] = []
    good = sign_webhook(WH_SECRET, BODY, "msg_1", NOW)
    stale = sign_webhook(WH_SECRET, BODY, "msg_2", NOW - 301)
    wrong = sign_webhook("whsec_" + "A" * 32, BODY, "msg_3", NOW)
    no_id = {k: v for k, v in sign_webhook(WH_SECRET, BODY, "msg_4", NOW).items() if k != "webhook-id"}
    r = _wh_posts(_wh_app(calls), (BODY, good), (BODY, stale), (BODY, wrong), (BODY, no_id), (BODY + b" ", good))
    assert [x.status_code for x in r] == [200, 401, 401, 401, 401]
    assert calls == [BODY]


def test_repeated_webhook_id_gets_the_first_response_without_running_again() -> None:
    calls: list[bytes] = []
    h1 = sign_webhook(WH_SECRET, BODY, "msg_dup", NOW)
    h2 = sign_webhook(WH_SECRET, BODY, "msg_other", NOW)
    r = _wh_posts(_wh_app(calls), (BODY, h1), (BODY, h1), (BODY, h2))
    assert [x.text for x in r] == ["answer-1", "answer-1", "answer-2"]
    assert len(calls) == 2


def test_repeated_webhook_id_at_the_same_moment_runs_once() -> None:
    calls: list[bytes] = []
    app = _wh_app(calls)
    h = sign_webhook(WH_SECRET, BODY, "msg_race", NOW)

    async def go() -> list[str]:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            rs = await asyncio.gather(*(c.post("/mcp", content=BODY, headers=h) for _ in range(5)))
        return [x.text for x in rs]

    assert asyncio.run(go()) == ["answer-1"] * 5
    assert len(calls) == 1


# ---- store -------------------------------------------------------------------

ORDER = {
    "order_id": "o1",
    "run_id": "r1",
    "kind": "new_product",
    "product_id": "halden-trail",
    "world": {"mcp_url": "u", "factory_token": "f", "app_token": "a"},
}


@pytest.fixture
def store(tmp_path: Path) -> Store:
    s = Store(tmp_path / "h.db")
    s.init()
    s.init()  # safe to run twice
    return s


def test_same_order_twice_returns_first_answer(store: Store) -> None:
    assert store.save_order(ORDER, {"message": "first"}) == ({"message": "first"}, True)
    assert store.save_order(ORDER, {"message": "second"}) == ({"message": "first"}, False)
    assert store.run_for_product("halden-trail") == "r1"
    assert store.run_for_product("nope") is None


def test_order_update_and_read(store: Store) -> None:
    store.save_order(ORDER, {})
    store.update_order("o1", "building", stage="build", release={"version": "1"})
    o = store.get_order("o1")
    assert (o["state"], o["stage"], o["release"], o["world"]["app_token"]) == ("building", "build", {"version": "1"}, "a")


def test_delivery_claim_lease_and_first_result(tmp_path: Path) -> None:
    now = [1000.0]
    s = Store(tmp_path / "h.db", clock=lambda: now[0])
    s.init()
    assert s.claim_delivery("r1", "q1", "p", "k", lease_s=30) is None  # ours
    assert s.claim_delivery("r1", "q1", "p", "k", 30)["state"] == "in_flight"  # someone else's
    now[0] += 31
    assert s.claim_delivery("r1", "q1", "p", "k", 30) is None  # lease ran out: ours again
    assert s.finish_delivery("r1", "q1", {"n": 1}, "1") == {"n": 1}
    assert s.finish_delivery("r1", "q1", {"n": 2}, "2") == {"n": 1}  # first result kept
    assert s.claim_delivery("r1", "q1", "p", "k", 30)["result"] == {"n": 1}
    assert s.claim_delivery("r2", "q1", "p", "k", 30) is None  # other run: separate


def test_only_one_live_version(store: Store) -> None:
    with store.connect() as c:
        c.execute("INSERT INTO versions (run_id, product_id, version, is_live) VALUES ('r1','p','1',1)")
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("INSERT INTO versions (run_id, product_id, version, is_live) VALUES ('r1','p','2',1)")


def _claim(args: tuple[str, str]) -> bool:
    path, request_id = args
    return Store(Path(path)).claim_delivery("r1", request_id, "p", None, 30) is None


def test_processes_racing_for_one_request_id_have_one_winner(store: Store) -> None:
    with mp.get_context("spawn").Pool(6) as pool:
        for i in range(5):
            wins = pool.map(_claim, [(str(store.path), f"race-{i}")] * 6)
            assert sum(wins) == 1
