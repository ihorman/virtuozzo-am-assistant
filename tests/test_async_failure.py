"""Regression (user report 2026-12-01): the platform FAILED env creation
asynchronously ("Creation of the hello-tomcat environment has failed...")
while the widget kept showing "Waiting for the environment to start" and
never offered to investigate. Async waits must detect failure, narrate it,
and open the diagnose/repair card — a pending wait stays polite."""

import asyncio
from typing import cast

from agent import flows
from agent.context import FlowContext
from agent.tools import ToolOutcome


class FakeCtx:
    def __init__(self, probe):
        self.probe = probe
        self.said = []

    async def run_tool(self, name, args, **kwargs):
        return self.probe

    async def say(self, text):
        self.said.append(text)


def _outcome(name, payload, ok=True, summary="s"):
    return ToolOutcome(name=name, call_id="c", payload=payload,
                       ok=ok, summary=summary)


WAIT = {"env_name": "hello-tomcat", "op": "status",
        "target": ["running"], "timeout": 60}


def test_async_failure_reports_and_offers_investigation(monkeypatch):
    """Env vanished after a failed async create -> the flow must narrate the
    failure and call handle_failure (error card + investigate offer)."""
    captured = {}

    async def fake_handle_failure(ctx, outcome, *, step_args=None,
                                  retry_tool=None):
        captured["outcome"] = outcome
        captured["retry_tool"] = retry_tool
        captured["step_args"] = step_args
        return None, {}

    monkeypatch.setattr(flows, "handle_failure", fake_handle_failure)

    probe = _outcome("env_info",
                     {"error": "Can't find environment by domain [hello-tomcat]"},
                     ok=False,
                     summary="env_info failed: Can't find environment by domain")
    ctx = FakeCtx(probe)
    wait_out = _outcome("op_result", {"status": "in_progress"},
                        summary="operation still in progress")

    result = asyncio.run(
        flows._async_wait_done(cast(FlowContext, ctx), wait_out, dict(WAIT),
                               "creating the environment"))

    assert result is False
    assert any("failed" in s for s in ctx.said), ctx.said
    assert "captured" in dir() and captured["outcome"].ok is False
    assert captured["retry_tool"] == "op_result"
    assert captured["step_args"] == WAIT
    assert not any("still in progress" in s for s in ctx.said), ctx.said


def test_async_failure_env_status_failed(monkeypatch):
    """Env stays but carries a FAILED status/detail -> same treatment."""
    captured = {}

    async def fake_handle_failure(ctx, outcome, *, step_args=None,
                                  retry_tool=None):
        captured["outcome"] = outcome
        return None, {}

    monkeypatch.setattr(flows, "handle_failure", fake_handle_failure)

    probe = _outcome("env_info", {"env": {"statusName": "FAILED",
                                          "error": "nodes not supported"}})
    ctx = FakeCtx(probe)
    wait_out = _outcome("op_result", {"status": "in_progress"},
                        summary="operation still in progress")

    result = asyncio.run(
        flows._async_wait_done(cast(FlowContext, ctx), wait_out, dict(WAIT),
                               "creating the environment"))

    assert result is False
    assert captured["outcome"].ok is False
    assert any("nodes not supported" in s for s in ctx.said), ctx.said


def test_async_wait_pending_stays_polite(monkeypatch):
    """A genuinely pending wait must NOT trigger a diagnose/error card."""
    async def boom(*_args, **_kwargs):
        raise AssertionError("must not diagnose a pending wait")

    monkeypatch.setattr(flows, "handle_failure", boom)

    probe = _outcome("env_info", {"env": {"statusName": "CREATING"}})
    ctx = FakeCtx(probe)
    wait_out = _outcome("op_result", {"status": "in_progress"},
                        summary="operation still in progress")

    result = asyncio.run(
        flows._async_wait_done(cast(FlowContext, ctx), wait_out, dict(WAIT),
                               "creating the environment"))

    assert result is False
    assert any("still in progress" in s for s in ctx.said), ctx.said
    assert not any("failed" in s.lower() for s in ctx.said), ctx.said


def test_async_wait_done_continues_the_flow():
    ctx = FakeCtx(None)
    wait_out = _outcome("op_result", {"status": "done"})

    result = asyncio.run(
        flows._async_wait_done(cast(FlowContext, ctx), wait_out, dict(WAIT),
                               "creating the environment"))

    assert result is True
    assert ctx.said == []
