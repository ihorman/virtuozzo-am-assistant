"""User: "зачем ты спрашиваешь про рантайм, если ты можешь сам в сорсе
посмотреть и выбрать за пользователя, разница только будет, если это java,
то возможно надо дать выбор app сервера, для сервлета, но явно PHP там
предлагать не нужно".

1. detection falls back to source-file extensions (.java/.py/...) when there
   are no manifests - a bare HelloWorld.java must be recognized as Java;
2. the ONLY runtime question is the application-server choice for Java
   servlets - never a grab-bag of unrelated languages.
"""

from __future__ import annotations

import asyncio
from typing import cast

from agent import flows
from agent.context import FlowContext
from mcp.deploy_templates import detect_project
from tests.test_deploy_intel import RecordingCtx, _outcome


# --- source-file detection ---------------------------------------------------

def test_bare_java_file_is_detected_as_java():
    result = detect_project(
        {"HelloWorld.java": "public class HelloWorld { }"})
    assert result["detected"][0]["type"] == "java"
    assert "HelloWorld.java" in result["detected"][0]["evidence"]
    assert result["suggested_stack"] == "java:21"
    assert result["servlet"] is False


def test_python_php_js_sources_are_detected_without_manifests():
    assert detect_project({"app.py": "print(1)"})["detected"][0]["type"] \
        == "python"
    assert detect_project({"index.php": "<?php"})["detected"][0]["type"] \
        == "php"
    assert detect_project({"server.js": "console.log(1)"})["detected"][0] \
        ["type"] == "node"


def test_servlet_marker_flags_an_app_server_is_needed():
    result = detect_project({
        "HelloServlet.java":
            "import javax.servlet.http.HttpServlet; class HelloServlet {}"})
    assert result["detected"][0]["type"] == "java"
    assert result["servlet"] is True


def test_unrecognizable_source_still_returns_no_detection():
    result = detect_project({"notes.txt": "hello"})
    assert result["detected"] == []
    assert result["servlet"] is False


# --- the wizard: java servlet asks app server, everything else asks nothing --

class _Ctx(RecordingCtx):
    pass


def _run_deploy(ctx, monkeypatch, detection):
    ctx.tool_payloads.setdefault("project_inspect", detection)
    ctx.tool_payloads.setdefault(
        "envs_list", {"environments": [{"envName": "web1"}]})
    ctx.tool_payloads.setdefault("app_healthcheck", {"ok": True})
    ctx.tool_payloads.setdefault(
        "env_info", {"env": {"domain": "web1.eu1.paas.example",
                             "statusName": "running"}})

    async def fast_wait(c, *a, **k):
        return True

    async def no_failure(*a, **k):
        raise AssertionError("no failure expected")

    monkeypatch.setattr(flows, "_async_wait_done", fast_wait)
    monkeypatch.setattr(flows, "handle_failure", no_failure)
    asyncio.run(flows.deploy_app(cast(FlowContext, ctx)))


PLAIN_JAVA = {
    "detected": [{"type": "java", "version": None,
                  "evidence": "HelloWorld.java (source file)"}],
    "suggested_stack": "java:21",
    "suggested_runtime_image": "eclipse-temurin:21",
    "suggested_port": 8080,
    "servlet": False,
}

SERVLET_JAVA = {
    "detected": [{"type": "java", "version": None,
                  "evidence": "HelloServlet.java (source file)"}],
    "suggested_stack": "java:21",
    "suggested_runtime_image": "eclipse-temurin:21",
    "suggested_port": 8080,
    "servlet": True,
}


def test_plain_java_is_deployed_without_any_runtime_question(monkeypatch):
    ctx = _Ctx(params={"source": "https://github.com/jarirajari/helloworld",
                       "env_name": "javatestenv", "db": "", "cloudlets": 4,
                       "ssl": None})
    _run_deploy(ctx, monkeypatch, PLAIN_JAVA)
    assert not any("runtime" in q.lower() or "stack" in q.lower()
                   for q in ctx.questions), ctx.questions
    assert any("Java" in s for s in ctx.said), ctx.said


def test_java_servlet_asks_app_server_never_php(monkeypatch):
    ctx = _Ctx(answers=["Tomcat 10 (default)"],
               params={"source": "https://github.com/acme/servlet-demo.git",
                       "env_name": "srv1", "db": "", "cloudlets": 4,
                       "ssl": None})
    _run_deploy(ctx, monkeypatch, SERVLET_JAVA)
    server_qs = [q for q in ctx.questions if "application server" in q.lower()]
    assert server_qs, ctx.questions
    for q in ctx.questions:
        assert "php" not in q.lower(), q
    # the recap carries the chosen application server image
    assert ctx.confirms and "tomcat:10-jdk21" in ctx.confirms[0]
