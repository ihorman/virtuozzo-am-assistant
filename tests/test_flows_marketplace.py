"""M2 acceptance: marketplace-first deploy, custom-deploy fallback and the
topology wizard, end-to-end with FakeLLM vs the mock.

Same harness as ``tests/test_flows.py``: the REAL FastAPI stack over ASGI,
scripted answers through ``POST /api/answer``, assertions against the frozen
SSE contract. What these tests pin down (the M2 doctrine):

- a known-app request searches the marketplace FIRST and presents the
  variants (All-in-One / Cluster / Cross-Region) as option chips;
- the package's OWN install questions are asked ONE BY ONE, every question
  showing its default, never build-from-scratch questions;
- "Use defaults for everything" answers this and every remaining question -
  but a REQUIRED question with no default (cross-region ``regions``) is
  still asked, because missing information is a question, never an error;
- the recap shows ONLY the diffs from defaults;
- what the marketplace lacks falls through to ``custom_deploy`` -
  question-first, every question with a default;
- ``topology_set`` asks node group / count / cloudlets with defaults.
"""

from __future__ import annotations

import time

import mcp.tools as mcp_tools
from tests.helpers import TRANSITION, run
from tests.test_deploy_any import _zip_fetcher
from tests.test_flows import (
    FINISH,
    FakeLLM,
    FakeVerifier,
    _args,
    assert_contract,
    assert_discovery_clean,
    cards,
    drive_chat,
    llm_flow,
    make_agent,
    make_env,
    scenario_headers,
    texts,
    tool_calls,
)

USE_ALL = "Use defaults for everything"


def make_env_nodes(state, name: str, nodes: list) -> str:
    """Create an environment with an explicit topology and let it settle."""
    code, payload = state.signin(state.config.login, state.config.password)
    assert code == 0, payload
    token = payload["session"]
    code, payload = state.createenvironment(token, {"shortdomain": name},
                                            nodes)
    assert code == 0, payload
    time.sleep(TRANSITION + 0.02)
    state.advance_all()
    return token


def ask_questions(events) -> list:
    return [payload for name, payload in events if name == "ask_user"]


# --- flow: marketplace_deploy ------------------------------------------------

def test_marketplace_deploy_variant_chips_and_diff_recap(app, state):
    """'create wordpress' -> marketplace FIRST -> variant chips -> the
    package's own questions with defaults -> diff-only recap -> install."""
    token = make_env(state, "existing-1")
    llm = FakeLLM(llm_flow("marketplace_deploy", {"query": "wordpress"}),
                  FINISH)
    verifier = FakeVerifier()
    agent_app = make_agent(app, llm=llm, verifier=verifier)

    events = run(drive_chat(
        agent_app, "conv-mp1", "создай wordpress",
        [{"kind": "ask", "answer": "WordPress Standalone Kit (All-in-One)"},
         {"kind": "ask", "answer": "wordpress (default)"},
         {"kind": "ask", "answer": "PHP 8.4"},
         {"kind": "ask", "answer": USE_ALL},
         {"kind": "confirm", "approved": True}],
        scenario_headers(token)))
    assert_contract(events)
    assert_discovery_clean(events)

    # the marketplace was searched BEFORE anything was asked
    names = [p["name"] for name, p in events if name == "tool_call"]
    first_ask = next(i for i, (name, _) in enumerate(events)
                     if name == "ask_user")
    search_at = next(i for i, (name, p) in enumerate(events)
                     if name == "tool_call" and p["name"] == "marketplace_search")
    assert search_at < first_ask, "marketplace must be searched first"

    # variants presented as option chips (All-in-One / Cluster / Cross-Region)
    asks = ask_questions(events)
    assert len(asks) == 4
    variant_options = " ".join(asks[0]["options"])
    assert "(All-in-One)" in variant_options
    assert "(Cluster)" in variant_options
    assert "(Cross-Region)" in variant_options

    # every settings question shows its default and offers the fast path
    for ask in asks[1:]:
        assert "(default:" in ask["question"], ask["question"]
        assert USE_ALL in ask["options"], ask["options"]

    # never build-from-scratch questions for a marketplace package
    for ask in asks:
        lowered = ask["question"].lower()
        for build_word in ("stack", "cloudlet", "database with it"):
            assert build_word not in lowered, ask["question"]

    # recap: identity + ONLY the diff from defaults
    confirms = [p for name, p in events if name == "confirm_action"]
    assert len(confirms) == 1
    summary = confirms[0]["summary"]
    assert "WordPress Standalone Kit" in summary
    assert "(All-in-One)" in summary
    assert "**wordpress**" in summary
    assert "PHP 8.4" in summary and "PHP 8.5" in summary
    assert "Changes from the package defaults" in summary
    assert "Everything else stays at the package defaults" in summary
    assert "WooCommerce" not in summary, "only diffs belong in the recap"
    assert "Multisite" not in summary, "only diffs belong in the recap"

    # install step: the chosen setting only; other defaults filled invisibly.
    # (the stream masks scalar settings values by contract - the real values
    # are asserted on the platform state below)
    install = tool_calls(events, "marketplace_install")[0]
    install_args = _args(install)
    assert install_args["app"] == "wordpress"
    assert install_args["env_name"] == "wordpress"
    assert set(install_args["settings"]) == {"php_engine"}
    for expected in ("marketplace_search", "marketplace_details",
                     "marketplace_install", "marketplace_installed",
                     "env_info"):
        assert expected in names, f"missing step [{expected}]: {names}"
    assert names.index("marketplace_install") < names.index(
        "marketplace_installed")

    # result card + follow-ups
    success = cards(events, "success")
    assert success and "wordpress" in success[0]["body_md"]
    assert "1 changed from defaults" in success[0]["body_md"]
    assert any(a["action"] == "open_url" for a in success[0]["actions"])
    assert "Want more?" in texts(events)
    assert events[-1][0] == "done"

    # the platform really changed, defaults included
    env = state.envs["wordpress"]
    record = env.installations[0]
    assert record["app_id"] == "wordpress"
    assert record["settings"]["php_engine"] == "php8.4"
    assert record["settings"]["ls-addon"] is True      # default filled
    assert record["settings"]["woocommerce"] is False  # default filled


def test_marketplace_deploy_use_defaults_fast_path(app, state):
    """The 'Use defaults for everything' chip answers this and every
    remaining question; the recap says all defaults."""
    token = make_env(state, "existing-1")
    llm = FakeLLM(llm_flow("marketplace_deploy",
                           {"query": "wordpress-cluster"}),
                  FINISH)
    agent_app = make_agent(app, llm=llm, verifier=FakeVerifier())

    events = run(drive_chat(
        agent_app, "conv-mp2", "поставь wordpress кластер",
        [{"kind": "ask", "answer": "WordPress Cluster Kit v2 (Cluster)"},
         {"kind": "ask", "answer": USE_ALL},
         {"kind": "confirm", "approved": True}],
        scenario_headers(token)))
    assert_contract(events)
    assert_discovery_clean(events)

    asks = ask_questions(events)
    assert len(asks) == 2, "fast path must skip the remaining questions"
    summary = [p for name, p in events if name == "confirm_action"][0]["summary"]
    assert "All install settings stay at the package defaults" in summary

    install = tool_calls(events, "marketplace_install")[0]
    args = _args(install)
    assert args["app"] == "wordpress-cluster"
    # the envname question is answered by the flow, invisibly
    assert set(args["settings"]) == {"envName"}
    assert events[-1][0] == "done"

    env = state.envs[args["env_name"]]
    assert env.installations[0]["app_id"] == "wordpress-cluster"
    assert env.installations[0]["settings"]["envName"] == args["env_name"]


def test_marketplace_deploy_cross_region_replication_and_regions(app, state):
    """Cross-Region package: replication-type chips, then the showIf
    ``regions`` question with its OWN min/max validation and a bounded
    re-ask (never an error)."""
    token = make_env(state, "existing-1")
    llm = FakeLLM(
        llm_flow("marketplace_deploy",
                 {"query": "wordpress",
                  "app": "multi-region wordpress cluster v1 (alpha)"}),
        FINISH)
    agent_app = make_agent(app, llm=llm, verifier=FakeVerifier())

    events = run(drive_chat(
        agent_app, "conv-mp3", "нужен кросс-регион wordpress",
        [{"kind": "ask", "answer": "multi-region (default)"},
         {"kind": "ask", "answer": "Galera Synchronous Replication"},
         {"kind": "ask", "answer": "eu, us"},          # min 3 -> re-ask
         {"kind": "ask", "answer": "eu, us, ap"},
         {"kind": "ask", "answer": USE_ALL},           # scaling strategy
         {"kind": "confirm", "approved": True}],
        scenario_headers(token)))
    assert_contract(events)
    assert_discovery_clean(events)

    asks = ask_questions(events)
    assert len(asks) == 5
    assert "Database Topology" in asks[1]["question"]
    assert "(default: Primary Replication with Extra Replicas)" in \
        asks[1]["question"]
    assert "Galera Synchronous Replication" in asks[1]["options"]
    # the invalid regions answer re-ASKS with the hint as the question
    assert "Regions" in asks[2]["question"]
    assert asks[3]["question"] == "Please choose at least 3 value(s)."

    summary = [p for name, p in events if name == "confirm_action"][0]["summary"]
    assert "Galera Synchronous Replication" in summary  # captions, not raw values
    assert "Regions" in summary and "eu, us, ap" in summary
    assert "Primary Replication with Extra Replicas" in summary  # the default

    install = tool_calls(events, "marketplace_install")[0]
    settings = _args(install)["settings"]
    assert set(settings) == {"db_async_topology", "regions", "envName"}
    assert settings["regions"] == ["eu", "us", "ap"]  # lists are not masked
    assert events[-1][0] == "done"
    record = state.envs["multi-region"].installations[0]
    assert record["settings"]["db_async_topology"] == "sync"
    assert record["settings"]["envName"] == "multi-region"


def test_marketplace_deploy_use_defaults_still_asks_required_regions(
        app, state):
    """REGRESSION: 'Use defaults for everything' must not skip a REQUIRED
    question with no default (cross-region ``regions``) - the install
    validator would refuse it, and missing information is a question, not
    an error."""
    token = make_env(state, "existing-1")
    llm = FakeLLM(
        llm_flow("marketplace_deploy",
                 {"query": "wordpress",
                  "app": "multi-region wordpress cluster v1 (alpha)"}),
        FINISH)
    agent_app = make_agent(app, llm=llm, verifier=FakeVerifier())

    events = run(drive_chat(
        agent_app, "conv-mp4", "кросс-регион wordpress",
        [{"kind": "ask", "answer": USE_ALL},            # env name
         {"kind": "ask", "answer": "eu, us"},           # regions: no default
         {"kind": "confirm", "approved": True}],
        scenario_headers(token)))
    assert_contract(events)
    assert_discovery_clean(events)

    asks = ask_questions(events)
    assert len(asks) == 2
    assert "Regions" in asks[1]["question"]
    assert asks[1]["options"] == [], "a no-default question has no default chip"

    summary = [p for name, p in events if name == "confirm_action"][0]["summary"]
    assert "Regions" in summary
    assert "Database Topology" not in summary, "only diffs belong in the recap"
    assert "Scaling Strategy" not in summary, "only diffs belong in the recap"

    install = tool_calls(events, "marketplace_install")[0]
    settings = _args(install)["settings"]
    assert set(settings) == {"regions", "envName"}
    assert settings["regions"] == ["eu", "us"]

    # the skipped questions were filled from the manifest defaults
    record = state.envs["multi-region"].installations[0]
    assert record["settings"]["db_async_topology"] == "async"
    assert record["settings"]["loadGrowth"] == "slow"
    assert record["settings"]["waf"] is True
    assert events[-1][0] == "done"


def test_marketplace_deploy_unknown_app_falls_back_to_custom_deploy(
        app, state, monkeypatch):
    """What the marketplace lacks is deployed by the agent itself - still
    question-first, with defaults (the user's verbatim requirement)."""
    monkeypatch.setattr(mcp_tools, "http_fetch", _zip_fetcher("node", []))
    token = make_env(state, "existing-1")
    llm = FakeLLM(llm_flow("marketplace_deploy", {"query": "ghost-app"}),
                  FINISH)
    verifier = FakeVerifier()
    agent_app = make_agent(app, llm=llm, verifier=verifier)

    events = run(drive_chat(
        agent_app, "conv-mp5", "разверни ghost-app",
        [{"kind": "ask", "answer": "Deploy it myself from source"},
         {"kind": "ask", "answer": USE_ALL},      # source -> Git (default)
         {"kind": "ask",
          "answer": "https://github.com/acme/ghost-app"},
         {"kind": "confirm", "approved": True}],
        scenario_headers(token)))
    assert_contract(events)
    assert_discovery_clean(events)

    asks = ask_questions(events)
    assert "no marketplace package" in asks[0]["question"]
    assert "ghost-app" in asks[0]["question"]
    assert "Deploy it myself from source" in asks[0]["options"]
    assert "What is the Git repository URL?" == asks[2]["question"]
    assert "deploy it myself" in texts(events).lower()

    # the fallback asks with defaults (URL aside - it has none)
    assert "(default:" in asks[1]["question"]
    names = [p["name"] for name, p in events if name == "tool_call"]
    assert names[0] == "marketplace_search"
    assert "marketplace_install" not in names
    for expected in ("env_create", "deploy_vcs", "ssl_letsencrypt",
                     "app_healthcheck"):
        assert expected in names, f"missing step [{expected}]: {names}"

    create = _args(tool_calls(events, "env_create")[0])
    assert create == {"env_name": "ghost-app", "stack": "nodejs:20",
                      "cloudlets": 8}
    deploy = _args(tool_calls(events, "deploy_vcs")[0])
    assert deploy["git_url"] == "https://github.com/acme/ghost-app"
    assert deploy["env_name"] == "ghost-app"

    assert verifier.calls == ["https://ghost-app.mock.jelastic.local/"]
    success = cards(events, "success")
    assert success and "ghost-app" in success[0]["body_md"]
    assert cards(events, "security"), "every deploy ends with a security review"
    assert events[-1][0] == "done"
    assert "ghost-app" in state.envs


def test_marketplace_deploy_cancel_changes_nothing(app, state):
    token = make_env(state, "existing-1")
    llm = FakeLLM(llm_flow("marketplace_deploy",
                           {"query": "wordpress-cluster"}),
                  FINISH)
    agent_app = make_agent(app, llm=llm, verifier=FakeVerifier())

    events = run(drive_chat(
        agent_app, "conv-mp6", "поставь wordpress кластер",
        [{"kind": "ask", "answer": "WordPress Cluster Kit v2 (Cluster)"},
         {"kind": "ask", "answer": USE_ALL},
         {"kind": "confirm", "approved": False}],
        scenario_headers(token)))
    assert_contract(events)

    assert "marketplace_install" not in [p["name"] for name, p in events
                                         if name == "tool_call"]
    assert "wordpress" not in state.envs
    assert "changed nothing" in texts(events)
    assert events[-1][0] == "done"


# --- flow: custom_deploy ----------------------------------------------------

def test_custom_deploy_archive_with_diffs(app, state, monkeypatch):
    """Custom fallback wizard: every question WITH a default, recap shows
    only the diffs, confirm, then the tiered deploy."""
    monkeypatch.setattr(mcp_tools, "http_fetch", _zip_fetcher("python", []))
    token = make_env(state, "existing-1")
    llm = FakeLLM(llm_flow("custom_deploy", {
        "source": "archive", "url": "https://example.com/app.tar.gz"}),
        FINISH)
    verifier = FakeVerifier()
    agent_app = make_agent(app, llm=llm, verifier=verifier)

    events = run(drive_chat(
        agent_app, "conv-cd1", "задеплой мой архив",
        [{"kind": "ask", "answer": "python:3.12"},        # detected first
         {"kind": "ask", "answer": "app (default)"},      # env name
         {"kind": "ask", "answer": "Dev - 4 cloudlets"},  # size
         {"kind": "ask", "answer": "PostgreSQL 16"},      # database
         {"kind": "ask", "answer": "No, skip SSL"},       # SSL
         {"kind": "ask", "answer": USE_ALL},              # domain
         {"kind": "confirm", "approved": True},
         {"kind": "card", "action": "custom", "payload": {}}],
        scenario_headers(token)))
    assert_contract(events)
    assert_discovery_clean(events)

    # every question shows its default; the detected stack is proposed first
    asks = ask_questions(events)
    assert len(asks) == 6
    for ask in asks:
        assert "(default:" in ask["question"], ask["question"]
        assert USE_ALL in ask["options"], ask["options"]
    assert "detected from" in asks[0]["question"]
    assert "Which application stack?" in asks[0]["question"]

    summary = [p for name, p in events if name == "confirm_action"][0]["summary"]
    assert "**4 cloudlets**" in summary
    assert "postgres:16" in summary
    assert "SSL: **off**" in summary
    assert "Everything else stays at the defaults" in summary
    assert "- Domain:" not in summary, "only diffs belong in the recap"

    create = _args(tool_calls(events, "env_create")[0])
    assert create == {"env_name": "app", "stack": "python:3.12",
                      "cloudlets": 4, "db": "postgres:16"}
    deploy = _args(tool_calls(events, "deploy_archive")[0])
    assert deploy["url"] == "https://example.com/app.tar.gz"
    assert verifier.calls == ["http://app.mock.jelastic.local/"]

    # SSL was skipped on purpose -> the security review must say so
    security = cards(events, "security")
    assert security and "No SSL certificate" in security[0]["body_md"]
    assert events[-1][0] == "done"
    assert "app" in state.envs
    db_nodes = [n for n in state.envs["app"].nodes if n.node_group == "db"]
    assert db_nodes and db_nodes[0].node_type == "postgres"


# --- flow: topology_set (B3) -------------------------------------------------

def test_topology_set_end_to_end(app, state):
    token = make_env_nodes(state, "web1", [
        {"nodeType": "cp", "nodeGroup": "cp",
         "fixedCloudlets": 1, "flexibleCloudlets": 7},
        {"nodeType": "mysql", "nodeGroup": "db",
         "fixedCloudlets": 1, "flexibleCloudlets": 3},
    ])
    llm = FakeLLM(llm_flow("topology_set", {"env_name": "web1"}), FINISH)
    agent_app = make_agent(app, llm=llm, verifier=FakeVerifier())

    events = run(drive_chat(
        agent_app, "conv-tp1", "добавь нод в базу",
        [{"kind": "ask", "answer": "db"},       # node group (cp is default)
         {"kind": "ask", "answer": "2"},        # count (1 is default)
         {"kind": "ask", "answer": "12"},       # cloudlets (4 is default)
         {"kind": "confirm", "approved": True}],
        scenario_headers(token)))
    assert_contract(events)
    assert_discovery_clean(events)

    asks = ask_questions(events)
    assert len(asks) == 3
    for ask in asks:
        assert "(default:" in ask["question"], ask["question"]
        assert USE_ALL in ask["options"], ask["options"]
    assert "Which node group" in asks[0]["question"]
    assert "How many nodes" in asks[1]["question"]
    assert "cloudlets" in asks[2]["question"]

    summary = [p for name, p in events if name == "confirm_action"][0]["summary"]
    assert "Node group **db**: 1 -> 2 nodes" in summary
    assert "**db**: 4 -> 12 cloudlets per node" in summary

    # full per-group specs: untouched groups keep their exact state
    change = _args(tool_calls(events, "topology_change")[0])
    assert change == {"env_name": "web1", "nodes": [
        {"nodeGroup": "cp", "count": 1},
        {"nodeGroup": "db", "count": 2,
         "fixedCloudlets": 1, "flexibleCloudlets": 11},
    ]}

    success = cards(events, "success")
    assert success and "Topology updated" in success[0]["title"]
    assert events[-1][0] == "done"

    env = state.envs["web1"]
    db_nodes = [n for n in env.nodes if n.node_group == "db"]
    assert len(db_nodes) == 2
    assert all(n.fixed_cloudlets + n.flexible_cloudlets == 12
               for n in db_nodes)
    cp_nodes = [n for n in env.nodes if n.node_group == "cp"]
    assert len(cp_nodes) == 1
    assert cp_nodes[0].fixed_cloudlets + cp_nodes[0].flexible_cloudlets == 8


def test_topology_set_no_changes_info_card(app, state):
    token = make_env(state, "solo")
    llm = FakeLLM(llm_flow("topology_set", {"env_name": "solo"}), FINISH)
    agent_app = make_agent(app, llm=llm, verifier=FakeVerifier())

    events = run(drive_chat(
        agent_app, "conv-tp2", "проверь топологию",
        [{"kind": "ask", "answer": USE_ALL}],     # count -> keep as is
        scenario_headers(token)))
    assert_contract(events)

    # nothing differs -> an info card, no confirmation, no mutation
    assert not [p for name, p in events if name == "confirm_action"]
    assert not [p for name, p in events if name == "tool_call"
                and p["name"] == "topology_change"]
    info = cards(events, "info")
    assert info and "Nothing to change" in info[0]["title"]
    assert "already matches" in info[0]["body_md"]
    assert events[-1][0] == "done"


def test_topology_set_bad_count_re_asks(app, state):
    token = make_env(state, "web2")
    llm = FakeLLM(llm_flow("topology_set", {"env_name": "web2"}), FINISH)
    agent_app = make_agent(app, llm=llm, verifier=FakeVerifier())

    events = run(drive_chat(
        agent_app, "conv-tp3", "больше нод",
        [{"kind": "ask", "answer": "many nodes please"},  # invalid -> re-ask
         {"kind": "ask", "answer": "3"},
         {"kind": "ask", "answer": USE_ALL},              # cloudlets as is
         {"kind": "confirm", "approved": True}],
        scenario_headers(token)))
    assert_contract(events)

    asks = ask_questions(events)
    assert len(asks) == 3
    assert asks[1]["question"] == "Please type a number of nodes between 1 and 16."
    change = _args(tool_calls(events, "topology_change")[0])
    assert change == {"env_name": "web2", "nodes": [{"nodeGroup": "cp",
                                                    "count": 3}]}
    assert len(state.envs["web2"].nodes) == 3
    assert events[-1][0] == "done"


# --- prompts doctrine --------------------------------------------------------

def test_prompts_marketplace_first_doctrine():
    """The routing doctrine lives in the system prompt: marketplace FIRST
    for known apps, custom fallback question-first, missing info = a
    question with a default, never an error."""
    from agent.prompts import SYSTEM_PROMPT

    assert "MARKETPLACE COMES FIRST" in SYSTEM_PROMPT
    assert "marketplace_deploy" in SYSTEM_PROMPT
    assert "custom_deploy" in SYSTEM_PROMPT
    assert "topology_set" in SYSTEM_PROMPT
    assert "NEVER rebuild from scratch" in SYSTEM_PROMPT
    flat = " ".join(SYSTEM_PROMPT.lower().split())
    assert "every question shows its default" in flat
    assert "never an error" in flat
