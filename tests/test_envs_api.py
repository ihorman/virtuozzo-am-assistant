"""Agent contract tests for ``GET /api/envs`` (proactive environment list).

The panel env strip must be able to load environments with ZERO user action,
so this endpoint carries the same auth preflight as ``POST /api/chat`` and
every failure leaves as contract JSON (docs/API-CONTRACT.md) — never silence.
"""

from __future__ import annotations

import asyncio

import httpx

from agent.main import _status_word
from tests.test_flows import FINISH, FakeLLM, make_agent, make_env


def _run(coro):
    return asyncio.run(coro)


async def _get(app, path, headers=None):
    # raise_app_exceptions=False mirrors production (uvicorn serves the
    # response built by the app's exception handler instead of dying).
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport,
                                 base_url="http://test") as client:
        return await client.get(path, headers=headers)


# --- auth preflight (same order as /api/chat) --------------------------------

def test_envs_without_credentials_is_401_json(app, state):
    agent_app = make_agent(app, llm=FakeLLM(FINISH))
    resp = _run(_get(agent_app, "/api/envs"))
    assert resp.status_code == 401
    assert resp.json()["code"] == "no_credentials"


def test_envs_rejects_bad_session_before_listing(app, state):
    agent_app = make_agent(app, llm=FakeLLM(FINISH))
    headers = {"X-Jelastic-Host": "http://platform.test",
               "X-Jelastic-Session": "definitely-not-a-session"}
    resp = _run(_get(agent_app, "/api/envs", headers))
    assert resp.status_code == 401
    body = resp.json()
    assert body["code"] in ("session_expired", "auth_failed")
    assert "sign in" in body["message"]


# --- happy path: the compact strip contract ---------------------------------

def test_envs_returns_compact_contract_shape(app, state):
    token = make_env(state, "strip-env")
    agent_app = make_agent(app, llm=FakeLLM(FINISH))
    headers = {"X-Jelastic-Host": "http://platform.test",
               "X-Jelastic-Session": token}
    resp = _run(_get(agent_app, "/api/envs", headers))
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == len(body["environments"]) == 1
    env = body["environments"][0]
    assert set(env) == {"env_name", "domain", "status", "display_name"}
    assert env["env_name"] == "strip-env"
    assert env["status"] == "running"
    assert env["display_name"] == "strip-env"
    assert env["domain"] == "strip-env.mock.jelastic.local"


def test_envs_rejects_dead_session_before_any_listing():
    """VHC result codes 9/501/702 (session) must fail this endpoint up front
    with one clear 401 — the same gate /api/chat uses."""
    def handler(request):
        return httpx.Response(200, json={
            "result": 702, "source": "JEL",
            "error": "not authenticated (device signature)"})

    from agent import main as agent_main
    from agent.config import Settings
    agent_app = agent_main.create_app(
        Settings(llm_model="test-model", llm_api_key="test-key"),
        transport=httpx.MockTransport(handler),
        llm_factory=lambda: FakeLLM(FINISH))
    resp = _run(_get(agent_app, "/api/envs",
                     {"X-Jelastic-Host": "http://platform.test",
                      "X-Jelastic-Session": "dead-token"}))
    assert resp.status_code == 401
    assert resp.json()["code"] in ("session_expired", "auth_failed")


# --- error doctrine: a failed listing is never silent ------------------------

def test_envs_platform_failure_is_contract_json():
    """A non-auth platform error fails open to the listing, which then leaves
    as ``platform_error`` contract JSON — never a raw 500/traceback."""
    def handler(request):
        return httpx.Response(200, json={
            "result": 11, "source": "JEL",
            "error": "environment not found while listing"})

    from agent import main as agent_main
    from agent.config import Settings
    agent_app = agent_main.create_app(
        Settings(llm_model="test-model", llm_api_key="test-key"),
        transport=httpx.MockTransport(handler),
        llm_factory=lambda: FakeLLM(FINISH))
    resp = _run(_get(agent_app, "/api/envs",
                     {"X-Jelastic-Host": "http://platform.test",
                      "X-Jelastic-Session": "ok-token"}))
    assert resp.status_code == 502
    body = resp.json()
    assert body["code"] == "platform_error"
    assert body["message"]


# --- status normalization (live shapes carry statusName OR numeric status) ---

def test_status_word_maps_live_shapes():
    assert _status_word({"statusName": "running"}) == "running"
    assert _status_word({"statusName": "Sleep"}) == "sleep"
    # unmapped numeric codes arrive as "status_N" names -> fall back to code
    assert _status_word({"statusName": "status_3", "status": 3}) == "status_3"
    assert _status_word({"status": 2}) == "sleeping"
    assert _status_word({"status": 0}) == "stopped"
    assert _status_word({}) == "unknown"


def test_status_words_only_verified_codes(app):
    """Regression (user: "пишет статус Deleting вместо Sleeping"): VHC sends
    status=4 for sleeping environments - it must read 'sleeping', never an
    invented word like 'deleting'."""
    from agent.main import _STATUS_WORDS, _status_word
    assert _STATUS_WORDS[4] == "sleeping"
    assert _status_word({"status": 4}) == "sleeping"
    assert _status_word({"status": 1}) == "running"
    assert _status_word({"statusName": "Sleeping"}) == "sleeping"
    # unknown codes stay unknown, never a made-up word
    assert _status_word({"status": 99}) == "status_99"
    assert "deleting" not in _STATUS_WORDS.values()
