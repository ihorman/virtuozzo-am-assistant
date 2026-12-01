"""Wave 2 tool class: external (public) IPs (D5).

ext_ip_set / ext_ip_attach / ext_ip_detach / ext_ip_swap - confirm-heavy,
exact targets only (a miss lists what exists)."""

from __future__ import annotations

import time

from tests.helpers import TRANSITION, call_tool, make_env, make_token


def _two_envs(state, first="w2-blue", second="w2-green"):
    token = make_token(state)
    for name in (first, second):
        code, payload = state.createenvironment(token, {"shortdomain": name},
                                                None)
        assert code == 0, payload
    time.sleep(TRANSITION + 0.02)
    state.advance_all()
    return token


def test_attach_set_count_detach(app, state):
    token = make_env(state, "w2-ips")
    payload, is_error = call_tool(
        app, token, "ext_ip_attach",
        {"env_name": "w2-ips", "node_group": "cp", "confirm": True})
    assert not is_error, payload
    assert len(payload["result"]["extIPs"]) == 1

    payload, is_error = call_tool(
        app, token, "ext_ip_set",
        {"env_name": "w2-ips", "node_group": "cp", "count": 3,
         "confirm": True})
    assert not is_error
    assert len(payload["result"]["extIPs"]) == 3

    payload, is_error = call_tool(
        app, token, "ext_ip_detach",
        {"env_name": "w2-ips", "node_group": "cp", "confirm": True})
    assert not is_error
    assert len(payload["result"]["extIPs"]) == 2

    payload, is_error = call_tool(
        app, token, "ext_ip_set",
        {"env_name": "w2-ips", "node_group": "cp", "count": 0,
         "confirm": True})
    assert not is_error
    assert payload["result"]["extIPs"] == []


def test_swap_moves_ips_between_envs(app, state):
    token = _two_envs(state)
    call_tool(app, token, "ext_ip_attach",
              {"env_name": "w2-blue", "node_group": "cp", "confirm": True})
    call_tool(app, token, "ext_ip_attach",
              {"env_name": "w2-blue", "node_group": "cp", "confirm": True})
    payload, is_error = call_tool(
        app, token, "ext_ip_swap",
        {"src_env_name": "w2-blue", "dst_env_name": "w2-green",
         "confirm": True})
    assert not is_error, payload
    assert payload["src_env_name"] == "w2-blue"
    assert payload["dst_env_name"] == "w2-green"
    assert "blue/green" in payload["detail"]
    assert state.envs["w2-blue"].ext_ips.get("cp", []) == []
    assert len(state.envs["w2-green"].ext_ips.get("cp", [])) == 2


def test_unknown_node_group_lists_available_groups(app, state):
    token = make_env(state, "w2-ips")
    payload, is_error = call_tool(
        app, token, "ext_ip_attach",
        {"env_name": "w2-ips", "node_group": "nope", "confirm": True})
    assert is_error
    assert payload["error"]["code"] == "invalid_parameter"
    assert "available node groups: cp" in payload["error"]["message"]


def test_unknown_env_lists_available_envs(app, state):
    token = make_env(state, "w2-ips")
    payload, is_error = call_tool(
        app, token, "ext_ip_swap",
        {"src_env_name": "w2-ips", "dst_env_name": "ghost-env",
         "confirm": True})
    assert is_error
    assert payload["error"]["code"] == "invalid_parameter"
    assert "available environments:" in payload["error"]["message"]


def test_swap_same_env_refused(app, state):
    token = make_env(state, "w2-ips")
    payload, is_error = call_tool(
        app, token, "ext_ip_swap",
        {"src_env_name": "w2-ips", "dst_env_name": "w2-ips",
         "confirm": True})
    assert is_error
    assert payload["error"]["code"] == "invalid_parameter"


def test_detach_without_ip_is_a_clear_error(app, state):
    token = make_env(state, "w2-ips")
    payload, is_error = call_tool(
        app, token, "ext_ip_detach",
        {"env_name": "w2-ips", "node_group": "cp", "confirm": True})
    assert is_error
    assert payload["error"]["code"] == "invalid_parameter"
    assert "no external IP" in payload["error"]["message"]


def test_all_four_require_confirm_and_mutate_nothing(app, state):
    token = _two_envs(state)
    calls = [
        ("ext_ip_set", {"env_name": "w2-blue", "node_group": "cp",
                        "count": 1}),
        ("ext_ip_attach", {"env_name": "w2-blue", "node_group": "cp"}),
        ("ext_ip_detach", {"env_name": "w2-blue", "node_group": "cp"}),
        ("ext_ip_swap", {"src_env_name": "w2-blue",
                         "dst_env_name": "w2-green"}),
    ]
    for name, args in calls:
        payload, is_error = call_tool(app, token, name, args)
        assert is_error, (name, payload)
        assert payload["error"]["code"] == "confirm_required", name
    assert state.envs["w2-blue"].ext_ips == {}
    assert state.envs["w2-green"].ext_ips == {}
