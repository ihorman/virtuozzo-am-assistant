"""Shared test helpers (importable as ``tests.helpers``)."""

from __future__ import annotations

import time

from mock.codes import STATUS_CODES

#: mock async transitions complete this fast in tests
TRANSITION = 0.05


def run(coro):
    """Run an async scenario from a sync test (no pytest-asyncio needed)."""
    import asyncio

    return asyncio.run(coro)


# --- wave 2 tool-class tests: execute_tool against the in-process mock -------

def make_token(state) -> str:
    """Sign in on the mock and return a live session token."""
    code, payload = state.signin(state.config.login, state.config.password)
    assert code == 0, payload
    return payload["session"]


def make_env(state, name: str = "w2-env") -> str:
    """Create + settle an environment in the mock; returns the session
    token (createenvironment needs one anyway)."""
    token = make_token(state)
    code, payload = state.createenvironment(token, {"shortdomain": name},
                                            None)
    assert code == 0, payload
    time.sleep(TRANSITION + 0.02)
    state.advance_all()
    return token


def loose_policy(**kwargs):
    """SecurityPolicy without rate limits (per-test budget noise)."""
    from mcp.security import SecurityPolicy

    kwargs.setdefault("calls_per_min", 10 ** 6)
    kwargs.setdefault("mutations_per_hour", 10 ** 6)
    return SecurityPolicy(**kwargs)


def call_tool(app, token: str, name: str, args: dict):
    """execute_tool against the mock app; returns (payload, is_error)."""
    import httpx

    from mcp.tools import AuthConfig, execute_tool

    auth = AuthConfig(host="https://mock.local", session=token)
    return run(execute_tool(name, args, auth,
                            transport=httpx.ASGITransport(app=app),
                            poll_interval=0.01, policy=loose_policy()))


def signin_raw(raw, state) -> str:
    """Sign in over REST and return the session token."""
    response = raw.post("/1.0/users/authentication/rest/signin",
                        data={"login": state.config.login,
                              "password": state.config.password})
    body = response.json()
    assert body["result"] == 0, body
    return body["session"]


def wait_status_raw(raw, session, env_name, target, timeout=5.0):
    """Poll getenvinfo until the env reaches the ``target`` status name.

    Live shape: the platform returns a numeric ``status`` and NO statusName,
    with env/nodes/nodeGroups flat at the top level. Returns the env dict
    with ``nodes``/``nodeGroups`` merged in.
    """
    want = STATUS_CODES[target]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = raw.get("/1.0/environment/control/rest/getenvinfo",
                       params={"session": session, "envName": env_name}).json()
        info = body.get("info") or body
        env = dict(info.get("env") or {})
        if env.get("status") == want:
            env["nodes"] = info.get("nodes") or env.get("nodes") or []
            env["nodeGroups"] = (info.get("nodeGroups")
                                 or env.get("nodeGroups") or [])
            return env
        time.sleep(TRANSITION / 2)
    raise AssertionError(f"[{env_name}] never reached status [{target}]")
