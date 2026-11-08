import asyncio
import json
import os
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PY = r"D:/installation program/Python310/python.exe"
SERVER = r"D:/htdocs/Agent-Ai/Ai-answerbit/mcp_server/answerbit_mcp.py"
ENV = {
    "ANSWERBIT_BASE_URL": "http://127.0.0.1:8099",
    "ANSWERBIT_MCP_TOKEN": os.environ["TOKEN"],
    "PYTHONIOENCODING": "utf-8",
    "PATH": os.environ.get("PATH", ""),
    "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
}


async def main():
    params = StdioServerParameters(command=PY, args=[SERVER], env=ENV)
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = await s.list_tools()
            print("TOOLS:", len(tools.tools))
            for t in tools.tools:
                props = (t.inputSchema or {}).get("properties", {})
                req = (t.inputSchema or {}).get("required", [])
                print(f"- {t.name}  req={req}  props={list(props)}")


asyncio.run(main())
