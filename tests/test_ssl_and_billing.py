"""User: "failed usage_list ... invalid parameter [starttime]" and "и снова
на dev LE предлагает, это не тот LE".

1. billing history REQUIRES a period with lowercase param names (VHC ground
   truth) - usage_list must work without the caller giving one.
2. Dev envs never see the Let's Encrypt question: the shared load balancer's
   SSL already covers the platform domain.
"""

from __future__ import annotations

import asyncio
from typing import cast

import httpx

from agent import flows
from agent.context import FlowContext
from mcp.jelastic_client import JelasticClient
from tests.test_deploy_intel import RecordingCtx, DETECTION, _outcome


# --- billing period ---------------------------------------------------------

def test_billing_history_always_sends_lowercase_period():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(200, json={"result": 0, "array": []})

    client = JelasticClient(
        host="https://mock.example", session="sess",
        transport=httpx.MockTransport(handler))
    result = asyncio.run(client.get_billing_history())
    assert result == {"rows": [], "total": None}
    url = captured["url"]
    assert "starttime=" in url and "endtime=" in url, url
    assert "startTime=" not in url
    # values are epoch milliseconds, not empty
    import re
    values = re.findall(r"(start|end)time=(\d+)", url)
    assert len(values) == 2 and all(len(v) >= 12 for _, v in values), url


def test_billing_millis_tolerates_iso_and_epoch():
    from mcp.jelastic_client import _billing_millis

    assert _billing_millis(None) is None
    assert _billing_millis("1700000000000") == 1700000000000
    assert _billing_millis("1700000000") == 1700000000000  # seconds -> ms
    assert _billing_millis("2026-01-01T00:00:00Z") == 1767225600000


# --- dev envs: shared LB SSL, never the LE question --------------------------

def _run_deploy(ctx, monkeypatch):
    async def fast_wait(c, *a, **k):
        return True

    async def no_failure(*a, **k):
        raise AssertionError("no failure expected")

    monkeypatch.setattr(flows, "_async_wait_done", fast_wait)
    monkeypatch.setattr(flows, "handle_failure", no_failure)
    asyncio.run(flows.deploy_app(cast(FlowContext, ctx)))


def test_dev_env_never_offers_letsencrypt(monkeypatch):
    ctx = RecordingCtx(
        tool_payloads={
            "project_inspect": DETECTION,
            "envs_list": {"environments": [{"envName": "web1"}]},
            "app_healthcheck": {"ok": True},
            "env_info": {"env": {"domain": "web1.eu1.paas.example",
                                 "statusName": "running"}},
        },
        params={"source": "https://github.com/johnpapa/node-hello",
                "env_name": "web1", "db": "", "cloudlets": 4, "ssl": None})
    _run_deploy(ctx, monkeypatch)
    assert not any("Encrypt" in q for q in ctx.questions), ctx.questions
    assert ctx.confirms and "shared-LB SSL" in ctx.confirms[0]
    # and the app URL is https via the shared load balancer
    success = next(c for c in ctx.cards if c[0] == "success")
    assert "https://" in success[2]


def test_prod_env_still_offers_letsencrypt(monkeypatch):
    ctx = RecordingCtx(
        answers=["No - shared load balancer SSL"],
        tool_payloads={
            "project_inspect": DETECTION,
            "envs_list": {"environments": [{"envName": "web1"}]},
            "app_healthcheck": {"ok": True},
        },
        params={"source": "https://github.com/johnpapa/node-hello",
                "env_name": "web1", "db": "", "cloudlets": 12, "ssl": None})
    _run_deploy(ctx, monkeypatch)
    assert any("Encrypt" in q for q in ctx.questions), ctx.questions
