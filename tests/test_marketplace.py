"""Marketplace suite: search / details / install / installed / uninstall.

The mock mirrors the LIVE VHC 8.15.1 wire (verified against
app.vhc.virtuozzo.com): getlist ignores server-side search/category (so the
tool layer filters), getappinfo looks packages up by the app_id STRING via
the ``id`` parameter, install takes ``id`` + ``envName`` + ``settings``,
uninstall is keyed by ``appUniqueName`` (11033 on a miss), and the
InstallationService lister can be missing (1702) - the client must fall back
to the catalog ``isInstalled`` flags instead of failing.
"""

from __future__ import annotations

import httpx
import pytest

from mock.codes import APP_NOT_FOUND, APP_NOT_INSTALLED, METHOD_NOT_AVAILABLE
from mcp.jelastic_client import JelasticClient
from mcp.tools import AuthConfig, TOOLS, execute_tool
from tests.helpers import run, signin_raw

# --- harness ----------------------------------------------------------------


@pytest.fixture
def auth(raw, state) -> AuthConfig:
    return AuthConfig(host="https://mock.local",
                      session=signin_raw(raw, state))


def call(app, auth, name, args):
    """execute_tool through the real gate (confirm, validation, masking)."""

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


# --- search -----------------------------------------------------------------


def test_search_filters_client_side_live_behavior(app, auth):
    # The mock (like live VHC) returns the FULL catalog regardless of the
    # query - the tool must filter itself.
    payload = ok(app, auth, "marketplace_search", {"query": "wordpress"})
    names = [a["app_id"] for a in payload["apps"]]
    assert "wordpress" in names
    assert "wordpress-cluster" in names
    assert "wordpress-cluster-multiregions-v1" in names
    assert all("wordpress" in (a["name"] + a["app_id"]
                               + a["description"]).lower()
               or any("wordpress" in c for c in a["categories"])
               for a in payload["apps"])
    assert "mysql-cluster-main" not in names

    rows = ok(app, auth, "marketplace_search", {})
    assert rows["total"] >= 5
    row = rows["apps"][0]
    assert {"id", "app_id", "name", "description", "categories"} <= set(row)


def test_search_category_filter(app, auth):
    payload = ok(app, auth, "marketplace_search",
                 {"category": "apps/databases"})
    assert payload["apps"]
    assert all(any("apps/databases" in c for c in a["categories"])
               for a in payload["apps"])


# --- details: questions with defaults ---------------------------------------


def test_details_parses_install_questions_with_defaults(app, auth):
    payload = ok(app, auth, "marketplace_details", {"app": "wordpress"})
    questions = {q["name"]: q for q in payload["questions"]}

    # list field: default + offered values
    php = questions["php_engine"]
    assert php["type"] == "list"
    assert php["default"] == "php8.5"
    assert {v["value"] for v in php["values"]} == {"php8.5", "php8.4", "php8.3"}
    assert php["required"] is True

    # checkbox default lives in the manifest 'value'
    assert questions["ls-addon"]["type"] == "checkbox"
    assert questions["ls-addon"]["default"] is True
    assert questions["mu-addon"]["default"] is False

    # non-interactive captions are not questions
    assert "displayfield" not in questions

    assert payload["app"]["app_id"] == "wordpress"
    assert payload["app"]["name"]


def test_details_conditional_questions_and_secrets(app, auth):
    payload = ok(app, auth, "marketplace_details",
                 {"app": "wordpress-cluster-multiregions-v1"})
    questions = {q["name"]: q for q in payload["questions"]}

    # cross-region: the regions question is conditional on the topology pick
    topology = questions["db_async_topology"]
    assert topology["default"] == "async"
    async_group = topology["showIf"]["async"]
    regions = async_group[0]
    assert regions["type"] == "regionlist"
    assert regions["multiSelect"] is True
    assert (regions["min"], regions["max"]) == (2, 5)

    # envname question is required and offers a generated name
    envname = questions["envName"]
    assert envname["type"] == "envname" and envname["required"] is True
    assert envname["randomName"] is True

    mysql = ok(app, auth, "marketplace_details", {"app": "mysql-cluster-main"})
    mysql_q = {q["name"]: q for q in mysql["questions"]}
    assert mysql_q["db_user"]["regex"]
    assert mysql_q["db_pass"]["secret"] is True  # masked everywhere
    # ...including its generated default in the details output
    assert mysql_q["db_pass"]["default"] == "***"


def test_details_accepts_numeric_catalog_id(app, auth):
    payload = ok(app, auth, "marketplace_details", {"app": "57"})
    assert payload["app"]["app_id"] == "wordpress"


def test_details_unknown_app_lists_available(app, auth):
    error = fail(app, auth, "marketplace_details", {"app": "no-such-app"})
    assert "not found" in error["message"]
    assert "available packages:" in error["message"]
    # did-you-mean entries are "name (app_id)" so the model can retry with
    # the identifier the tools accept
    assert "WordPress Standalone Kit (wordpress)" in error["message"]


# --- install ----------------------------------------------------------------


def test_install_requires_confirm_and_mutates_nothing(app, auth, raw, state):
    error = fail(app, auth, "marketplace_install",
                 {"app": "wordpress", "env_name": "mcp-test-mp1"})
    assert error["code"] == "confirm_required"
    assert not state.envs  # nothing was created


def test_install_happy_path_with_defaults_and_masking(app, auth, state):
    payload = ok(app, auth, "marketplace_install", {
        "app": "mysql-cluster-main", "env_name": "mcp-test-mp2",
        "confirm": True,
        "settings": {"db_type": "mariadb", "db_pass": "sup3rsecret"},
    })
    assert payload["env_name"] == "mcp-test-mp2"
    # defaults filled: replication_type from the manifest, db_user default
    sent = state.envs["mcp-test-mp2"].installations[0]["settings"]
    assert sent == {"db_type": "mariadb", "db_pass": "sup3rsecret",
                    "replication_type": "async", "db_user": "jelastic"}
    # secret masked in the tool result, never echoed
    assert payload["settings"]["db_pass"] == "***"
    assert "sup3rsecret" not in str(payload)
    assert state.envs["mcp-test-mp2"].status in ("creating", "running")


def test_install_fills_generated_secret_default_masked(app, auth, state):
    # a package's generated password default reaches the platform but is
    # never echoed back in the tool result
    payload = ok(app, auth, "marketplace_install", {
        "app": "mysql-cluster-main", "env_name": "mcp-test-mp9",
        "confirm": True, "settings": {"db_type": "mysql"}})
    sent = state.envs["mcp-test-mp9"].installations[0]["settings"]
    assert sent["db_pass"] == "autogenerated-pa55"
    assert payload["settings"]["db_pass"] == "***"
    assert "autogenerated-pa55" not in str(payload)


def test_install_validates_values_against_manifest(app, auth, state):
    error = fail(app, auth, "marketplace_install", {
        "app": "mysql-cluster-main", "env_name": "mcp-test-mp3",
        "confirm": True, "settings": {"db_user": "bad user!"},
    })
    assert "pattern" in error["message"]
    assert "sup3rsecret" not in error["message"]

    error = fail(app, auth, "marketplace_install", {
        "app": "wordpress", "env_name": "mcp-test-mp3", "confirm": True,
        "settings": {"php_engine": "cobol"},
    })
    assert "not offered by the package" in error["message"]
    assert "php8.5" in error["message"]  # did-you-mean: the offered values

    error = fail(app, auth, "marketplace_install", {
        "app": "wordpress", "env_name": "mcp-test-mp3", "confirm": True,
        "settings": {"nope": 1},
    })
    assert "unknown setting [nope]" in error["message"]
    assert "available settings:" in error["message"]

    assert not state.envs  # every refusal happened before the platform call


def test_install_checkbox_coercion(app, auth, state):
    ok(app, auth, "marketplace_install", {
        "app": "wordpress", "env_name": "mcp-test-mp4", "confirm": True,
        "settings": {"mu-addon": "true", "ls-addon": False},
    })
    sent = state.envs["mcp-test-mp4"].installations[0]["settings"]
    assert sent["mu-addon"] is True and sent["ls-addon"] is False


def test_install_cross_region_questions_required_when_active(app, auth,
                                                             state):
    # the async topology branch requires 2..5 regions - none given is a
    # named refusal, not a silent default
    error = fail(app, auth, "marketplace_install", {
        "app": "wordpress-cluster-multiregions-v1",
        "env_name": "mcp-test-mp5", "confirm": True,
        "settings": {"db_async_topology": "async"},
    })
    assert "[regions]" in error["message"]

    # too few regions is refused with the bound
    error = fail(app, auth, "marketplace_install", {
        "app": "wordpress-cluster-multiregions-v1",
        "env_name": "mcp-test-mp5", "confirm": True,
        "settings": {"db_async_topology": "async", "regions": ["eu1"]},
    })
    assert "at least 2" in error["message"]

    # picking the sync branch with valid regions installs, envname filled
    # from the tool's env_name
    ok(app, auth, "marketplace_install", {
        "app": "wordpress-cluster-multiregions-v1",
        "env_name": "mcp-test-mp5", "confirm": True,
        "settings": {"db_async_topology": "sync",
                     "regions": ["eu1", "eu2", "us1"]},
    })
    sent = state.envs["mcp-test-mp5"].installations[0]["settings"]
    assert sent["regions"] == ["eu1", "eu2", "us1"]
    assert sent["envName"] == "mcp-test-mp5"
    assert sent["loadGrowth"] == "slow"  # untouched default


# --- installed / uninstall --------------------------------------------------


def test_installed_roundtrip_and_uninstall(app, auth, state):
    assert "not found" in fail(app, auth, "marketplace_installed",
                               {"env_name": "ghost-env"})["message"]

    ok(app, auth, "marketplace_install", {
        "app": "wordpress", "env_name": "mcp-test-mp6", "confirm": True})
    listing = ok(app, auth, "marketplace_installed",
                 {"env_name": "mcp-test-mp6"})
    assert listing["source"] == "installation_list"
    assert len(listing["installations"]) == 1
    unique_name = listing["installations"][0]["appUniqueName"]

    # uninstall is confirm-gated
    error = fail(app, auth, "marketplace_uninstall",
                 {"env_name": "mcp-test-mp6", "id": unique_name})
    assert error["code"] == "confirm_required"

    ok(app, auth, "marketplace_uninstall",
       {"env_name": "mcp-test-mp6", "id": unique_name, "confirm": True})
    listing = ok(app, auth, "marketplace_installed",
                 {"env_name": "mcp-test-mp6"})
    assert listing["installations"] == []

    # a second uninstall of the same id: clear not-installed error
    error = fail(app, auth, "marketplace_uninstall",
                 {"env_name": "mcp-test-mp6", "id": unique_name,
                  "confirm": True})
    assert error["code"] == "not_installed"


def test_installed_falls_back_when_lister_missing(app, auth, state,
                                                  monkeypatch):
    # Live VHC 8.15.1: installation/rest/getlist answers 1702 (script not
    # found). The client must degrade to catalog isInstalled flags.
    ok(app, auth, "marketplace_install", {
        "app": "wordpress", "env_name": "mcp-test-mp7", "confirm": True})

    def broken_getlist(session, env_name=None):
        return METHOD_NOT_AVAILABLE, {
            "error": "script = api.installation.GetList not found"}

    monkeypatch.setattr(state, "installation_getlist", broken_getlist)
    listing = ok(app, auth, "marketplace_installed", {"env_name": "mcp-test-mp7"})
    assert listing["source"] == "catalog_isinstalled"
    assert any(a["app_id"] == "wordpress" for a in listing["installations"])
    assert "best-effort" in listing["note"]


# --- addons + raw wire forms ------------------------------------------------


def test_addons_by_package(app, auth):
    payload = ok(app, auth, "marketplace_addons", {"app": "wordpress"})
    assert {a["app_id"] for a in payload["addons"]} == {"wp-backup",
                                                        "wp-restore"}
    error = fail(app, auth, "marketplace_addons", {"app": "zzz"})
    assert "available packages:" in error["message"]


def test_raw_wire_forms_match_live_shapes(raw, state):
    session = signin_raw(raw, state)

    # getappinfo is keyed by the app_id STRING via the 'id' parameter
    body = raw.get("/1.0/marketplace/app/rest/getappinfo",
                   params={"session": session, "id": "wordpress"}).json()
    assert body["result"] == 0
    assert body["app"]["jps"]["settings"]["fields"]
    body = raw.get("/1.0/marketplace/app/rest/getappinfo",
                   params={"session": session, "id": "57"}).json()
    assert body["result"] == APP_NOT_FOUND

    # install without envName: the exact live error shape
    body = raw.post("/1.0/marketplace/app/rest/install",
                    data={"session": session, "id": "wordpress"}).json()
    assert body["result"] == 3
    assert "env.shortdomain" in body["error"]

    # uninstall without appUniqueName: the exact live error shape
    body = raw.post("/1.0/marketplace/installation/rest/uninstall",
                    data={"session": session}).json()
    assert body["result"] == 3
    assert "appUniqueName" in body["error"]
    body = raw.post("/1.0/marketplace/installation/rest/uninstall",
                    data={"session": session,
                          "appUniqueName": "zzz@nope"}).json()
    assert body["result"] == APP_NOT_INSTALLED


def test_getlist_isinstalled_flag(app, auth, raw, state):
    ok(app, auth, "marketplace_install", {
        "app": "wordpress", "env_name": "mcp-test-mp8", "confirm": True})
    rows = ok(app, auth, "marketplace_search", {"query": "wordpress"})
    installed = {a["app_id"] for a in rows["apps"] if a["is_installed"]}
    assert installed == {"wordpress"}


def test_tool_specs_marked_mutating():
    for name in ("marketplace_install", "marketplace_uninstall"):
        assert TOOLS[name].mutating
    for name in ("marketplace_search", "marketplace_details",
                 "marketplace_addons", "marketplace_installed"):
        assert not TOOLS[name].mutating
