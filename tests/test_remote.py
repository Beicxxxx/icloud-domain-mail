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


def test_full_sign_in_lists_every_remote_tool(app_env):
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
    # Switched-off tools stay listed (a client keeps its first tool list) and refuse at call time.
    from icloud_domain_mail.remote import ORGANIZE_TOOLS, SEND_TOOLS

    assert names == REMOTE_TOOLS | ORGANIZE_TOOLS | SEND_TOOLS
    assert "save_attachment" not in names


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


# -- organise / send flags, environment config, platform client-IP header -------------
def _app(tmp_path, remote_extra="", top_extra="", **provider_kw):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'login = "a@icloud.com"\nstate_dir = "{tmp_path.as_posix()}"\n{top_extra}\n[remote]\n'
        f'public_url = "{PUBLIC}"\npassphrase_command = "unused"\n{remote_extra}\n',
        encoding="utf-8",
    )
    from icloud_domain_mail.remote import load_remote_settings
    from icloud_domain_mail.remote_server import build_app

    settings = load_settings(cfg)
    rs = load_remote_settings(cfg, tmp_path)
    provider = OwnerOAuthProvider(rs, passphrase=lambda: PASS)
    return build_app(cfg, settings, provider), rs


def _tool_names(client):
    reg, verifier, login = _sign_in(client)
    tok = _token(client, reg, verifier, login)
    init = _mcp(
        client,
        tok["access_token"],
        "initialize",
        {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
    )
    session = init.headers.get("mcp-session-id")
    tools = _rpc_result(_mcp(client, tok["access_token"], "tools/list", session=session))["result"]["tools"]
    return {t["name"]: t for t in tools}


def test_organize_and_send_tools_when_allowed(tmp_path):
    from icloud_domain_mail.remote import ORGANIZE_TOOLS, SEND_TOOLS

    app, rs = _app(tmp_path, "allow_organize = true\nallow_send = true", "[send]\nenabled = true")
    try:
        with TestClient(app, base_url=PUBLIC) as client:
            login_page = client.get("/login?req=x").text
            assert "send mail as you" in login_page
            tools = _tool_names(client)
        assert set(tools) == REMOTE_TOOLS | ORGANIZE_TOOLS | SEND_TOOLS
        assert tools["send_message"]["annotations"]["openWorldHint"] is True
        assert "uploads" in tools["send_message"]["inputSchema"]["properties"]
        assert "uploads" in tools["create_draft"]["inputSchema"]["properties"]
    finally:
        importlib.reload(server)


def test_send_off_still_listed_but_refused(tmp_path):
    from icloud_domain_mail.remote import ORGANIZE_TOOLS, SEND_TOOLS

    app, _ = _app(tmp_path, "allow_organize = true")
    try:
        with TestClient(app, base_url=PUBLIC) as client:
            tok, session = _session(client)
            tools = _rpc_result(_mcp(client, tok, "tools/list", session=session))["result"]["tools"]
            assert {t["name"] for t in tools} == REMOTE_TOOLS | ORGANIZE_TOOLS | SEND_TOOLS
            out = _call(client, tok, session, "send_message", {"body": "x", "to": ["a@b.c"]})
            assert out["isError"] is True
            assert "switched off" in out["content"][0]["text"]
    finally:
        importlib.reload(server)


def _session(client):
    reg, verifier, login = _sign_in(client)
    tok = _token(client, reg, verifier, login)["access_token"]
    init = _mcp(
        client,
        tok,
        "initialize",
        {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
    )
    return tok, init.headers.get("mcp-session-id")


def _call(client, tok, session, name, arguments):
    r = _mcp(client, tok, "tools/call", {"name": name, "arguments": arguments}, session=session)
    assert r.status_code == 200, r.text
    return _rpc_result(r)["result"]


def _payload(result):
    if result.get("structuredContent"):
        sc = result["structuredContent"]
        return sc.get("result", sc)
    return json.loads(result["content"][0]["text"])


def test_upload_link_round_trip(tmp_path):
    app, _ = _app(tmp_path)
    try:
        with TestClient(app, base_url=PUBLIC) as client:
            tok, session = _session(client)
            res = _call(client, tok, session, "create_upload_url", {"filename": "Beichen_Li_CV.pdf"})
            assert not res.get("isError"), res
            link = _payload(res)
            assert link["upload_url"].startswith(f"{PUBLIC}/upload/")
            path = urlparse(link["upload_url"]).path
            pdf = b"%PDF-1.7 " + secrets.token_bytes(300_000)
            r = client.put(path, content=pdf)
            assert r.status_code == 200, r.text
            info = r.json()
            assert info["size"] == len(pdf) and info["sha256"] == hashlib.sha256(pdf).hexdigest()
            assert info["content_type"] == "application/pdf"
            # single use
            assert client.put(path, content=b"again").status_code == 404
            listed = _payload(_call(client, tok, session, "list_uploads", {"upload_id": link["upload_id"]}))
            assert listed["ready"] is True and listed["filename"] == "Beichen_Li_CV.pdf"
            # the staged bytes are what a send/draft would attach, for this client only
            svc = server.service()
            owner = next(i.owner for i in svc.staging._items.values())
            assert owner.startswith("client:")
            data, ctype, name = svc.staging.get(owner, link["upload_id"])
            assert data == pdf and ctype == "application/pdf" and name == "Beichen_Li_CV.pdf"
            with pytest.raises(ValueError):
                svc.staging.get("client:someone-else", link["upload_id"])
            # a bad token, and a link with nothing posted, are refused
            assert client.post("/upload/not-a-token", content=b"x").status_code == 404
    finally:
        importlib.reload(server)


def test_upload_link_size_limit(tmp_path):
    app, _ = _app(tmp_path)
    try:
        with TestClient(app, base_url=PUBLIC) as client:
            tok, session = _session(client)
            link = _payload(_call(client, tok, session, "create_upload_url", {"filename": "big.bin"}))
            server.service().staging.max_file = 1000
            r = client.post(urlparse(link["upload_url"]).path, content=b"x" * 1001)
            assert r.status_code == 413
            assert server.service().staging._items == {}
    finally:
        importlib.reload(server)


def test_upload_route_needs_no_oauth_but_mcp_does(tmp_path):
    app, _ = _app(tmp_path)
    try:
        with TestClient(app, base_url=PUBLIC) as client:
            assert client.put("/upload/" + "a" * 43, content=b"x").status_code == 404
            assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 401
    finally:
        importlib.reload(server)


def test_allow_send_needs_send_enabled(tmp_path):
    with pytest.raises(ConfigError, match="needs \\[send\\] enabled"):
        _app(tmp_path, "allow_send = true")
    importlib.reload(server)


def test_env_only_remote_settings(tmp_path, monkeypatch):
    from icloud_domain_mail.remote import load_remote_settings

    monkeypatch.setenv("ICLOUD_REMOTE_PUBLIC_URL", PUBLIC + "/")
    monkeypatch.setenv("ICLOUD_REMOTE_PASSPHRASE_ENV", "MY_PASS")
    monkeypatch.setenv("ICLOUD_REMOTE_ALLOW_ORGANIZE", "true")
    monkeypatch.setenv("ICLOUD_REMOTE_CLIENT_IP_HEADER", "Fly-Client-IP")
    monkeypatch.setenv("ICLOUD_DOMAIN_MAIL_CONFIG", str(tmp_path / "missing.toml"))
    rs = load_remote_settings(None, tmp_path)
    assert rs.public_url == PUBLIC and rs.allow_organize and not rs.allow_send
    assert rs.client_ip_header == "Fly-Client-IP"
    monkeypatch.setenv("MY_PASS", "x" * 25)
    provider = OwnerOAuthProvider(rs)
    assert provider.check_passphrase("x" * 25)
    monkeypatch.setenv("MY_PASS", "")
    provider._pass_cache = None
    with pytest.raises(ConfigError):
        provider.check_passphrase("x" * 25)


def test_client_ip_header_separates_callers(tmp_path):
    app, _ = _app(tmp_path, 'client_ip_header = "Fly-Client-IP"')
    try:
        with TestClient(app, base_url=PUBLIC) as client:
            client.headers["Fly-Client-IP"] = "203.0.113.9"
            for _ in range(5):
                _, _, r = _sign_in(client, passphrase="wrong" * 5)
                assert r.status_code == 401
            _, _, r = _sign_in(client)
            assert r.status_code == 429
            client.headers["Fly-Client-IP"] = "198.51.100.7"
            _, _, r = _sign_in(client)
            assert r.status_code == 302
    finally:
        importlib.reload(server)
