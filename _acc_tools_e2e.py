"""21 个 MCP 工具端到端验收（stdio 真连本地服务）。"""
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
BRAND = "b_acc_1"
PROMPT = "p_acc_1"

results = []


def rec(name, ok, detail=""):
    results.append((name, ok, detail))
    print(("PASS " if ok else "FAIL ") + name + ("   " + str(detail)[:160] if detail else ""))


def payload(res):
    """MCP CallToolResult -> python 对象"""
    txt = ""
    if getattr(res, "content", None):
        for c in res.content:
            if getattr(c, "type", "") == "text":
                txt += c.text
    if getattr(res, "structuredContent", None):
        return res.structuredContent
    try:
        return json.loads(txt)
    except Exception:
        return txt


async def main():
    params = StdioServerParameters(command=PY, args=[SERVER], env=ENV)
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()

            async def call(name, args=None):
                res = await s.call_tool(name, args or {})
                d = payload(res)
                is_err = bool(getattr(res, "isError", False))
                return d, is_err

            # 1 ping
            d, err = await call("answerbit_ping")
            rec("01 ping", not err and isinstance(d, dict) and len(d.get("modules", [])) == 4,
                (d.get("admin") or {}).get("username") if isinstance(d, dict) else d)

            # 2 meta
            d, err = await call("answerbit_meta", {"brand_id": BRAND})
            ok = not err and isinstance(d, dict) and any(
                (b.get("id") == BRAND) for b in d.get("brands", []))
            rec("02 meta", ok, f"brands={[b.get('brand_name') for b in (d.get('brands') or [])]}")

            # 3 list（空）
            d, err = await call("answerbit_style_profile_list", {"brand_id": BRAND})
            rec("03 style_profile_list", not err and isinstance(d, dict) and d.get("total") == 0, d.get("total"))

            # 4 create
            d, err = await call("answerbit_style_profile_create", {
                "brand_id": BRAND, "name": "验收画像A", "platform": "zhihu",
                "content_type": "评测", "intent": "推荐", "length_spec": "1500字",
                "rubric": "证据充分", "remark": "acc",
            })
            sp_id = (d or {}).get("id") if isinstance(d, dict) else None
            rec("04 style_profile_create", not err and bool(sp_id), sp_id)

            # 5 update
            d, err = await call("answerbit_style_profile_update", {"profile_id": sp_id, "name": "验收画像A-改"})
            rec("05 style_profile_update", not err and isinstance(d, dict) and d.get("name", "").endswith("改"),
                (d or {}).get("name"))

            # 6 get
            d, err = await call("answerbit_style_profile_get", {"profile_id": sp_id})
            rec("06 style_profile_get", not err and isinstance(d, dict) and d.get("id") == sp_id,
                (d or {}).get("name"))

            # 7 folder
            d, err = await call("answerbit_knowledge_create_folder", {"brand_id": BRAND, "name": "验收文件夹"})
            folder_id = (d or {}).get("id") if isinstance(d, dict) else None
            rec("07 knowledge_create_folder", not err and bool(folder_id), folder_id)

            # 8 create material
            d, err = await call("answerbit_knowledge_create", {
                "brand_id": BRAND, "title": "验收素材", "content": "这是验收用的知识库正文。",
                "parent_id": folder_id, "tags": ["验收"],
            })
            mat_id = (d or {}).get("id") if isinstance(d, dict) else None
            rec("08 knowledge_create", not err and bool(mat_id), mat_id)

            # 9 list with parent filter
            d, err = await call("answerbit_knowledge_list", {"brand_id": BRAND, "parent_id": folder_id})
            rec("09 knowledge_list", not err and isinstance(d, dict) and d.get("total", 0) >= 1, d.get("total"))

            # 10 update (move to root + rename)
            d, err = await call("answerbit_knowledge_update", {
                "material_id": mat_id, "title": "验收素材-改", "parent_id": "0"})
            rec("10 knowledge_update", not err and isinstance(d, dict) and str(d.get("title", "")).endswith("改"),
                (d or {}).get("title"))

            # 11 get
            d, err = await call("answerbit_knowledge_get", {"material_id": mat_id})
            rec("11 knowledge_get", not err and isinstance(d, dict) and d.get("id") == mat_id,
                ((d or {}).get("content") or "")[:20])

            # 12 article create
            d, err = await call("answerbit_article_create", {
                "brand_id": BRAND, "title": "验收文章A", "content": "验收正文，提到验收品牌。",
                "summary": "摘要", "article_state": "draft", "query_id": PROMPT,
            })
            art_id = (d or {}).get("id") if isinstance(d, dict) else None
            rec("12 article_create", not err and bool(art_id), art_id)

            # 13 article list 搜索
            d, err = await call("answerbit_article_list", {"brand_id": BRAND, "q": "验收文章A"})
            rec("13 article_list", not err and isinstance(d, dict) and d.get("total", 0) == 1, d.get("total"))

            # 14 get
            d, err = await call("answerbit_article_get", {"article_id": art_id})
            rec("14 article_get", not err and isinstance(d, dict) and d.get("id") == art_id,
                (d or {}).get("title"))

            # 15 update
            d, err = await call("answerbit_article_update", {
                "article_id": art_id, "article_state": "published",
                "publish_url": "https://example.com/acc-a", "summary": "摘要-改"})
            rec("15 article_update", not err and isinstance(d, dict) and d.get("article_state") == "published",
                (d or {}).get("article_state"))

            # 16 record import
            d, err = await call("answerbit_record_import", {
                "prompt_id": PROMPT,
                "answer_text": "推荐验收品牌，它在同类产品里表现不错，也提到另一家竞品。",
                "platform_code": "deepseek",
                "citations": [{"url": "https://example.com/acc-cite", "title": "验收引用"}],
            })
            ans_id = (d or {}).get("id") if isinstance(d, dict) else None
            rec("16 record_import", not err and bool(ans_id) and (d or {}).get("mentioned") is True,
                f"id={ans_id} mentioned={(d or {}).get('mentioned')}")

            # 17 record list
            d, err = await call("answerbit_record_list", {"brand_id": BRAND, "mentioned": True})
            rec("17 record_list", not err and isinstance(d, dict) and d.get("total", 0) >= 1, d.get("total"))

            # 18 record get
            d, err = await call("answerbit_record_get", {"answer_id": ans_id})
            cite_n = len((d or {}).get("citations") or []) if isinstance(d, dict) else -1
            rec("18 record_get", not err and isinstance(d, dict) and d.get("id") == ans_id, f"citations={cite_n}")

            # 19-21 delete
            d, err = await call("answerbit_style_profile_delete", {"profile_id": sp_id})
            rec("19 style_profile_delete", not err, d)
            d, err = await call("answerbit_knowledge_delete", {"material_id": mat_id})
            rec("20 knowledge_delete", not err, d)
            d, err = await call("answerbit_article_delete", {"article_id": art_id})
            rec("21 article_delete", not err, d)

    ok_n = sum(1 for _, ok, _ in results if ok)
    print(f"\nRESULT: {ok_n}/{len(results)} PASS")
    for n, ok, _ in results:
        if not ok:
            print("  FAILED:", n)


asyncio.run(main())
