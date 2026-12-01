"""Regression (user: clicked "What's running?" and the chat dumped
"<envs_list></envs_list>"): raw tool-call tags from the model must be
recognized as call_tool directives (and stripped from the narration), not
rendered as text. Only known tool names count."""

from agent.prompts import parse_directive


def test_bare_tool_tag_becomes_a_call():
    narration, directive = parse_directive("<envs_list></envs_list>")
    assert directive is not None
    assert narration == ""
    assert directive == {"action": "call_tool", "name": "envs_list",
                         "args": {}}


def test_self_closing_tag_becomes_a_call():
    narration, directive = parse_directive("<envs_list/>")
    assert directive == {"action": "call_tool", "name": "envs_list",
                         "args": {}}


def test_tag_with_json_args_is_parsed():
    narration, directive = parse_directive(
        'Let me look.\n<db_add>{"env_name": "web1"}</db_add>')
    assert directive is not None
    assert narration == "Let me look."
    assert directive == {"action": "call_tool", "name": "db_add",
                         "args": {"env_name": "web1"}}


def test_unknown_tag_stays_narration():
    narration, directive = parse_directive("<not_a_tool></not_a_tool>")
    assert directive is None
    assert "not_a_tool" in narration


def test_proper_fence_still_wins_over_tags():
    narration, directive = parse_directive(
        'Checking.\n```vap\n{"action": "call_tool", "name": "envs_list", '
        '"args": {}}\n```\n<envs_list></envs_list>')
    assert directive is not None
    assert directive["name"] == "envs_list"
    assert "<envs_list>" not in narration
