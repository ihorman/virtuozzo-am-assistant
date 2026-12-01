"""Wave 2 tool class: container run config (C2, C3).

container_env_get/set, container_volumes_list/add/remove,
container_config_get, container_entrypoint_set, container_cmd_set -
per node id or per node group."""

from __future__ import annotations

from tests.helpers import call_tool, make_env


def test_container_env_set_get_remove(app, state):
    token = make_env(state, "w2-ctr")
    payload, is_error = call_tool(
        app, token, "container_env_set",
        {"env_name": "w2-ctr", "node_group": "cp",
         "variables": {"A": "1", "B": "2"}, "confirm": True})
    assert not is_error, payload
    assert payload["set"] == ["A", "B"]
    assert payload["variables"] == {"A": "1", "B": "2"}

    payload, _ = call_tool(app, token, "container_env_get",
                           {"env_name": "w2-ctr", "node_group": "cp"})
    assert payload["variables"] == {"A": "1", "B": "2"}
    assert payload["count"] == 2

    payload, is_error = call_tool(
        app, token, "container_env_set",
        {"env_name": "w2-ctr", "node_group": "cp", "remove": ["A"],
         "confirm": True})
    assert not is_error
    assert payload["removed"] == ["A"]
    assert payload["variables"] == {"B": "2"}


def test_container_env_set_needs_variables_or_remove(app, state):
    token = make_env(state, "w2-ctr")
    payload, is_error = call_tool(
        app, token, "container_env_set",
        {"env_name": "w2-ctr", "node_group": "cp", "confirm": True})
    assert is_error
    assert payload["error"]["code"] == "invalid_parameter"


def test_container_env_set_requires_confirm(app, state):
    token = make_env(state, "w2-ctr")
    payload, is_error = call_tool(
        app, token, "container_env_set",
        {"env_name": "w2-ctr", "node_group": "cp",
         "variables": {"A": "1"}})
    assert is_error
    assert payload["error"]["code"] == "confirm_required"


def test_node_id_and_node_group_are_exclusive(app, state):
    token = make_env(state, "w2-ctr")
    payload, is_error = call_tool(
        app, token, "container_env_get",
        {"env_name": "w2-ctr", "node_id": 1002, "node_group": "cp"})
    assert is_error
    assert payload["error"]["code"] == "invalid_parameter"
    assert "not both" in payload["error"]["message"]


def test_container_env_by_node_id(app, state):
    token = make_env(state, "w2-ctr")
    node_id = state.envs["w2-ctr"].nodes[0].id
    payload, is_error = call_tool(
        app, token, "container_env_set",
        {"env_name": "w2-ctr", "node_id": node_id,
         "variables": {"NODE_ONLY": "yes"}, "confirm": True})
    assert not is_error, payload
    payload, _ = call_tool(app, token, "container_env_get",
                           {"env_name": "w2-ctr", "node_id": node_id})
    assert payload["variables"] == {"NODE_ONLY": "yes"}


def test_volumes_add_list_remove(app, state):
    token = make_env(state, "w2-ctr")
    payload, is_error = call_tool(
        app, token, "container_volumes_add",
        {"env_name": "w2-ctr", "node_group": "cp", "path": "/data",
         "read_only": True, "confirm": True})
    assert not is_error, payload
    assert payload["path"] == "/data"
    assert payload["read_only"] is True
    assert payload["count"] == 1

    payload, _ = call_tool(app, token, "container_volumes_list",
                           {"env_name": "w2-ctr", "node_group": "cp"})
    assert payload["count"] == 1
    assert payload["volumes"][0]["path"] == "/data"
    assert payload["volumes"][0]["readOnly"] is True

    payload, is_error = call_tool(
        app, token, "container_volumes_remove",
        {"env_name": "w2-ctr", "node_group": "cp", "path": "/data",
         "confirm": True})
    assert not is_error
    assert payload["count"] == 0


def test_volumes_remove_missing_is_a_clear_error(app, state):
    token = make_env(state, "w2-ctr")
    payload, is_error = call_tool(
        app, token, "container_volumes_remove",
        {"env_name": "w2-ctr", "node_group": "cp", "path": "/ghost",
         "confirm": True})
    assert is_error
    assert payload["error"]["code"] == "invalid_parameter"
    assert "/ghost" in payload["error"]["message"]


def test_volumes_mutations_require_confirm(app, state):
    token = make_env(state, "w2-ctr")
    for name, args in (
            ("container_volumes_add",
             {"env_name": "w2-ctr", "node_group": "cp", "path": "/data"}),
            ("container_volumes_remove",
             {"env_name": "w2-ctr", "node_group": "cp", "path": "/data"})):
        payload, is_error = call_tool(app, token, name, args)
        assert is_error
        assert payload["error"]["code"] == "confirm_required", name
    payload, _ = call_tool(app, token, "container_volumes_list",
                           {"env_name": "w2-ctr", "node_group": "cp"})
    assert payload["count"] == 0


def test_entrypoint_and_cmd_set_visible_in_run_config(app, state):
    token = make_env(state, "w2-ctr")
    payload, is_error = call_tool(
        app, token, "container_entrypoint_set",
        {"env_name": "w2-ctr", "entrypoint": "/entrypoint.sh",
         "confirm": True})
    assert not is_error, payload
    payload, is_error = call_tool(
        app, token, "container_cmd_set",
        {"env_name": "w2-ctr", "cmd": "sleep infinity", "confirm": True})
    assert not is_error

    payload, is_error = call_tool(app, token, "container_config_get",
                                  {"env_name": "w2-ctr"})
    assert not is_error
    assert payload["entrypoint"] == "/entrypoint.sh"
    assert payload["cmd"] == "sleep infinity"
    assert payload["config"]["volumes"] == []


def test_entrypoint_and_cmd_require_confirm(app, state):
    token = make_env(state, "w2-ctr")
    for name, args in (
            ("container_entrypoint_set",
             {"env_name": "w2-ctr", "entrypoint": "/entrypoint.sh"}),
            ("container_cmd_set",
             {"env_name": "w2-ctr", "cmd": "sleep infinity"})):
        payload, is_error = call_tool(app, token, name, args)
        assert is_error
        assert payload["error"]["code"] == "confirm_required", name
