"""Probe an authenticated remote MCP Streamable HTTP endpoint."""

from __future__ import annotations

import asyncio
import os

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client


async def main() -> None:
    url = (os.environ.get("MCP_TEST_URL") or "https://geo.zs-sy.com/mcp").strip()
    token = (os.environ.get("MCP_TEST_TOKEN") or "").strip()
    if not token:
        raise SystemExit("MCP_TEST_TOKEN is required")
    async with streamablehttp_client(
        url, headers={"Authorization": f"Bearer {token}"}, timeout=30,
    ) as (read_stream, write_stream, _session_id):
        async with ClientSession(read_stream, write_stream) as session:
            initialized = await session.initialize()
            tools = await session.list_tools()
            names = sorted(tool.name for tool in tools.tools)
            if "answerbit_ping" not in names:
                raise AssertionError(f"answerbit_ping missing: {names}")
            result = await session.call_tool("answerbit_ping", {})
            if result.isError:
                text = " ".join(
                    block.text for block in result.content if hasattr(block, "text")
                )
                raise AssertionError(text)
            print(
                f"remote MCP OK: server={initialized.serverInfo.name} "
                f"version={initialized.serverInfo.version} tools={len(names)}"
            )


if __name__ == "__main__":
    asyncio.run(main())
