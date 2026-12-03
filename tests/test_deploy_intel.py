"""User: "Which application stack? - это неверный вопрос, я же дал ссылку,
оно должно посмотреть было на чем написано и сразу предложить, а еще сказать
какую сумму будет стоить, почему не говорит?"

1. Confident project detection must SKIP the stack question and state the
   proposal (with a price) instead.
2. Every size label carries a price even when the account has no billing rows
   (the dashboard's own tariff model backs the estimate).
"""

from __future__ import annotations

import asyncio
from typing import cast

from agent import flows
from agent.context import FlowContext
from agent.tools import ToolOutcome
from agent.tools_util import cost_label, monthly_cost


# --- cost model cross-checks (dashboard oEnvCost calculator) ----------------

def test_default_tariff_matches_dashboard_cross_checks():
    # the dashboard's own calculator: 10 cloudlets -> ~$5.80/mo,
    # 32 cloudlets (4 GB) -> ~$17.05/mo
    assert abs(monthly_cost(10) - 5.80) < 0.02
    assert abs(monthly_cost(32) - 17.05) < 0.05


def test_docker_envs_cost_double():
    assert abs(monthly_cost(10, docker=True) - 2 * 5.80) < 0.04


def test_account_rate_wins_over_default_model():
    assert monthly_cost(10, rate_month=0.5) == 5.0


def test_cost_label_always_shows_price_and_marks_estimates():
    assert "(est.)" in cost_label(4)          # no billing rows -> estimate
    assert "$" in cost_label(4)
    label = cost_label(10, rate_month=0.5)    # account rate: no est. marker
    assert "$5.00/mo" in label and "est." not in label


def test_size_label_carries_ram_and_price_without_any_rate():
    label = flows._size_label(8)
    assert "1 GB RAM" in label
    assert "$" in label


# --- the deploy wizard: detected stack is proposed, not asked ---------------

def _outcome(name, payload, ok=True, summary="s"):
    return ToolOutcome(name=name, call_id="c", payload=payload,
                       ok=ok, summary=summary)


class _Auth:
    host = "https://app.vhc.virtuozzo.com"


class _Conversation:
    def register_repair_plan(self, plan):
        return "repair-test"


class _Tools:
    auth = _Auth()


class RecordingCtx:
    def __init__(self, answers=None, tool_payloads=None, params=None):
        self.params = dict(params or {})
        self.tools = _Tools()
        self.questions = []
        self.said = []
        self.confirms = []
        self.cards = []
        self.recorded = []
        self.answers = list(answers or [])
        self.tool_payloads = tool_payloads or {}

    async def run_tool(self, name, args, **kwargs):
        self.recorded.append((name, dict(args or {})))
        payload = self.tool_payloads.get(name, {})
        return _outcome(name, payload)

    async def ask(self, question, options=(), allow_free=True, validate=None):
        self.questions.append(question)
        return self.answers.pop(0) if self.answers else str(options[0])

    async def say(self, text):
        self.said.append(text)

    async def confirm(self, summary, actions=(), danger=False):
        self.confirms.append(summary)
        return True

    async def card(self, kind, title, body_md, actions=()):
        self.cards.append((kind, title, body_md))

    async def verify_url(self, url):
        return _outcome("verify_url", {"ok": True, "status": 200})


DETECTION = {
    "detected": [{"type": "nodejs", "version": "20",
                  "evidence": "package.json"}],
    "suggested_stack": "nodejs:20",
    "suggested_runtime_image": None,
    "suggested_port": 3000,
}


def test_detected_stack_is_proposed_not_asked(monkeypatch):
    ctx = RecordingCtx(
        tool_payloads={
            "project_inspect": DETECTION,
            "envs_list": {"environments": [{"envName": "web1"}]},
            "app_healthcheck": {"ok": True},
            "op_result": {"status": "ready"},
        },
        params={"source": "https://github.com/johnpapa/node-hello",
                "env_name": "web1", "db": "", "cloudlets": 4, "ssl": False})

    async def fast_wait(c, *a, **k):
        return True

    async def no_failure(*a, **k):
        raise AssertionError("no failure expected")

    monkeypatch.setattr(flows, "_async_wait_done", fast_wait)
    monkeypatch.setattr(flows, "handle_failure", no_failure)

    asyncio.run(flows.deploy_app(cast(FlowContext, ctx)))

    assert not any("Which application stack" in q for q in ctx.questions), \
        ctx.questions
    assert any("Detected" in s for s in ctx.said), ctx.said
    # the proposal names the stack AND the money
    proposal = next(s for s in ctx.said if "Detected" in s)
    assert "node" in proposal.lower()
    assert "$" in proposal
    # the recap carries the price too
    assert ctx.confirms and "$" in ctx.confirms[0]
