"""SSO session exchange (user: "токен должен браться с браузера, никаких
ручных вставок"): the web UI signs in through the platform's Keycloak realm
and trades the authorization code for a platform session - no pasted tokens."""

import httpx

from agent.main import create_app
from agent.config import Settings


class _LLM:
    async def aclose(self):
        return None


def _exchange_app():
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/openid-connect/token" in url:
            return httpx.Response(
                200, json={"access_token": "kc-access-1"})
        if "signinbytoken" in url:
            return httpx.Response(
                200, json={"result": 0, "session": "sess-from-sso"})
        return httpx.Response(404, json={"result": 1702})

    return create_app(
        Settings(llm_model="test-model", llm_api_key="test-key"),
        transport=httpx.MockTransport(handler),
        llm_factory=lambda: _LLM())


def test_sso_code_becomes_platform_session():
    from fastapi.testclient import TestClient

    client = TestClient(_exchange_app())
    response = client.post("/api/session/exchange", json={
        "code": "auth-code-1",
        "code_verifier": "verifier-1",
        "redirect_uri": "https://office.bannoe.it/am-assistant/ui/",
        "host": "https://app.vhc.virtuozzo.com",
    })
    assert response.status_code == 200
    body = response.json()
    assert body["session"] == "sess-from-sso"
    assert body["host"] == "https://app.vhc.virtuozzo.com"


def test_sso_bad_code_is_a_clear_401():
    from fastapi.testclient import TestClient

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"})

    app = create_app(
        Settings(llm_model="test-model", llm_api_key="test-key"),
        transport=httpx.MockTransport(handler),
        llm_factory=lambda: _LLM())
    client = TestClient(app)
    response = client.post("/api/session/exchange", json={
        "code": "expired", "code_verifier": "v",
        "redirect_uri": "https://office.bannoe.it/am-assistant/ui/"})
    assert response.status_code == 401
    assert response.json()["code"] == "sso_exchange_failed"


def test_sso_requires_code_fields():
    from fastapi.testclient import TestClient

    client = TestClient(_exchange_app())
    response = client.post("/api/session/exchange", json={})
    assert response.status_code == 400
