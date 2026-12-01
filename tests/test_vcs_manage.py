"""Wave 2 tool class: VCS project manage (A6).

vcs_projects / vcs_update (pull + redeploy) / vcs_remove against the mock's
environment/deployment/rest/* family - the manage loop after deploy_vcs.
"""

from __future__ import annotations

from tests.helpers import call_tool, make_env


def test_vcs_projects_empty_then_registered(app, state):
    token = make_env(state, "w2-vcs")
    payload, is_error = call_tool(app, token, "vcs_projects",
                                  {"env_name": "w2-vcs"})
    assert not is_error
    assert payload["projects"] == []
    assert payload["count"] == 0

    code, _ = state.addrepo(token, "w2-vcs", "ROOT",
                            "https://github.com/acme/demo", "main")
    assert code == 0
    payload, is_error = call_tool(app, token, "vcs_projects",
                                  {"env_name": "w2-vcs"})
    assert not is_error
    assert payload["count"] == 1
    row = payload["projects"][0]
    assert row["context"] == "ROOT"
    assert row["url"] == "https://github.com/acme/demo"
    assert row["branch"] == "main"


def test_vcs_update_pulls_and_redeploys(app, state):
    token = make_env(state, "w2-vcs")
    state.addrepo(token, "w2-vcs", "ROOT", "https://github.com/acme/demo",
                  "main")
    payload, is_error = call_tool(app, token, "vcs_update",
                                  {"env_name": "w2-vcs", "confirm": True})
    assert not is_error
    assert payload["context"] == "ROOT"
    assert payload["steps"] == ["update"]
    assert "pulled the latest revision and redeployed" in payload["detail"]
    assert "environment/deployment/rest/update" in state.calls


def test_vcs_update_requires_confirm_and_mutates_nothing(app, state):
    token = make_env(state, "w2-vcs")
    state.addrepo(token, "w2-vcs", "ROOT", "https://github.com/acme/demo",
                  "main")
    payload, is_error = call_tool(app, token, "vcs_update",
                                  {"env_name": "w2-vcs"})
    assert is_error
    assert payload["error"]["code"] == "confirm_required"
    assert "environment/deployment/rest/update" not in state.calls


def test_vcs_remove_deletes_the_project(app, state):
    token = make_env(state, "w2-vcs")
    state.addrepo(token, "w2-vcs", "ROOT", "https://github.com/acme/demo",
                  "main")
    payload, is_error = call_tool(app, token, "vcs_remove",
                                  {"env_name": "w2-vcs", "project": "ROOT",
                                   "confirm": True})
    assert not is_error
    assert "removed" in payload["detail"]
    payload, _ = call_tool(app, token, "vcs_projects", {"env_name": "w2-vcs"})
    assert payload["projects"] == []


def test_vcs_remove_unknown_project_lists_available(app, state):
    token = make_env(state, "w2-vcs")
    state.addrepo(token, "w2-vcs", "ROOT", "https://github.com/acme/demo",
                  "main")
    payload, is_error = call_tool(app, token, "vcs_remove",
                                  {"env_name": "w2-vcs", "project": "NOPE",
                                   "confirm": True})
    assert is_error
    assert payload["error"]["code"] == "invalid_parameter"
    assert "available projects: ROOT" in payload["error"]["message"]


def test_vcs_remove_requires_confirm(app, state):
    token = make_env(state, "w2-vcs")
    state.addrepo(token, "w2-vcs", "ROOT", "https://github.com/acme/demo",
                  "main")
    payload, is_error = call_tool(app, token, "vcs_remove",
                                  {"env_name": "w2-vcs", "project": "ROOT"})
    assert is_error
    assert payload["error"]["code"] == "confirm_required"
    payload, _ = call_tool(app, token, "vcs_projects", {"env_name": "w2-vcs"})
    assert payload["count"] == 1
