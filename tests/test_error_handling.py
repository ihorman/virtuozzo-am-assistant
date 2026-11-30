"""Backend error-handling hardening (user: "handle the auth error — how many
more childish bugs are there? check the code and handle everything").

Every failure must leave the service as contract JSON or an SSE error event:
- missing credentials  -> 401 no_credentials (chat AND answer)
- expired/bad session  -> 401 session_expired BEFORE the turn starts
- LLM blowing up       -> SSE error event, never silence
- unexpected bugs      -> 500 internal_error JSON, never a raw traceback
"""

import asyncio
import json

import httpx

from tests.test_flows import FINISH, FakeLLM, make_agent, make_env

from agent.events import END_OF_TURN  # noqa: F401  (contract import sanity)


def _run(coro):
    return asyncio.run(coro)


async def _post(app, path, payload=None, headers=None):
    # raise_app_exceptions=False mirrors production (uvicorn serves the 500
    # response built by the app's exception handler instead of dying).
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport,
                                 base_url="http://test") as client:
        return await client.post(path, json=payload, headers=headers)


# --- missing credentials ----------------------------------------------------

def test_chat_without_credentials_is_401_json(app, state):
    agent_app = make_agent(app, llm=FakeLLM(FINISH))
    resp = _run(_post(agent_app, "/api/chat", {"message": "hi"}))
    assert resp.status_code == 401
    body = resp.json()
    assert body["code"] == "no_credentials"


def test_answer_without_credentials_is_401_json(app, state):
    agent_app = make_agent(app, llm=FakeLLM(FINISH))
    resp = _run(_post(agent_app, "/api/answer",
                      {"conversation_id": "x", "ask_id": "a", "answer": "b"}))
    assert resp.status_code == 401
    assert resp.json()["code"] == "no_credentials"


# --- invalid / expired session ----------------------------------------------

def test_expired_session_is_rejected_before_the_turn(app, state):
    """A bogus token must get ONE clear 401 up front - not a mid-flow
    failure and not a silent stream."""
    agent_app = make_agent(app, llm=FakeLLM(FINISH))
    headers = {"X-Jelastic-Host": "http://platform.test",
               "X-Jelastic-Session": "definitely-not-a-session"}
    resp = _run(_post(agent_app, "/api/chat", {"message": "hi"}, headers))
    assert resp.status_code == 401
    body = resp.json()
    assert body["code"] in ("session_expired", "auth_failed")
    assert "sign in" in body["message"]


def test_valid_session_passes_preflight(app, state):
    token = make_env(state, "ok-env")
    agent_app = make_agent(app, llm=FakeLLM(FINISH))
    headers = {"X-Jelastic-Host": "http://platform.test",
               "X-Jelastic-Session": token}
    resp = _run(_post(agent_app, "/api/chat", {"message": "hi"}, headers))
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")


def test_live_702_not_authenticated_rejects_session():
    """VHC 8.15.1 returns result 702 'not authenticated' for dead sessions
    (verified live) - it must be rejected up front like 501/9/701, not let
    the turn start."""
    from mcp.jelastic_client import RESULT_CODE_MAP, SessionExpiredError
    assert RESULT_CODE_MAP[702] is SessionExpiredError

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
    resp = _run(_post(agent_app, "/api/chat", {"message": "hi"},
                      {"X-Jelastic-Host": "http://platform.test",
                       "X-Jelastic-Session": "dead-token"}))
    assert resp.status_code == 401
    assert resp.json()["code"] in ("session_expired", "auth_failed")


# --- LLM failures surface as SSE error events -------------------------------

class ExplodingLLM:
    async def complete(self, messages, **kwargs):
        raise RuntimeError("provider exploded")

    async def aclose(self):
        return None


def test_llm_crash_emits_error_event_not_silence(app, state):
    token = make_env(state, "ok-env")
    agent_app = make_agent(app, llm=ExplodingLLM())
    headers = {"X-Jelastic-Host": "http://platform.test",
               "X-Jelastic-Session": token}

    async def go():
        transport = httpx.ASGITransport(app=agent_app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://test") as client:
            async with client.stream(
                    "POST", "/api/chat", json={"message": "hi"},
                    headers=headers) as resp:
                assert resp.status_code == 200
                return await resp.aread()

    raw = _run(go()).decode()
    assert "event: error" in raw
    assert "internal_error" in raw


# --- unexpected route bugs -> contract JSON, never a traceback --------------

def test_unexpected_bug_returns_internal_error_json(app, state):
    token = make_env(state, "ok-env")
    agent_app = make_agent(app, llm=FakeLLM(FINISH))

    def boom(*_args, **_kwargs):
        raise RuntimeError("unexpected bug")

    agent_app.state.registry.get_or_create = boom
    resp = _run(_post(agent_app, "/api/chat", {"message": "hi"},
                      {"X-Jelastic-Host": "http://platform.test",
                       "X-Jelastic-Session": token}))
    assert resp.status_code == 500
    body = resp.json()
    assert body["code"] == "internal_error"
    assert "RuntimeError" not in json.dumps(body)   # no internals leak
