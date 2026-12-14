"""Wire the MCP server for remote use: OAuth, streamable HTTP, and only the tools the [remote] table allows."""

from __future__ import annotations

import logging
from pathlib import Path

from mcp.server.auth.provider import ProviderTokenVerifier
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette

from .config import ConfigError, Settings
from .remote import SCOPE, OwnerOAuthProvider, load_remote_settings

# Attachments arrive base64-encoded inside JSON; iCloud accepts about 20 MB per message.
MAX_BODY = 30 * 1024 * 1024


def build_app(config_path: Path | None, settings: Settings, provider: OwnerOAuthProvider | None = None) -> Starlette:
    from . import server

    rs = provider.s if provider else load_remote_settings(config_path, settings.state_dir)
    if settings.send.enabled and not rs.allow_send:
        raise ConfigError("remote mode refuses to start with [send] enabled = true unless [remote] allow_send = true")
    if rs.allow_send and not settings.send.enabled:
        raise ConfigError("[remote] allow_send = true also needs [send] enabled = true")
    provider = provider or OwnerOAuthProvider(rs)
    mcp = server.mcp
    allowed = rs.tool_names()
    for t in list(mcp._tool_manager.list_tools()):
        if t.name not in allowed:
            mcp.remove_tool(t.name)
    mcp.settings.auth = AuthSettings(
        issuer_url=rs.public_url,
        resource_server_url=f"{rs.public_url}/mcp",
        validate_token_resource=False,
        required_scopes=[SCOPE],
        client_registration_options=ClientRegistrationOptions(
            enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
        ),
        revocation_options=RevocationOptions(enabled=True),
    )
    mcp._auth_server_provider = provider
    mcp._token_verifier = ProviderTokenVerifier(provider)
    mcp.custom_route("/login", methods=["GET", "POST"])(provider.login_page)

    async def health(_request):
        from starlette.responses import PlainTextResponse

        return PlainTextResponse("ok")

    mcp.custom_route("/healthz", methods=["GET"])(health)
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[rs.host, "127.0.0.1:*", "localhost:*"],
        allowed_origins=[rs.public_url, "https://claude.ai", "https://claude.com"],
    )
    return mcp.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=security,
        host="127.0.0.1",
        max_request_body_size=MAX_BODY,
    )


def serve_http(config_path: Path | None, settings: Settings, host: str, port: int) -> None:
    import uvicorn

    app = build_app(config_path, settings)
    rs = load_remote_settings(config_path, settings.state_dir)
    from .notify import load_notify_settings, start_in_background

    ns = load_notify_settings(config_path)
    if ns.enabled:
        start_in_background(settings, ns)
        logging.getLogger("icloud-domain-mail").info(
            "new-mail notices on for %s via %s", ", ".join(ns.folders), ", ".join(ns.channels)
        )
    logging.getLogger("icloud-domain-mail").info(
        "serving %s/mcp on %s:%s; tools: %s", rs.public_url, host, port, ", ".join(sorted(rs.tool_names()))
    )
    uvicorn.run(app, host=host, port=port, proxy_headers=False, server_header=False, log_level="warning")


def revoke_tokens(config_path: Path | None, settings: Settings) -> None:
    rs = load_remote_settings(config_path, settings.state_dir)
    OwnerOAuthProvider(rs, passphrase=lambda: "x" * 20).revoke_all()
