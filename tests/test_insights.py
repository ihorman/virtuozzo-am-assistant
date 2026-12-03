"""GET /api/insights: the Insights + Errors & warnings frames data
(user: "Insights, куда тезисно какие-то важные моменты подсветить (к примеру
половина ресурсов не используется) ... Errors and Warnings ещё")."""

from __future__ import annotations

import asyncio

import httpx

from tests.test_flows import FINISH, FakeLLM, make_agent, make_env


def _run(coro):
    return asyncio.run(coro)


async def _get(app, path, headers=None):
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport,
                                 base_url="http://test") as client:
        return await client.get(path, headers=headers)


def test_insights_without_credentials_is_401_json(app, state):
    agent_app = make_agent(app, llm=FakeLLM(FINISH))
    resp = _run(_get(agent_app, "/api/insights"))
    assert resp.status_code == 401
    assert resp.json()["code"] == "no_credentials"


def test_insights_flags_half_unused_resources(app, state):
    token = make_env(state, "lazy-app")
    agent_app = make_agent(app, llm=FakeLLM(FINISH))
    headers = {"X-Jelastic-Host": "http://platform.test",
               "X-Jelastic-Session": token}
    resp = _run(_get(agent_app, "/api/insights", headers))
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == len(body["items"])
    for item in body["items"]:
        assert item["kind"] in ("insight", "warning", "error")
        assert item["text"] and isinstance(item["text"], str)
        assert isinstance(item["prompt"], str) and item["prompt"]

    # the mock's nodes run at low utilization -> the unused-resources insight
    unused = [i for i in body["items"]
              if i["kind"] == "insight"
              and ("idle" in i["text"] or "unused" in i["text"])]
    assert unused, body["items"]
    assert unused[0]["env"] == "lazy-app"
    assert "lazy-app" in unused[0]["prompt"]


def test_insights_reports_failed_env_as_error(app, state):
    token = make_env(state, "broken-app")
    state.envs["broken-app"].status = "failed"
    agent_app = make_agent(app, llm=FakeLLM(FINISH))
    headers = {"X-Jelastic-Host": "http://platform.test",
               "X-Jelastic-Session": token}
    resp = _run(_get(agent_app, "/api/insights", headers))
    assert resp.status_code == 200
    errors = [i for i in resp.json()["items"] if i["kind"] == "error"]
    assert any("broken-app" in i["text"] for i in errors), resp.json()
