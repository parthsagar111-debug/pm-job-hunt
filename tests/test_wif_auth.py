"""Keyless auth via Workload Identity Federation, and the API-key fallback.

Added 2026-12-21 after an expired Console key failed every run for two days. All
offline — requests.get/post are stubbed; no network, no real token.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core_eval_hosted as core

WIF_VARS = ("ANTHROPIC_FEDERATION_RULE_ID", "ANTHROPIC_ORGANIZATION_ID",
            "ANTHROPIC_WORKSPACE_ID", "ANTHROPIC_SERVICE_ACCOUNT_ID",
            "ANTHROPIC_IDENTITY_TOKEN", "ANTHROPIC_IDENTITY_TOKEN_FILE",
            "ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")


class _Resp:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = payload or {}
        self.text = str(payload)

    def json(self):
        return self._payload


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for v in WIF_VARS:
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(core, "_wif_token", {"value": "", "expires_at": 0.0})


@pytest.fixture
def federated(monkeypatch):
    """Federation configured as the workflows set it, with GitHub's OIDC endpoint."""
    monkeypatch.setenv("ANTHROPIC_FEDERATION_RULE_ID", "fdrl_rule")
    monkeypatch.setenv("ANTHROPIC_ORGANIZATION_ID", "org-uuid")
    monkeypatch.setenv("ANTHROPIC_WORKSPACE_ID", "wrkspc_ws")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://gh.example/oidc?x=1")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "gh-request-token")
    calls = {"gh": [], "exchange": []}
    jwts = iter(f"jwt-{i}" for i in range(100))

    def fake_get(url, params=None, headers=None, timeout=None):
        calls["gh"].append({"url": url, "params": params, "headers": headers})
        return _Resp(200, {"value": next(jwts)})

    def fake_post(url, json=None, timeout=None, **k):
        calls["exchange"].append(json)
        return _Resp(200, {"access_token": f"sk-ant-oat01-{len(calls['exchange'])}",
                           "token_type": "Bearer", "expires_in": 600})

    monkeypatch.setattr(core.requests, "get", fake_get)
    monkeypatch.setattr(core.requests, "post", fake_post)
    return calls


# ── which credential
def test_without_the_variables_the_api_key_is_used(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-key")
    assert core._auth_headers() == {"x-api-key": "sk-ant-key"}
    assert core.auth_mode() == "API key"


def test_empty_variables_count_as_unset(monkeypatch):
    """The workflows pass `vars.X`, which is "" until the variable exists."""
    monkeypatch.setenv("ANTHROPIC_FEDERATION_RULE_ID", "")
    monkeypatch.setenv("ANTHROPIC_ORGANIZATION_ID", "")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-key")
    assert core._auth_headers() == {"x-api-key": "sk-ant-key"}


def test_federation_wins_over_a_key_once_configured(federated, monkeypatch):
    """The expired key stays in the workflow env during the switch; it mustn't win."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-expired")
    assert core._auth_headers() == {"Authorization": "Bearer sk-ant-oat01-1"}
    assert core.auth_mode() == "workload identity federation"


# ── the exchange
def test_the_exchange_sends_the_jwt_bearer_grant(federated):
    core._auth_headers()
    body = federated["exchange"][0]
    assert body == {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": "jwt-0", "federation_rule_id": "fdrl_rule",
                    "organization_id": "org-uuid", "workspace_id": "wrkspc_ws"}


def test_github_is_asked_for_the_anthropic_audience(federated):
    core._auth_headers()
    gh = federated["gh"][0]
    assert gh["params"] == {"audience": "https://api.anthropic.com"}
    assert gh["headers"] == {"Authorization": "Bearer gh-request-token"}


def test_the_token_is_reused_until_near_expiry(federated, monkeypatch):
    now = [1_000.0]
    monkeypatch.setattr(core.time, "time", lambda: now[0])
    first = core._auth_headers()
    now[0] += 600 - core.WIF_REFRESH_MARGIN_S - 1
    assert core._auth_headers() == first
    assert len(federated["exchange"]) == 1
    now[0] += 2                                  # inside the refresh margin
    assert core._auth_headers() == {"Authorization": "Bearer sk-ant-oat01-2"}


def test_each_exchange_uses_a_fresh_github_jwt(federated, monkeypatch):
    """GitHub JWTs carry a jti and are single-use at Anthropic."""
    now = [1_000.0]
    monkeypatch.setattr(core.time, "time", lambda: now[0])
    core._auth_headers()
    now[0] += 10_000
    core._auth_headers()
    assert [b["assertion"] for b in federated["exchange"]] == ["jwt-0", "jwt-1"]


def test_a_refused_exchange_points_at_the_console_history(federated, monkeypatch):
    monkeypatch.setattr(core.requests, "post", lambda *a, **k: _Resp(
        401, {"error": {"type": "authentication_error", "message": "Authentication failed"}}))
    with pytest.raises(core.ClaudeAPIError) as e:
        core._auth_headers()
    assert "401" in str(e.value) and "authentication history" in str(e.value)


def test_missing_id_token_permission_is_named(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_FEDERATION_RULE_ID", "fdrl_rule")
    monkeypatch.setenv("ANTHROPIC_ORGANIZATION_ID", "org-uuid")
    with pytest.raises(core.ClaudeAPIError, match="id-token: write"):
        core._auth_headers()


def test_a_token_file_is_read_when_given(monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_FEDERATION_RULE_ID", "fdrl_rule")
    monkeypatch.setenv("ANTHROPIC_ORGANIZATION_ID", "org-uuid")
    f = tmp_path / "jwt"
    f.write_text("file-jwt\n")
    monkeypatch.setenv("ANTHROPIC_IDENTITY_TOKEN_FILE", str(f))
    sent = {}
    monkeypatch.setattr(core.requests, "post", lambda url, json=None, **k: (
        sent.update(json), _Resp(200, {"access_token": "t", "expires_in": 600}))[1])
    core._auth_headers()
    assert sent["assertion"] == "file-jwt"
    assert "workspace_id" not in sent


# ── the Messages calls carry it
def test_preflight_sends_the_bearer_token_not_a_key(federated, monkeypatch):
    seen = {}

    def post(url, json=None, headers=None, timeout=None, **k):
        if url == core.WIF_TOKEN_URL:
            return _Resp(200, {"access_token": "sk-ant-oat01-x", "expires_in": 600})
        seen.update(headers)
        return _Resp(200, {"content": []})

    monkeypatch.setattr(core.requests, "post", post)
    core.preflight_api_check()
    assert seen["Authorization"] == "Bearer sk-ant-oat01-x"
    assert "x-api-key" not in seen


def test_a_preflight_failure_says_which_auth_was_used(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-key")
    monkeypatch.setattr(core.requests, "post", lambda *a, **k: _Resp(
        401, {"error": {"type": "authentication_error", "message": "invalid x-api-key"}}))
    with pytest.raises(core.ClaudeAPIError, match=r"\(API key\)"):
        core.preflight_api_check()
