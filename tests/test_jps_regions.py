"""JPS extras + regions/migration suite (WORKPLAN-SCENARIOS A4, A9, B6).

Tools under test (mock platform, real execute_tool gate):
- ``jps_install`` - custom JPS install (URL or inline manifest, settings
  validated before any platform call),
- ``jps_update`` - type:update manifests,
- ``jps_log`` - Cloud Scripting console (where JPS failures report),
- ``regions_list`` / ``env_migrate`` - regions and migration with the
  checkmigrationpossibility pre-flight and the from -> to recap.

The A9 wiring is covered at the flow level: a failed JPS install must
diagnose WITH the Cloud Scripting console error on the error card.
"""

from __future__ import annotations

import json
import time

import httpx
import pytest

from mcp.jelastic_client import JelasticClient
from mcp.tools import AuthConfig, TOOLS, execute_tool
from tests.helpers import TRANSITION, run, signin_raw
from tests.test_mcp_tools import make_env

JPS_INLINE = "type: install\nname: hello\n"
JPS_TABBED = "type: install\n\tname: tabbed\n"   # faithful 11001


# --- harness ----------------------------------------------------------------


@pytest.fixture
def auth(raw, state) -> AuthConfig:
    return AuthConfig(host="https://mock.local",
                      session=signin_raw(raw, state))


def call(app, auth, name, args):
    async def _go():
        return await execute_tool(
            name, args, auth, transport=httpx.ASGITransport(app=app),
            timeout=10.0, poll_interval=0.01)

    return run(_go())


def ok(app, auth, name, args):
    payload, is_error = call(app, auth, name, args)
    assert not is_error, payload
    return payload


def fail(app, auth, name, args):
    payload, is_error = call(app, auth, name, args)
    assert is_error, payload
    return payload["error"]


# --- jps_install (A4) -------------------------------------------------------


def test_jps_install_and_update_record_installations(app, auth, raw, state):
    make_env(raw, auth.session, name="jps-a")
    payload = ok(app, auth, "jps_install", {
        "env_name": "jps-a", "jps": JPS_INLINE,
        "settings": {"k": "v"}, "confirm": True})
    assert "successText" in payload
    assert "jps_log" in payload["detail"]      # points at the console
    installs = state.envs["jps-a"].installations
    assert len(installs) == 1
    stored = installs[0]["settings"]
    stored = json.loads(stored) if isinstance(stored, str) else stored
    assert stored == {"k": "v"}

    payload = ok(app, auth, "jps_update", {
        "env_name": "jps-a", "jps": JPS_INLINE, "confirm": True})
    assert "successText" in payload
    installs = state.envs["jps-a"].installations
    assert len(installs) == 2 and installs[1]["action"] == "update"


def test_jps_install_settings_validation_before_platform(app, auth, raw,
                                                         state):
    make_env(raw, auth.session, name="jps-s")
    seen_before = len(state.calls)
    for settings in ("{not json",
                     ["not", "an", "object"],
                     {"k": {"nested": 1}},
                     {"k": ["ok", {"nested": 2}]}):
        error = fail(app, auth, "jps_install", {
            "env_name": "jps-s", "jps": JPS_INLINE,
            "settings": settings, "confirm": True})
        assert error["code"] == "invalid_parameter", error
    assert len(state.calls) == seen_before   # nothing reached the platform

    # a JSON string of an object IS accepted and travels as a JSON string
    payload = ok(app, auth, "jps_install", {
        "env_name": "jps-s", "jps": JPS_INLINE,
        "settings": '{"a": "b", "n": 2, "flag": true}', "confirm": True})
    assert payload["successText"]
    stored = state.envs["jps-s"].installations[-1]["settings"]
    stored = json.loads(stored) if isinstance(stored, str) else stored
    assert stored == {"a": "b", "n": 2, "flag": True}


def test_jps_install_corrupted_manifest_error_contract(app, auth, raw, state):
    make_env(raw, auth.session, name="jps-bad")
    error = fail(app, auth, "jps_install", {
        "env_name": "jps-bad", "jps": JPS_TABBED, "confirm": True})
    # translated contract JSON, never a raw platform body
    assert error["code"] == "manifest_corrupted"
    assert "manifest" in error["message"].lower()


# --- jps_log (A9) -----------------------------------------------------------


def test_jps_log_carries_the_console_error(app, auth, raw, state):
    make_env(raw, auth.session, name="jps-log")
    ok(app, auth, "jps_install", {
        "env_name": "jps-log", "jps": JPS_INLINE, "confirm": True})
    fail(app, auth, "jps_install", {
        "env_name": "jps-log", "jps": JPS_TABBED, "confirm": True})

    payload = ok(app, auth, "jps_log", {})
    lines = payload["lines"]
    assert payload["count"] == len(lines) >= 2
    joined = "\n".join(lines)
    assert "[info] [install] JPS install #1 completed" in joined
    assert "[error] [install] JPS manifest corrupted / not parsed" in joined


def test_jps_log_empty_console_is_data(app, auth, raw):
    payload = ok(app, auth, "jps_log", {})
    assert payload["lines"] == []
    assert payload["count"] == 0
    assert "Cloud Scripting console" in payload["detail"]


# --- regions & migration (B6) -----------------------------------------------


def test_regions_list_normalizes_display_names(app, auth):
    payload = ok(app, auth, "regions_list", {})
    names = [r["name"] for r in payload["regions"]]
    assert names == ["default", "eu-1", "us-1"]
    by_name = {r["name"]: r["display_name"] for r in payload["regions"]}
    assert by_name["eu-1"] == "Europe"
    assert by_name["us-1"] == "USA"      # {"en": "USA"} dict form normalized


def test_env_migrate_moves_with_from_to_recap(app, auth, raw, state):
    make_env(raw, auth.session, name="mig")
    assert state.envs["mig"].region == "default"
    payload = ok(app, auth, "env_migrate", {
        "env_name": "mig", "region": "eu-1", "confirm": True})
    assert payload["from"] == "default"
    assert payload["to"] == "eu-1"
    assert payload["recap"] == "[mig] moved from [default] to [eu-1]"
    assert "from [default] to [eu-1]" in payload["detail"]
    assert state.envs["mig"].region == "eu-1"


def test_env_migrate_same_region_is_a_question_not_a_crash(app, auth, raw,
                                                           state):
    make_env(raw, auth.session, name="mig-same")
    error = fail(app, auth, "env_migrate", {
        "env_name": "mig-same", "region": "default", "confirm": True})
    assert error["code"] == "invalid_parameter"
    assert "already in region" in error["message"]
    assert state.envs["mig-same"].region == "default"


def test_env_migrate_unknown_region_lists_available(app, auth, raw, state):
    make_env(raw, auth.session, name="mig-unknown")
    error = fail(app, auth, "env_migrate", {
        "env_name": "mig-unknown", "region": "mars-1", "confirm": True})
    assert error["code"] == "invalid_parameter"
    # data, not counts: the message names the regions the user can pick
    assert "available regions:" in error["message"]
    assert "eu-1" in error["message"] and "us-1" in error["message"]


def test_env_migrate_blocked_translates_migration_not_possible(app, auth,
                                                               raw, state):
    make_env(raw, auth.session, name="mig-busy")
    state.envs["mig-busy"].pending = (time.monotonic() + 99, "running")
    error = fail(app, auth, "env_migrate", {
        "env_name": "mig-busy", "region": "eu-1", "confirm": True})
    assert error["code"] == "migration_not_possible"
    assert "in progress" in error["message"]
    assert state.envs["mig-busy"].region == "default"   # nothing moved


# --- A9 wiring: the diagnosis shows the Cloud Scripting console --------------

def test_diagnose_shows_cloud_scripting_console(app, state):
    from tests.test_flows import (
        FINISH, FakeLLM, FakeVerifier, assert_contract, cards, drive_chat,
        llm_tool, make_agent, make_env as fl_make_env, scenario_headers,
        tool_calls,
    )

    token = fl_make_env(state, "shop-jps")
    llm = FakeLLM(
        llm_tool("jps_install", {
            "env_name": "shop-jps",
            "jps": '{\t"jpsType": "install", "name": "shop"}'},
            "Installing the package."),
        FINISH)
    agent_app = make_agent(app, llm=llm, verifier=FakeVerifier())

    events = run(drive_chat(
        agent_app, "conv-console", "Install it",
        [{"kind": "confirm", "approved": True},        # the failing install
         {"kind": "card", "action": "open_url",        # dismiss the error card
          "payload": {}}],
        scenario_headers(token)))
    assert_contract(events)

    # the error card must surface the Cloud Scripting console error (A9)
    errors = cards(events, "error")
    assert errors, "a failed JPS install must produce an error card"
    body = errors[0]["body_md"].lower()
    assert "console" in body
    assert "manifest corrupted" in body

    # the diagnosis really read jps_log
    names = [p["name"] for name, p in events if name == "tool_call"]
    assert "jps_log" in names
