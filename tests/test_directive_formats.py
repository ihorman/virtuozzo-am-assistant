"""User report: "I was not even able to deploy simple helloword app" -
two root causes:
1. the model called project_inspect with {"url": ...} and the schema wanted
   {"source_url": ...} -> the whole deploy died on an unknown-parameter error;
2. the model emitted its directive as a fenced json block which was rendered
   to the user as a code block and never executed.
"""

from agent.prompts import parse_directive
from mcp.tools import _normalize_args
from mcp import security
from mcp.tools import TOOLS


# --- parameter aliases ------------------------------------------------------

def test_url_alias_reaches_project_inspect():
    args = _normalize_args(
        "project_inspect", {"url": "https://github.com/johnpapa/node-hello"})
    assert args == {"source_url": "https://github.com/johnpapa/node-hello"}
    security.validate_args(TOOLS["project_inspect"].input_schema, args,
                           "project_inspect")


def test_generic_env_alias_maps_to_env_name():
    assert _normalize_args("env_info", {"env": "web1"}) == {"env_name": "web1"}


def test_declared_names_are_not_shadowed_by_aliases():
    # both url and source_url present -> the declared name wins
    args = _normalize_args("project_inspect",
                           {"url": "ignored", "source_url": "kept"})
    assert args == {"source_url": "kept"}


# --- json-fence and embedded directives -------------------------------------

def test_json_fence_directive_is_executed_and_removed():
    text = ('Let me start the deployment wizard:\n'
            '```json\n'
            '{"action": "start_flow", "flow": "deploy_app", "args": {}}\n'
            '```')
    narration, directive = parse_directive(text)
    assert directive == {"action": "start_flow", "flow": "deploy_app",
                         "args": {}}
    assert "start_flow" not in narration
    assert "deployment wizard" in narration


def test_embedded_trailing_json_directive_is_executed():
    text = ('Sure! Deploying now.\n'
            '{"action": "call_tool", "name": "envs_list", "args": {}}')
    narration, directive = parse_directive(text)
    assert directive == {"action": "call_tool", "name": "envs_list",
                         "args": {}}
    assert "envs_list" not in narration
    assert "Deploying now." in narration


def test_non_directive_json_fence_stays_visible_narration():
    # a config snippet is not a directive: it must stay readable for the user
    text = 'Your config:\n```json\n{"name": "my-app", "port": 3000}\n```'
    narration, directive = parse_directive(text)
    assert directive is None
    assert "my-app" in narration


def test_broken_vap_fence_still_raises():
    import pytest
    from agent.prompts import DirectiveError

    with pytest.raises(DirectiveError):
        parse_directive("```vap\n{oops\n```")
