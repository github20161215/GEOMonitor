"""商品卡 MCP 工具：stdio 真连本地 8098 服务，验证工具注册与调用。"""
import asyncio, json, os
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PY = r"D:/installation program/Python310/python.exe"
SERVER = r"D:/htdocs/Agent-Ai/Ai-answerbit/mcp_server/answerbit_mcp.py"
ENV = {"ANSWERBIT_BASE_URL": "http://127.0.0.1:8098", "ANSWERBIT_MCP_TOKEN": "abmcp_cardtest",
       "PYTHONIOENCODING": "utf-8", "PATH": os.environ.get("PATH", ""),
       "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")}

def payload(res):
    if getattr(res, "structuredContent", None):
        return res.structuredContent
    txt = "".join(c.text for c in res.content if getattr(c, "type", "") == "text")
    try: return json.loads(txt)
    except Exception: return txt

async def main():
    params = StdioServerParameters(command=PY, args=[SERVER], env=ENV)
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = await s.list_tools()
            names = [t.name for t in tools.tools]
            cards = [n for n in names if "product_card" in n]
            print(f"工具总数 {len(names)}，商品卡相关 {len(cards)}：{cards}")

            res = await s.call_tool("answerbit_product_card_stats", {"brand_id": "b_card_1"})
            d = payload(res)
            print("stats.summary:", d.get("summary"))

            res = await s.call_tool("answerbit_product_card_import", {
                "brand_id": "b_card_1", "cards": json.dumps([
                    {"product_name": "MCP 导入测试卡", "brand_name": "验收品牌", "shop_name": "验收店铺",
                     "price": 199, "position": 2, "card_type": "own"}])})
            print("import:", payload(res))

            res = await s.call_tool("answerbit_product_card_list", {"brand_id": "b_card_1", "q": "MCP"})
            d = payload(res)
            print("list.total:", d.get("total"), "first:", (d.get("list") or [{}])[0].get("product_name"))

asyncio.run(main())
