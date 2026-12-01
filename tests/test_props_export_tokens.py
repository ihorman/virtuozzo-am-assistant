"""Wave 2 tool classes: env properties (C7), env export (E5), API tokens and
sessions (E7, read-only).

env_property_get/set/remove, env_export/getexports/download, token_list,
session_list (metadata rows - secret values masked)."""

from __future__ import annotations

import json

from tests.helpers import call_tool, make_env


# --- environment properties (C7) --------------------------------------------

def test_property_set_get_remove(app, state):
    token = make_env(state, "w2-props")
    payload, is_error = call_tool(
        app, token, "env_property_set",
        {"env_name": "w2-props", "name": "deploy.group", "value": "blue",
         "confirm": True})
    assert not is_error, payload
    assert payload["steps"] == ["addenvproperty", "applyenvproperty"]

    payload, is_error = call_tool(
        app, token, "env_property_get",
        {"env_name": "w2-props", "name": "deploy.group"})
    assert not is_error
    assert payload["value"] == "blue"
    assert payload["property"]["applied"] is True

    payload, is_error = call_tool(
        app, token, "env_property_get", {"env_name": "w2-props"})
    assert not is_error
    assert payload["properties"]["deploy.group"]["value"] == "blue"

    payload, is_error = call_tool(
        app, token, "env_property_remove",
        {"env_name": "w2-props", "name": "deploy.group", "confirm": True})
    assert not is_error
    assert payload["steps"] == ["removeenvproperty"]
    assert state.envs["w2-props"].properties == {}


def test_property_get_unknown_name_is_a_clear_error(app, state):
    token = make_env(state, "w2-props")
    payload, is_error = call_tool(
        app, token, "env_property_get",
        {"env_name": "w2-props", "name": "ghost.key"})
    assert is_error
    assert payload["error"]["code"] == "invalid_parameter"
    assert "ghost.key" in payload["error"]["message"]


def test_property_mutations_require_confirm(app, state):
    token = make_env(state, "w2-props")
    for name, args in (
            ("env_property_set",
             {"env_name": "w2-props", "name": "k", "value": "v"}),
            ("env_property_remove",
             {"env_name": "w2-props", "name": "k"})):
        payload, is_error = call_tool(app, token, name, args)
        assert is_error
        assert payload["error"]["code"] == "confirm_required", name


# --- environment export (E5) ------------------------------------------------

def test_export_flow_export_list_download(app, state):
    token = make_env(state, "w2-export")
    payload, is_error = call_tool(
        app, token, "env_export",
        {"env_name": "w2-export", "confirm": True})
    assert not is_error, payload
    export_id = payload["export"]["id"]
    assert "asynchronous" in payload["detail"]

    payload, is_error = call_tool(app, token, "env_getexports",
                                  {"env_name": "w2-export"})
    assert not is_error
    assert payload["count"] == 1
    assert payload["exports"][0]["id"] == export_id

    payload, is_error = call_tool(
        app, token, "env_download",
        {"env_name": "w2-export", "export_id": export_id})
    assert not is_error
    assert payload["url"].startswith("https://")
    assert payload["export_id"] == str(export_id)


def test_export_download_accepts_string_ids(app, state):
    token = make_env(state, "w2-export")
    payload, _ = call_tool(app, token, "env_export",
                           {"env_name": "w2-export", "confirm": True})
    export_id = payload["export"]["id"]
    payload, is_error = call_tool(
        app, token, "env_download",
        {"env_name": "w2-export", "export_id": str(export_id)})
    assert not is_error
    assert payload["url"]


def test_download_unknown_export_lists_available(app, state):
    token = make_env(state, "w2-export")
    call_tool(app, token, "env_export",
              {"env_name": "w2-export", "confirm": True})
    payload, is_error = call_tool(
        app, token, "env_download",
        {"env_name": "w2-export", "export_id": 999999})
    assert is_error
    assert payload["error"]["code"] == "invalid_parameter"
    assert "available exports:" in payload["error"]["message"]


def test_getexports_empty_says_how_to_create_one(app, state):
    token = make_env(state, "w2-export")
    payload, is_error = call_tool(app, token, "env_getexports",
                                  {"env_name": "w2-export"})
    assert not is_error
    assert payload["count"] == 0
    assert "env_export" in payload["detail"]


def test_env_export_requires_confirm(app, state):
    token = make_env(state, "w2-export")
    payload, is_error = call_tool(app, token, "env_export",
                                  {"env_name": "w2-export"})
    assert is_error
    assert payload["error"]["code"] == "confirm_required"
    assert state.envs["w2-export"].exports == []


# --- API tokens & sessions (E7, read-only) ----------------------------------

def test_token_list_is_metadata_only(app, state):
    token = make_env(state, "w2-tokens")
    payload, is_error = call_tool(app, token, "token_list", {})
    assert not is_error
    assert payload["count"] == 1
    row = payload["tokens"][0]
    assert row["name"] == "ci-token"        # metadata survives
    assert row["scopes"] == ["read", "write"]
    assert row["token"] == "***"            # the value never leaks
    assert state.tokens[0]["token"] not in json.dumps(payload)


def test_session_list_masks_session_values(app, state):
    token = make_env(state, "w2-tokens")
    payload, is_error = call_tool(app, token, "session_list", {})
    assert not is_error
    assert payload["count"] >= 1
    rows = payload["sessions"]
    assert all(row["session"] == "***" for row in rows)
    assert any(row["current"] is True for row in rows)
    assert token not in json.dumps(payload)


def test_token_and_session_lists_are_read_only(app, state):
    token = make_env(state, "w2-tokens")
    for name in ("token_list", "session_list"):
        payload, is_error = call_tool(app, token, name, {})
        assert not is_error
        assert "read-only" in payload["detail"]
