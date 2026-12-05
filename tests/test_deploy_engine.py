"""User: "там же видно, что это springboot, этот тип middleware есть в
Jelastic V/AM. почему был выбран nginx? нужно deployment engine
усовершенствовать".

The platform's ``nodeType`` is a REAL template id (live ``gettemplates``:
tomcat, nginxphp-dockerized, nodejs, mysql, ...) - a made-up id (cp/java)
makes the platform fall back to its default nginx topology. The engine must
detect Spring Boot / WAR sources and pick the matching middleware template.
"""

from __future__ import annotations

import asyncio
from typing import cast

from agent import flows
from agent.context import FlowContext
from mcp.deploy_templates import detect_project, template_candidates
from mcp.tools import _stack_node
from tests.test_deploy_intel import RecordingCtx


# --- detection: springboot / servlet ----------------------------------------

def test_spring_boot_from_pom():
    result = detect_project({
        "pom.xml": "<project><dependencies><dependency>"
                   "<groupId>org.springframework.boot</groupId>"
                   "<artifactId>spring-boot-starter-web</artifactId>"
                   "</dependency></dependencies></project>"})
    assert result["framework"] == "springboot"


def test_spring_boot_from_annotations_and_config():
    result = detect_project({
        "src/main/java/App.java":
            "import org.springframework.boot.SpringApplication;"
            " @SpringBootApplication class App {}"})
    assert result["framework"] == "springboot"
    result = detect_project({
        "src/main/resources/application.yml":
            "spring:\n  application:\n    name: demo"})
    assert result["framework"] == "springboot"


def test_war_servlet_is_servlet_framework():
    result = detect_project({
        "src/main/java/S.java": "import javax.servlet.http.HttpServlet;"})
    assert result["framework"] == "servlet"


# --- middleware templates ----------------------------------------------------

def test_java_stacks_map_to_real_platform_templates():
    assert _stack_node("java:21", "cp", 4,
                       framework="springboot")["nodeType"] == "springboot"
    assert _stack_node("java:21", "cp", 4,
                       framework="servlet")["nodeType"] == "tomcat"
    # no framework hint: tomcat is the safe Java middleware (never 'java'/
    # 'cp' - those made the platform fall back to nginx)
    assert _stack_node("java:21", "cp", 4)["nodeType"] == "tomcat"


def test_other_stacks_map_to_real_templates():
    assert _stack_node("nodejs:20", "cp", 4)["nodeType"] == "nodejs"
    assert _stack_node("php:8.3", "cp", 4)["nodeType"] == "nginxphp-dockerized"
    assert _stack_node("mysql:8.0", "db", 4,
                       database=True)["nodeType"] == "mysql"
    assert _stack_node("mariadb:10.11", "db", 4,
                       database=True)["nodeType"] == "mariadb-dockerized"


def test_template_candidates_order():
    assert template_candidates("java:21", "springboot") == \
        ["springboot", "tomcat"]
    assert template_candidates("java:21") == ["tomcat", "javaengine", "java"]


# --- the flow passes the framework through ----------------------------------

SPRING_DETECTION = {
    "detected": [{"type": "java", "version": "21",
                  "evidence": "pom.xml (spring-boot-starter-web)"}],
    "suggested_stack": "java:21",
    "suggested_runtime_image": "eclipse-temurin:21",
    "suggested_port": 8080,
    "servlet": False,
    "framework": "springboot",
}


def test_deploy_flow_wires_framework_into_env_create(monkeypatch):
    ctx = RecordingCtx(
        tool_payloads={
            "project_inspect": SPRING_DETECTION,
            "envs_list": {"environments": []},
            "app_healthcheck": {"ok": True},
            "env_info": {"env": {"domain": "spring.eu1.paas.example",
                                 "statusName": "running"}},
        },
        params={"source": "https://github.com/acme/spring-demo.git",
                "env_name": "springdemo", "db": "", "cloudlets": 4,
                "ssl": None})

    async def fast_wait(c, *a, **k):
        return True

    async def no_failure(*a, **k):
        raise AssertionError("no failure expected")

    monkeypatch.setattr(flows, "_async_wait_done", fast_wait)
    monkeypatch.setattr(flows, "handle_failure", no_failure)
    asyncio.run(flows.deploy_app(cast(FlowContext, ctx)))

    # env_create args must carry the detected middleware
    recorded = getattr(ctx, "recorded", [])
    assert recorded, "RecordingCtx must record tool calls"
    name, args = next((n, a) for n, a in recorded if n == "env_create")
    assert args.get("framework") == "springboot"
    assert args.get("stack") == "java:21"


# --- native middleware manifest: build + deploy (user: "still 503") ---------

def test_native_manifest_builds_and_deploys_war_to_tomcat():
    import yaml
    from mcp.deploy_templates import (build_native_manifest,
                                      embedded_scripts)
    text = build_native_manifest(
        name="testwarjavaapp", node_type="tomcat", language="java",
        source={"git_url": "https://github.com/acme/spring-demo.git"},
        port=8080, cloudlets=8, framework="servlet")
    manifest = yaml.safe_load(text)
    assert manifest["nodes"]["cp"]["nodeType"] == "tomcat"
    scripts = "\n".join(embedded_scripts(text))
    assert "mvn" in scripts              # the app is BUILT in the node
    assert "webapps/ROOT.war" in scripts  # ...and deployed to Tomcat


def test_native_manifest_runs_spring_boot_jar():
    import yaml
    from mcp.deploy_templates import (build_native_manifest,
                                      embedded_scripts)
    text = build_native_manifest(
        name="springapp", node_type="springboot", language="java",
        source={"git_url": "https://github.com/acme/sb.git"},
        framework="springboot")
    manifest = yaml.safe_load(text)
    assert manifest["nodes"]["cp"]["nodeType"] == "springboot"
    scripts = "\n".join(embedded_scripts(text))
    assert "mvn" in scripts and "java -jar" in scripts
