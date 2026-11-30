"""Tool feedback must carry DATA, not just counts (user report: the model saw
"3 environment(s) found", invented "env1" and every lookup failed), and an env
lookup miss must say which environments DO exist ("did you mean")."""

import json

from tests.test_flows import (FINISH, FakeLLM, drive_chat, llm_tool, make_agent,
                              make_env, run, scenario_headers)

from agent.loop import TOOL_RESULT_MAX_CHARS, _tool_summary
from agent.tools import ToolOutcome


def _outcome(payload, ok=True, summary="sum"):
    return ToolOutcome(name="envs_list", call_id="c1", payload=payload,
                       ok=ok, summary=summary)


def test_tool_summary_carries_names_to_the_llm():
    outcome = _outcome({
        "environments": [
            {"envName": "env-5516365", "domain": "env-5516365.eu1.paas"},
            {"envName": "mytestdatabasse", "domain": "mytestdatabasse.eu1.paas"},
        ],
        "count": 2,
    }, summary="2 environment(s) found")
    text = _tool_summary(outcome)
    assert "env-5516365" in text
    assert "mytestdatabasse" in text
    assert "result:" in text


def test_tool_summary_caps_huge_payloads():
    outcome = _outcome({"blob": "x" * (TOOL_RESULT_MAX_CHARS * 2)})
    text = _tool_summary(outcome)
    assert len(text) < TOOL_RESULT_MAX_CHARS + 200
    assert "…[truncated]" in text


def test_model_receives_env_names_after_envs_list(app, state):
    """End-to-end regression: after envs_list the next LLM prompt must contain
    the real environment names — otherwise the model invents them."""
    token = make_env(state, "env-one")
    make_env(state, "env-two")
    llm = FakeLLM(llm_tool("envs_list", {}), FINISH)
    agent_app = make_agent(app, llm=llm)

    events = run(drive_chat(agent_app, "conv-names", "list my environments",
                            [], scenario_headers(token)))
    assert events[-1][0] == "done"
    assert len(llm.calls) >= 2, "expected a second LLM round after the tool"
    second_prompt = json.dumps(llm.calls[1], ensure_ascii=False)
    assert "env-one" in second_prompt
    assert "env-two" in second_prompt


def test_env_lookup_miss_lists_available_environments(app, state):
    """A wrong env name must get a did-you-mean hint in the tool feedback."""
    token = make_env(state, "env-one")
    llm = FakeLLM(llm_tool("env_info", {"env_name": "nope"}), FINISH)
    agent_app = make_agent(app, llm=llm)

    events = run(drive_chat(
        agent_app, "conv-miss", "peek at env nope",
        [{"kind": "card", "action": "open_url", "payload": {}}],
        scenario_headers(token)))
    results = [json.dumps(payload, ensure_ascii=False)
               for name, payload in events if name == "tool_result"]
    assert results, "expected a tool_result event"
    assert any("available environments" in r and "env-one" in r for r in results), \
        f"no did-you-mean hint in tool results: {results}"
