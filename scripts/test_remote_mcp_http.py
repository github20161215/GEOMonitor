"""End-to-end test for the remote Streamable HTTP MCP endpoint."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import requests
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def main() -> None:
    api_port = free_port()
    mcp_port = free_port()
    raw_token = "abmcp_remote_test_token"
    db_file = tempfile.NamedTemporaryFile(prefix="answerbit-mcp-", suffix=".db", delete=False)
    db_file.close()
    shot_root = tempfile.mkdtemp(prefix="answerbit-mcp-shots-")
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file.name}"
    os.environ["ANSWERBIT_BASE_URL"] = f"http://127.0.0.1:{api_port}"
    os.environ["ANSWERBIT_TIMEOUT"] = "15"

    from app import models as m  # noqa: E402
    from app.database import Base, SessionLocal, engine  # noqa: E402

    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        admin = m.AdminUser(
            id=1, username="admin", password_hash="test",
            is_super=True, perms=[], enabled=True,
        )
        token_hash = hashlib.sha256(f"answerbit-mcp:{raw_token}".encode()).hexdigest()
        token = m.McpToken(
            id="mcp-test", admin_id=1, admin_name="admin", name="remote-test",
            token_hash=token_hash, token_prefix=raw_token[:8],
            token_plain=raw_token, enabled=True,
        )
        brand = m.Brand(
            id="brand-test", team_id="team-test", brand_name="MCP Test Brand",
            website=[], collect_platforms=[],
        )
        prompt = m.Prompt(
            id="prompt-test", brand_id="brand-test",
            query_str="MCP accuracy rate test",
        )
        answer = m.AnswerRecord(
            id="answer-test", brand_id="brand-test",
            prompt_id="prompt-test", platform_code="manual",
            query_str="MCP accuracy rate test", answer_text="MCP test answer",
            share_url="https://chat.deepseek.com/share/existing",
            is_complete=False,
        )
        answer_without_share = m.AnswerRecord(
            id="answer-no-share", brand_id="brand-test",
            prompt_id="prompt-test", platform_code="manual",
            query_str="MCP accuracy rate test", answer_text="no share url",
        )
        answer_keep_citations = m.AnswerRecord(
            id="answer-keep-citations", brand_id="brand-test",
            prompt_id="prompt-test", platform_code="manual",
            query_str="MCP accuracy rate test", answer_text="keep citations",
            share_url="https://chat.deepseek.com/share/keep-citations",
        )
        answer_wrong_private = m.AnswerRecord(
            id="answer-wrong-private", brand_id="brand-test",
            prompt_id="prompt-test", platform_code="manual",
            query_str="MCP share correction", answer_text="old private answer",
            share_url="https://chat.deepseek.com/a/chat/s/wrong",
        )
        answer_wrong_public = m.AnswerRecord(
            id="answer-wrong-public", brand_id="brand-test",
            prompt_id="prompt-test", platform_code="manual",
            query_str="MCP share correction", answer_text="old public answer",
            share_url="https://chat.deepseek.com/share/wrong-public",
        )
        answer_invalid_link = m.AnswerRecord(
            id="answer-invalid-link", brand_id="brand-test",
            prompt_id="prompt-test", platform_code="manual",
            query_str="MCP share correction", answer_text="old invalid-target answer",
            share_url="https://chat.deepseek.com/share/valid-old",
        )
        answer_short_link = m.AnswerRecord(
            id="answer-short-link", brand_id="brand-test",
            prompt_id="prompt-test", platform_code="manual",
            query_str="MCP share correction", answer_text="old short answer",
            share_url="https://chat.deepseek.com/share/keep-old-short",
        )
        answer_platform_infer = m.AnswerRecord(
            id="answer-platform-infer", brand_id="brand-test",
            prompt_id="prompt-test", platform_code="manual",
            query_str="MCP share correction", answer_text="old platform answer",
            share_url="https://chat.deepseek.com/share/old-infer",
        )
        answer_only_id = m.AnswerRecord(
            id="answer-only-id", brand_id="brand-test",
            prompt_id="prompt-test", platform_code="manual",
            query_str="MCP share correction", answer_text="only id answer",
            share_url="https://chat.deepseek.com/share/only-id",
        )
        db.add_all([admin, token, brand, prompt, answer, answer_without_share,
                    answer_keep_citations, answer_wrong_private, answer_wrong_public,
                    answer_invalid_link, answer_short_link, answer_platform_infer,
                    answer_only_id])
        db.add_all([
            m.Citation(answer_id="answer-keep-citations", domain="old-a.example",
                       url="https://old-a.example/1", title="old-a"),
            m.Citation(answer_id="answer-keep-citations", domain="old-b.example",
                       url="https://old-b.example/2", title="old-b"),
            m.Citation(answer_id="answer-invalid-link", domain="invalid-old.example",
                       url="https://invalid-old.example/1", title="invalid-old"),
            m.Citation(answer_id="answer-short-link", domain="short-old.example",
                       url="https://short-old.example/1", title="short-old"),
        ])
        db.commit()

    from app.main import app  # noqa: E402
    from app.routers import mcp_api as mcp_api_module  # noqa: E402
    from mcp_server.remote_server import app as remote_mcp_app  # noqa: E402

    mcp_api_module.SHOT_DIR = Path(shot_root)
    captured_urls: list[str] = []

    def fake_share_capture(url: str, out_path: Path):
        captured_urls.append(url)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"x" * 4000)
        if "short-fail" in url:
            return {
                "ok": True, "bytes": 4000, "text_len": 10,
                "text": "太短", "links": [], "reason": "", "elapsed_ms": 10,
            }
        links = (
            ["https://source.example/keep-only"]
            if "keep-citations" in url
            else [f"https://source.example/article/{i}" for i in range(1, 13)]
        )
        # 分享页自身 URL 不应进入 citations（即使它出现在页面 <a href> 里）
        links.append(url)
        if "deepseek.com" in url and "keep-citations" not in url:
            links.append("https://fe-static.deepseek.com/should-not-be-citation.js")
        return {
            "ok": True, "bytes": 4000, "text_len": 120,
            "text": "用户提问：测试问题\nAI回答：这是分享页采集到的有效正文。" * 3,
            "links": links,
            "reason": "", "elapsed_ms": 10,
        }

    mcp_api_module.share_shot_capture = fake_share_capture

    api_server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=api_port, log_level="warning")
    )
    mcp_server = uvicorn.Server(
        uvicorn.Config(remote_mcp_app, host="127.0.0.1", port=mcp_port, log_level="warning")
    )
    api_thread = threading.Thread(target=api_server.run, daemon=True)
    mcp_thread = threading.Thread(target=mcp_server.run, daemon=True)
    api_thread.start()
    mcp_thread.start()
    try:
        for _ in range(50):
            try:
                if (
                    requests.get(f"http://127.0.0.1:{api_port}/api/health", timeout=1).ok
                    and requests.get(f"http://127.0.0.1:{mcp_port}/health", timeout=1).ok
                ):
                    break
            except requests.RequestException:
                pass
            time.sleep(0.2)
        else:
            raise RuntimeError("FastAPI test server did not start")

        unauth = requests.get(f"http://127.0.0.1:{mcp_port}/mcp", timeout=5)
        assert unauth.status_code == 401, unauth.text

        async def exercise():
            url = f"http://127.0.0.1:{mcp_port}/mcp"
            async with streamablehttp_client(
                url, headers={"Authorization": f"Bearer {raw_token}"},
            ) as (read_stream, write_stream, _session_id):
                async with ClientSession(read_stream, write_stream) as session:
                    initialized = await session.initialize()
                    assert initialized.serverInfo.name
                    tools = await session.list_tools()
                    names = {tool.name for tool in tools.tools}
                    assert "answerbit_ping" in names
                    assert "answerbit_metric_def_list" in names
                    assert "answerbit_record_share_collect" in names
                    assert "answerbit_record_judgement_update" in names
                    assert len(names) == 41
                    result = await session.call_tool("answerbit_ping", {})
                    text = " ".join(
                        block.text for block in result.content if hasattr(block, "text")
                    )
                    assert not result.isError, text
                    assert "admin" in text

                    async def tool_json(name: str, arguments: dict) -> dict:
                        response = await session.call_tool(name, arguments)
                        payload = " ".join(
                            block.text for block in response.content if hasattr(block, "text")
                        )
                        assert not response.isError, payload
                        return json.loads(payload)

                    async def tool_error(name: str, arguments: dict) -> str:
                        response = await session.call_tool(name, arguments)
                        payload = " ".join(
                            block.text for block in response.content if hasattr(block, "text")
                        )
                        assert response.isError, payload
                        return payload

                    def fetch_record(answer_id: str) -> dict:
                        with SessionLocal() as db:
                            rec = db.get(m.AnswerRecord, answer_id)
                            assert rec is not None
                            return {
                                "share_url": rec.share_url,
                                "answer_text": rec.answer_text,
                                "platform_code": rec.platform_code,
                                "share_thumb": rec.share_thumb,
                                "citation_count": db.query(m.Citation)
                                .filter(m.Citation.answer_id == answer_id).count(),
                            }

                    before = await tool_json("answerbit_record_get", {
                        "answer_id": "answer-test",
                    })
                    assert before["positive_rate"] is None
                    assert before["accuracy_rate"] is None
                    updated_record = await tool_json("answerbit_record_update", {
                        "answer_id": "answer-test",
                        "positive_rate": 82.555,
                        "accuracy_rate": 87.555,
                    })
                    assert updated_record["positive_rate"] == 82.56
                    assert updated_record["accuracy_rate"] == 87.56

                    judged = await tool_json("answerbit_record_judgement_update", {
                        "answer_id": "answer-test",
                        "judgement": {
                            "mention_rate": 1,
                            "rank": 2,
                            "positive_rate": 100,
                            "accuracy_rate": 66.6,
                            "positive_reason": "the brand is recommended first",
                            "negative_quotes": ["slow support"],
                            "accuracy_reason": "one claim is unverified",
                            "inaccurate_items": [{
                                "quote": "wrong market share",
                                "reason": "does not match the knowledge base",
                            }],
                        },
                    })
                    judged_record = judged["record"]
                    assert judged_record["ai_judgement"]["mention_rate"] == 1
                    assert judged_record["mentioned"] is True
                    assert judged_record["rank"] == 2.0
                    assert judged_record["positive_rate"] == 100.0
                    assert judged_record["accuracy_rate"] == 66.6
                    assert judged_record["ai_judgement"]["negative_quotes"] == ["slow support"]
                    assert judged_record["ai_judgement"]["inaccurate_items"][0]["reason"].startswith("does not match")

                    no_share = await session.call_tool(
                        "answerbit_record_share_collect",
                        {"answer_id": "answer-no-share"},
                    )
                    no_share_text = " ".join(
                        block.text for block in no_share.content if hasattr(block, "text")
                    )
                    assert no_share.isError
                    assert "share_url_missing" in no_share_text

                    existing = await tool_json("answerbit_record_share_collect", {
                        "answer_id": "answer-test",
                        "prompt_id": "prompt-test",
                    })
                    assert existing["mode"] == "existing_record"
                    assert existing["citation_count"] == 12
                    assert existing["citations_replaced"] is True
                    assert existing["stored_citation_count"] == 12
                    assert existing["is_complete"] is True
                    assert len(existing["record"]["citations"]) == 12
                    assert existing["screenshot_ok"] is True
                    assert existing["record"]["share_thumb"].endswith("/share-shot.png")

                    kept = await tool_json("answerbit_record_share_collect", {
                        "answer_id": "answer-keep-citations",
                    })
                    assert kept["citation_count"] == 1
                    assert kept["stored_citation_count"] == 2
                    assert kept["citations_replaced"] is False
                    assert len(kept["record"]["citations"]) == 2

                    # 测试 1：私有错误链接 → 正确公开链接
                    captures_before_fix = len(captured_urls)
                    fixed_private = await tool_json("answerbit_record_share_collect", {
                        "answer_id": "answer-wrong-private",
                        "share_url": "https://chat.deepseek.com/share/correct",
                    })
                    assert fixed_private["mode"] == "existing_record"
                    assert fixed_private["share_url_updated"] is True
                    assert fixed_private["previous_share_url"] == \
                        "https://chat.deepseek.com/a/chat/s/wrong"
                    assert fixed_private["record"]["share_url"] == \
                        "https://chat.deepseek.com/share/correct"
                    assert fixed_private["record"]["platform_code"] == "deepseek"
                    assert captured_urls[-1] == "https://chat.deepseek.com/share/correct"
                    assert len(captured_urls) == captures_before_fix + 1
                    assert fixed_private["answer_chars"] > 50
                    assert fixed_private["citation_count"] == 12
                    assert fixed_private["screenshot_ok"] is True
                    assert fixed_private["record"]["share_thumb"].endswith("/share-shot.png")
                    fixed_private_db = fetch_record("answer-wrong-private")
                    assert fixed_private_db["share_url"] == \
                        "https://chat.deepseek.com/share/correct"
                    assert "这是分享页采集到的有效正文" in fixed_private_db["answer_text"]
                    assert fixed_private_db["platform_code"] == "deepseek"
                    assert fixed_private_db["citation_count"] == 12
                    with SessionLocal() as db:
                        same_url = db.query(m.AnswerRecord).filter(
                            m.AnswerRecord.brand_id == "brand-test",
                            m.AnswerRecord.share_url ==
                            "https://chat.deepseek.com/share/correct",
                        ).count()
                    assert same_url == 1

                    # 测试 2：公开链接 A → 另一个公开链接 B
                    fixed_public = await tool_json("answerbit_record_share_collect", {
                        "answer_id": "answer-wrong-public",
                        "share_url": "https://chat.deepseek.com/share/correct-public",
                    })
                    assert fixed_public["share_url_updated"] is True
                    assert fixed_public["previous_share_url"] == \
                        "https://chat.deepseek.com/share/wrong-public"
                    assert captured_urls[-1] == \
                        "https://chat.deepseek.com/share/correct-public"
                    assert fixed_public["record"]["share_url"] == \
                        "https://chat.deepseek.com/share/correct-public"
                    assert fetch_record("answer-wrong-public")["share_url"] == \
                        "https://chat.deepseek.com/share/correct-public"

                    # 测试 3：只传 answer_id，沿用旧链接且不标记修正
                    only_id = await tool_json("answerbit_record_share_collect", {
                        "answer_id": "answer-only-id",
                    })
                    assert only_id["share_url_updated"] is False
                    assert only_id["previous_share_url"] == ""
                    assert only_id["record"]["share_url"] == \
                        "https://chat.deepseek.com/share/only-id"
                    assert captured_urls[-1] == "https://chat.deepseek.com/share/only-id"
                    assert fetch_record("answer-only-id")["share_url"] == \
                        "https://chat.deepseek.com/share/only-id"

                    # 测试 4：无效新链接，422 且不打开旧链接、不修改记录
                    captures_before_invalid = len(captured_urls)
                    for bad_url in (
                        "https://chat.deepseek.com/a/chat/s/private",
                        "https://example.com/not-a-share",
                    ):
                        invalid_err = await tool_error(
                            "answerbit_record_share_collect", {
                                "answer_id": "answer-invalid-link",
                                "share_url": bad_url,
                            })
                        assert "传入的 share_url 不是可采集的公开地址" in invalid_err
                    assert len(captured_urls) == captures_before_invalid
                    invalid_db = fetch_record("answer-invalid-link")
                    assert invalid_db["share_url"] == \
                        "https://chat.deepseek.com/share/valid-old"
                    assert invalid_db["answer_text"] == "old invalid-target answer"
                    assert invalid_db["citation_count"] == 1

                    # 测试 5：新链接正文过短，502 且数据库不变、临时截图删除
                    short_err = await tool_error("answerbit_record_share_collect", {
                        "answer_id": "answer-short-link",
                        "share_url": "https://chat.deepseek.com/share/short-fail",
                    })
                    assert "分享页采集失败" in short_err
                    assert captured_urls[-1] == \
                        "https://chat.deepseek.com/share/short-fail"
                    short_db = fetch_record("answer-short-link")
                    assert short_db["share_url"] == \
                        "https://chat.deepseek.com/share/keep-old-short"
                    assert short_db["answer_text"] == "old short answer"
                    assert short_db["citation_count"] == 1
                    assert not list(Path(shot_root).glob("share_collect_*.png"))

                    # 测试 6：按新链接识别平台；显式平台冲突返回 422
                    inferred = await tool_json("answerbit_record_share_collect", {
                        "answer_id": "answer-platform-infer",
                        "share_url": "https://qianwen.my.cn/share/chat/qwen-correct",
                    })
                    assert inferred["share_url_updated"] is True
                    assert inferred["record"]["share_url"] == \
                        "https://qianwen.my.cn/share/chat/qwen-correct"
                    assert inferred["record"]["platform_code"] == "qwen"
                    inferred_db = fetch_record("answer-platform-infer")
                    assert inferred_db["platform_code"] == "qwen"
                    conflict_err = await tool_error(
                        "answerbit_record_share_collect", {
                            "answer_id": "answer-platform-infer",
                            "share_url":
                                "https://qianwen.my.cn/share/chat/qwen-conflict",
                            "platform_code": "doubao",
                        })
                    assert "platform_code 与传入的 share_url 平台不一致" in conflict_err
                    conflict_db = fetch_record("answer-platform-infer")
                    assert conflict_db["share_url"] == \
                        "https://qianwen.my.cn/share/chat/qwen-correct"
                    assert conflict_db["platform_code"] == "qwen"

                    created = await tool_json("answerbit_record_share_collect", {
                        "prompt_id": "prompt-test",
                        "share_url": "https://qianwen.my.cn/share/chat/new123",
                        "platform_code": "qwen",
                    })
                    assert created["mode"] == "new_record"
                    assert created["record"]["share_url"] == "https://qianwen.my.cn/share/chat/new123"

                    yuanbao_created = await tool_json("answerbit_record_share_collect", {
                        "prompt_id": "prompt-test",
                        "share_url": "https://yb.tencent.com/s/yuanbao-share-test",
                    })
                    assert yuanbao_created["mode"] == "new_record"
                    assert yuanbao_created["record"]["platform_code"] == "yuanbao"
                    assert yuanbao_created["record"]["share_url"] == \
                        "https://yb.tencent.com/s/yuanbao-share-test"

            return names

        names = asyncio.run(exercise())

        print(f"remote mcp http: OK ({len(names)} tools)")

    finally:
        api_server.should_exit = True
        mcp_server.should_exit = True
        api_thread.join(timeout=10)
        mcp_thread.join(timeout=10)
        try:
            os.unlink(db_file.name)
        except OSError:
            pass
        shutil.rmtree(shot_root, ignore_errors=True)


if __name__ == "__main__":
    main()
