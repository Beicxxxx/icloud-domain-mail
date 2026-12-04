"""Remote mode: OAuth sign-in, tool filtering and token rules, without a mail server."""

from __future__ import annotations

import base64
import hashlib
import importlib
import json
import secrets
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from icloud_domain_mail import server
from icloud_domain_mail.config import ConfigError, load_settings
from icloud_domain_mail.remote import REMOTE_TOOLS, OwnerOAuthProvider, RemoteSettings

PUBLIC = "https://mail-mcp.example.com"
PASS = "correct horse battery staple 42"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"


@pytest.fixture
def app_env(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'login = "a@icloud.com"\nstate_dir = "{tmp_path.as_posix()}"\n[remote]\npublic_url = "{PUBLIC}"\n'
        'passphrase_command = "unused"\n',
        encoding="utf-8",
    )
    settings = load_settings(cfg)
    current = {"value": PASS}
    rs = RemoteSettings(public_url=PUBLIC, passphrase_command="unused", state_dir=tmp_path)
    provider = OwnerOAuthProvider(rs, passphrase=lambda: current["value"])
    from icloud_domain_mail.remote_server import build_app

    app = build_app(cfg, settings, provider)
    with TestClient(app, base_url=PUBLIC) as client:
        yield client, provider, current, tmp_path
    importlib.reload(server)  # restore the full tool set for other tests


def _pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _register(client, redirect=REDIRECT):
    return client.post(
        "/register",
        json={
            "redirect_uris": [redirect],
            "client_name": "Claude",
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )


def _sign_in(client, passphrase=PASS):
    reg = _register(client).json()
    verifier, challenge = _pkce()
    r = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": reg["client_id"],
            "redirect_uri": REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "st1",
            "scope": "mail",
            "resource": f"{PUBLIC}/mcp",
        },
        follow_redirects=False,
    )
    assert r.status_code in (302, 307), r.text
    login_url = r.headers["location"]
    assert login_url.startswith(f"{PUBLIC}/login?req=")
    req = parse_qs(urlparse(login_url).query)["req"][0]
    r = client.post("/login", data={"req": req, "passphrase": passphrase}, follow_redirects=False)
    return reg, verifier, r


def _token(client, reg, verifier, login_response):
    q = parse_qs(urlparse(login_response.headers["location"]).query)
    assert q["state"] == ["st1"]
    r = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": q["code"][0],
            "redirect_uri": REDIRECT,
            "client_id": reg["client_id"],
            "code_verifier": verifier,
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def _mcp(client, token, method, params=None, session=None):
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if session:
        headers["mcp-session-id"] = session
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post("/mcp", headers=headers, content=json.dumps(body))


def _rpc_result(resp):
    text = resp.text
    if "data:" in text:
        text = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")][-1]
    return json.loads(text)


def test_mcp_requires_token(app_env):
    client, *_ = app_env
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 401
    assert "resource_metadata" in r.headers.get("www-authenticate", "")
    meta = client.get("/.well-known/oauth-protected-resource/mcp")
    assert meta.status_code == 200


def test_full_sign_in_and_only_read_draft_tools(app_env):
    client, *_ = app_env
    reg, verifier, login = _sign_in(client)
    assert login.status_code == 302 and login.headers["location"].startswith(REDIRECT)
    tok = _token(client, reg, verifier, login)
    init = _mcp(
        client,
        tok["access_token"],
        "initialize",
        {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
    )
    assert init.status_code == 200, init.text
    session = init.headers.get("mcp-session-id")
    tools = _rpc_result(_mcp(client, tok["access_token"], "tools/list", session=session))
    names = {t["name"] for t in tools["result"]["tools"]}
    assert names == REMOTE_TOOLS


def test_wrong_passphrase_and_rate_limit(app_env):
    client, *_ = app_env
    for _ in range(5):
        _, _, r = _sign_in(client, passphrase="wrong" * 5)
        assert r.status_code == 401
    _, _, r = _sign_in(client)  # even the right one is blocked for this address now
    assert r.status_code == 429


def test_redirect_host_not_allowed(app_env):
    client, *_ = app_env
    r = _register(client, redirect="https://evil.example/cb")
    assert r.status_code == 400


def test_code_single_use_and_refresh_rotation(app_env):
    client, *_ = app_env
    reg, verifier, login = _sign_in(client)
    tok = _token(client, reg, verifier, login)
    q = parse_qs(urlparse(login.headers["location"]).query)
    again = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": q["code"][0],
            "redirect_uri": REDIRECT,
            "client_id": reg["client_id"],
            "code_verifier": verifier,
        },
    )
    assert again.status_code == 400
    r = client.post(
        "/token",
        data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": reg["client_id"]},
    )
    assert r.status_code == 200, r.text
    reuse = client.post(
        "/token",
        data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": reg["client_id"]},
    )
    assert reuse.status_code == 400


def test_passphrase_change_invalidates_tokens(app_env):
    client, provider, current, tmp_path = app_env
    reg, verifier, login = _sign_in(client)
    tok = _token(client, reg, verifier, login)
    current["value"] = "a completely new passphrase 2026"
    provider._pass_cache = None
    r = _mcp(client, tok["access_token"], "ping")
    assert r.status_code == 401
    stored = (tmp_path / "remote_auth.json").read_text()
    assert tok["access_token"] not in stored and tok["refresh_token"] not in stored


def test_remote_refuses_send_enabled(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        f'login = "a@icloud.com"\n[send]\nenabled = true\n[remote]\npublic_url = "{PUBLIC}"\n'
        'passphrase_command = "x"\n',
        encoding="utf-8",
    )
    from icloud_domain_mail.remote_server import build_app

    with pytest.raises(ConfigError):
        build_app(cfg, load_settings(cfg))
