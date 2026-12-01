"""Wave 2 tool class: custom SSL certificates (D4).

ssl_cert_list / ssl_cert_set (addsslcert + bindsslcert) / ssl_cert_remove
(unbindsslcert). PEM material is forwarded once and NEVER echoed back.
"""

from __future__ import annotations

import json

from tests.helpers import call_tool, make_env

PEM_CERT = ("-----BEGIN CERTIFICATE-----\n"
            "MIIFakeCertBodyNotEchoed\n"
            "-----END CERTIFICATE-----\n")
PEM_KEY = ("-----BEGIN PRIVATE KEY-----\n"
           "MIIFakeKeyBodyNotEchoed\n"
           "-----END PRIVATE KEY-----\n")
PEM_CHAIN = ("-----BEGIN CERTIFICATE-----\n"
             "MIIFakeChainBodyNotEchoed\n"
             "-----END CERTIFICATE-----\n")


def _ready_env(state, name="w2-ssl"):
    token = make_env(state, name)
    code, _ = state.bindextdomain(token, name, "app.example.com")
    assert code == 0
    return token


def test_ssl_cert_set_stores_and_binds(app, state):
    token = _ready_env(state)
    payload, is_error = call_tool(
        app, token, "ssl_cert_set",
        {"env_name": "w2-ssl", "ext_domain": "app.example.com",
         "cert": PEM_CERT, "key": PEM_KEY, "intermediate": PEM_CHAIN,
         "confirm": True})
    assert not is_error, payload
    assert payload["steps"] == ["addsslcert", "bindsslcert"]
    assert payload["has_intermediate"] is True
    env = state.envs["w2-ssl"]
    assert len(env.ssl_certs) == 1
    assert env.ssl["extDomain"] == "app.example.com"
    assert env.ssl["issuer"] == "custom"


def test_ssl_cert_set_never_echoes_pem(app, state):
    token = _ready_env(state)
    payload, is_error = call_tool(
        app, token, "ssl_cert_set",
        {"env_name": "w2-ssl", "ext_domain": "app.example.com",
         "cert": PEM_CERT, "key": PEM_KEY, "confirm": True})
    assert not is_error
    dumped = json.dumps(payload)
    assert "FakeCertBody" not in dumped
    assert "FakeKeyBody" not in dumped
    assert "BEGIN PRIVATE KEY" not in dumped


def test_ssl_cert_set_validates_pem_material(app, state):
    token = _ready_env(state)
    payload, is_error = call_tool(
        app, token, "ssl_cert_set",
        {"env_name": "w2-ssl", "ext_domain": "app.example.com",
         "cert": "not-a-pem", "key": PEM_KEY, "confirm": True})
    assert is_error
    assert payload["error"]["code"] == "invalid_parameter"
    assert "PEM certificate" in payload["error"]["message"]

    payload, is_error = call_tool(
        app, token, "ssl_cert_set",
        {"env_name": "w2-ssl", "ext_domain": "app.example.com",
         "cert": PEM_CERT, "key": "not-a-key", "confirm": True})
    assert is_error
    assert "private key" in payload["error"]["message"]
    assert state.envs["w2-ssl"].ssl_certs == []


def test_ssl_cert_set_requires_confirm(app, state):
    token = _ready_env(state)
    payload, is_error = call_tool(
        app, token, "ssl_cert_set",
        {"env_name": "w2-ssl", "ext_domain": "app.example.com",
         "cert": PEM_CERT, "key": PEM_KEY})
    assert is_error
    assert payload["error"]["code"] == "confirm_required"
    assert state.envs["w2-ssl"].ssl_certs == []


def test_ssl_cert_list_reports_certs_and_binding(app, state):
    token = _ready_env(state)
    call_tool(app, token, "ssl_cert_set",
              {"env_name": "w2-ssl", "ext_domain": "app.example.com",
               "cert": PEM_CERT, "key": PEM_KEY, "confirm": True})
    payload, is_error = call_tool(app, token, "ssl_cert_list",
                                  {"env_name": "w2-ssl"})
    assert not is_error
    assert payload["count"] == 1
    assert payload["certs"][0]["issuer"] == "custom"
    assert payload["ssl"]["extDomain"] == "app.example.com"


def test_ssl_cert_remove_unbinds(app, state):
    token = _ready_env(state)
    call_tool(app, token, "ssl_cert_set",
              {"env_name": "w2-ssl", "ext_domain": "app.example.com",
               "cert": PEM_CERT, "key": PEM_KEY, "confirm": True})
    payload, is_error = call_tool(
        app, token, "ssl_cert_remove",
        {"env_name": "w2-ssl", "ext_domain": "app.example.com",
         "confirm": True})
    assert not is_error
    assert payload["steps"] == ["unbindsslcert"]
    assert state.envs["w2-ssl"].ssl is None


def test_ssl_cert_remove_requires_confirm(app, state):
    token = _ready_env(state)
    call_tool(app, token, "ssl_cert_set",
              {"env_name": "w2-ssl", "ext_domain": "app.example.com",
               "cert": PEM_CERT, "key": PEM_KEY, "confirm": True})
    payload, is_error = call_tool(
        app, token, "ssl_cert_remove",
        {"env_name": "w2-ssl", "ext_domain": "app.example.com"})
    assert is_error
    assert payload["error"]["code"] == "confirm_required"
    assert state.envs["w2-ssl"].ssl is not None
