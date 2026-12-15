"""Start the real server over stdio, as Claude Desktop would, and list its tools."""

from __future__ import annotations

import asyncio
import os
import sys

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

SEND_TOOLS = {"send_message", "send_reply", "send_draft"}


async def _list_tools(config_path: str) -> set[str]:
    env = {**os.environ, "ICLOUD_DOMAIN_MAIL_CONFIG": config_path}
    env.pop("ICLOUD_ENABLE_SEND", None)
    params = StdioServerParameters(command=sys.executable, args=["-m", "icloud_domain_mail"], env=env)
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        result = await session.list_tools()
        return {t.name for t in result.tools}


def test_send_tools_always_listed(tmp_path):
    off = tmp_path / "off.toml"
    off.write_text('login = "a@icloud.com"\n', encoding="utf-8")
    on = tmp_path / "on.toml"
    on.write_text('login = "a@icloud.com"\n[send]\nenabled = true\n', encoding="utf-8")
    tools_off = asyncio.run(_list_tools(str(off)))
    tools_on = asyncio.run(_list_tools(str(on)))
    assert "create_draft" in tools_off and "draft_reply" in tools_off
    # Listed either way: a client keeps the tool list it first saw. Disabled sends are refused per call.
    assert SEND_TOOLS <= tools_off
    assert SEND_TOOLS <= tools_on
    assert "attach_from_url" in tools_off and "list_uploads" in tools_off
    assert "create_upload_url" not in tools_off  # needs the HTTP server of remote mode
