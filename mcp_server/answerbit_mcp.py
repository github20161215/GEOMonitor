"""AnswerBit GEO · MCP Server（stdio）

把 AnswerBit 后台的业务模块封装成 MCP 工具，供 WorkBuddy / 其他 Agent 调用：
  · 风格画像 style_profile_*
  · 知识库   knowledge_*
  · 内容管理 article_*
  · 回答记录 record_*
  · 商品GEO  product_card_*
  · 核验标准 / 参考格式 verification_* / article_format_*

鉴权
----
所有请求都带 `Authorization: Bearer ${ANSWERBIT_MCP_TOKEN}`。令牌在后台「MCP 接入」
页生成，与某个管理员绑定；服务端按令牌找到管理员，权限继承该管理员的栏目权限，
新建数据自动写入 owner_admin_id / owner_admin_name（落在该管理员名下）。

环境变量
--------
ANSWERBIT_BASE_URL   服务地址，默认 http://127.0.0.1:8088
                     线上带子路径时写成 https://geo.zs-sy.com/geomonitor
ANSWERBIT_MCP_TOKEN  必填，后台生成的 abmcp_ 开头令牌
ANSWERBIT_TIMEOUT    单次请求超时秒数，默认 120

本地自检
--------
ANSWERBIT_BASE_URL=http://127.0.0.1:8088 ANSWERBIT_MCP_TOKEN=abmcp_xxx \
  python mcp_server/answerbit_mcp.py --selftest
"""

from __future__ import annotations

import json
import os
import sys
from contextvars import ContextVar
from typing import Any, Optional

import requests
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

BASE_URL = (os.environ.get("ANSWERBIT_BASE_URL") or "http://127.0.0.1:8088").rstrip("/")
TOKEN = (os.environ.get("ANSWERBIT_MCP_TOKEN") or "").strip()
TIMEOUT = float(os.environ.get("ANSWERBIT_TIMEOUT") or "120")
REQUEST_TOKEN: ContextVar[str] = ContextVar("answerbit_mcp_request_token", default="")

mcp = FastMCP(
    "answerbit-geo",
    instructions=(
        "AnswerBit GEO 数据操作工具。可读写风格画像、内容管理、回答记录、"
        "商品卡（商品GEO）；"
        "知识库仅支持查看（增删改请到后台网页）；核验标准/参考格式按「品牌+管理员」一人一套。"
        "首次使用先调 answerbit_ping 确认身份与可用模块，再调 answerbit_meta 获取品牌 / 提问 / 平台。"
        "所有写入都会归属到令牌对应的管理员；列表接口统一分页（page/page_size，page_size 上限 200）。"
    ),
    streamable_http_path="/mcp",
    # 无需跨请求保存 MCP 会话；Token 仍由每个请求的 Authorization 头携带。
    stateless_http=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[
            "geo.zs-sy.com",
            "geo.zs-kjhn.cn",
            "localhost",
            "localhost:*",
            "127.0.0.1",
            "127.0.0.1:*",
            "geomonitor-mcp:8091",
        ],
        allowed_origins=[
            "https://geo.zs-sy.com",
            "https://geo.zs-kjhn.cn",
        ],
    ),
)


# --------------------------------------------------------------------------
# HTTP 封装
# --------------------------------------------------------------------------
def _request(method: str, path: str, *, params: dict | None = None, body: dict | None = None) -> Any:
    token = REQUEST_TOKEN.get() or TOKEN
    if not token:
        raise RuntimeError("未配置 ANSWERBIT_MCP_TOKEN：请先在 AnswerBit 后台「MCP 接入」生成令牌")
    url = f"{BASE_URL}/api/mcp{path}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    try:
        resp = requests.request(
            method, url, params=params, json=body, headers=headers, timeout=TIMEOUT
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"无法连接 AnswerBit（{url}）：{exc}") from exc
    if resp.status_code >= 400:
        try:
            detail = resp.json().get("detail")
        except Exception:  # noqa: BLE001
            detail = resp.text[:500]
        if isinstance(detail, list):
            detail = "; ".join(str(x) for x in detail)
        raise RuntimeError(f"[HTTP {resp.status_code}] {detail}")
    try:
        return resp.json()
    except ValueError:
        return resp.text


def _json_arg(value: Any) -> Any:
    """JSON 字段兼容：允许模型传对象，也允许传 JSON 字符串；空串表示清空。"""
    if value is None:
        return None
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return ""
        try:
            return json.loads(s)
        except ValueError:
            return value
    return value


def _compact(**kwargs) -> dict:
    """去掉未提供（None）的字段；保留空串（用于清空 JSON 字段）。"""
    return {k: v for k, v in kwargs.items() if v is not None}


# --------------------------------------------------------------------------
# 身份 / 元数据
# --------------------------------------------------------------------------
@mcp.tool()
def answerbit_ping() -> dict:
    """检查连通性与令牌身份：返回管理员、令牌有效期与当前可操作的业务模块。"""
    return _request("GET", "/ping")


@mcp.tool()
def answerbit_meta(brand_id: str = "") -> dict:
    """获取可选品牌、平台，以及指定品牌下的提问分组与提问（创建内容前用来确定 brand_id / prompt_id）。"""
    return _request("GET", "/meta", params={"brand_id": brand_id} if brand_id else None)


# --------------------------------------------------------------------------
# 风格画像
# --------------------------------------------------------------------------
@mcp.tool()
def answerbit_style_profile_list(
    brand_id: str = "",
    status: str = "",
    q: str = "",
    owner: str = "",
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """分页查询风格画像（按管理员隔离：普通令牌只返回自己名下 + 未归属；
    超管令牌可看全部）。

    status: active / archived；q 按名称模糊搜索；
    owner: 超管令牌可传 mine 只看自己名下、none 只看历史未归属，空为全部（普通令牌该参数无效）。
    """
    params = {"page": page, "page_size": page_size}
    for k, v in (("brand_id", brand_id), ("status", status), ("q", q), ("owner", owner)):
        if v:
            params[k] = v
    return _request("GET", "/style-profiles", params=params)


@mcp.tool()
def answerbit_style_profile_get(profile_id: str) -> dict:
    """按 ID 获取一套风格画像的完整结构（结构骨架、实体口径、证据规则、评分表、写作模板等）。
    普通令牌只能查看自己名下或未归属的画像，别人的会返回 403；超管令牌不受限。
    """
    return _request("GET", f"/style-profiles/{profile_id}")


@mcp.tool()
def answerbit_style_profile_create(
    brand_id: str,
    name: str,
    platform: str = "any",
    content_type: str = "",
    intent: str = "",
    structure_skeleton: Optional[Any] = None,
    entity_rules: Optional[Any] = None,
    evidence_rules: Optional[Any] = None,
    tone_boundary: str = "",
    length_spec: Optional[Any] = None,
    rubric: Optional[Any] = None,
    prompt_template: str = "",
    sample_excerpt: str = "",
    remark: str = "",
) -> dict:
    """新建风格画像（归属当前令牌管理员）。

    platform: toutiao/baijiahao/sohu/zhihu/guanwang/any；
    content_type: review/listicle/compare/howto/news/faq/opinion；
    structure_skeleton 为数组，entity_rules/evidence_rules/length_spec/rubric 为对象，
    都既能传 JSON 对象，也能传 JSON 字符串。
    """
    body = {
        "brand_id": brand_id,
        "name": name,
        "platform": platform,
        "content_type": content_type,
        "intent": intent,
        "structure_skeleton": _json_arg(structure_skeleton),
        "entity_rules": _json_arg(entity_rules),
        "evidence_rules": _json_arg(evidence_rules),
        "tone_boundary": tone_boundary,
        "length_spec": _json_arg(length_spec),
        "rubric": _json_arg(rubric),
        "prompt_template": prompt_template,
        "sample_excerpt": sample_excerpt,
        "remark": remark,
    }
    return _request("POST", "/style-profiles", body=body)


@mcp.tool()
def answerbit_style_profile_update(
    profile_id: str,
    name: Optional[str] = None,
    platform: Optional[str] = None,
    content_type: Optional[str] = None,
    intent: Optional[str] = None,
    structure_skeleton: Optional[Any] = None,
    entity_rules: Optional[Any] = None,
    evidence_rules: Optional[Any] = None,
    tone_boundary: Optional[str] = None,
    length_spec: Optional[Any] = None,
    rubric: Optional[Any] = None,
    prompt_template: Optional[str] = None,
    sample_excerpt: Optional[str] = None,
    status: Optional[str] = None,
    remark: Optional[str] = None,
) -> dict:
    """局部更新风格画像：只改传入的字段。JSON 字段传空串 "" 表示清空。"""
    body = _compact(
        name=name, platform=platform, content_type=content_type, intent=intent,
        structure_skeleton=_json_arg(structure_skeleton),
        entity_rules=_json_arg(entity_rules),
        evidence_rules=_json_arg(evidence_rules),
        tone_boundary=tone_boundary,
        length_spec=_json_arg(length_spec),
        rubric=_json_arg(rubric),
        prompt_template=prompt_template, sample_excerpt=sample_excerpt,
        status=status, remark=remark,
    )
    return _request("PUT", f"/style-profiles/{profile_id}", body=body)


@mcp.tool()
def answerbit_style_profile_delete(profile_id: str) -> dict:
    """删除风格画像（仅本人或超级管理员可删，删除前请与用户确认）。"""
    return _request("DELETE", f"/style-profiles/{profile_id}")


# --------------------------------------------------------------------------
# 知识库（素材）
# --------------------------------------------------------------------------
@mcp.tool()
def answerbit_knowledge_list(
    brand_id: str = "",
    parent_id: str = "",
    is_dir: Optional[int] = None,
    q: str = "",
    owner: str = "",
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """分页查询知识库素材/文件夹（知识库通过 MCP 只读，增删改请到后台网页）。

    parent_id 传 "0" 看根目录；is_dir=1 只看文件夹、0 只看文件；q 按标题搜索；
    owner=mine 只看自己名下，none 看历史未归属，空为全部。
    """
    params = {"page": page, "page_size": page_size}
    for k, v in (("brand_id", brand_id), ("parent_id", parent_id), ("q", q), ("owner", owner)):
        if v:
            params[k] = v
    if is_dir is not None:
        params["is_dir"] = int(is_dir)
    return _request("GET", "/materials", params=params)


@mcp.tool()
def answerbit_knowledge_get(material_id: str) -> dict:
    """按 ID 读取一条知识库素材（含完整正文）。知识库通过 MCP 只读，增删改请到后台网页。"""
    return _request("GET", f"/materials/{material_id}")


# --------------------------------------------------------------------------
# 内容管理（文章）
# --------------------------------------------------------------------------
@mcp.tool()
def answerbit_article_list(
    brand_id: str = "",
    state: str = "",
    origin: str = "",
    article_type: str = "",
    q: str = "",
    owner: str = "",
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """分页查询内容管理文章。

    state: draft/generating/publishing/adjusted/failed/published；
    origin: ai/local/published；article_type: normal/promo；q 按标题搜索。
    """
    params = {"page": page, "page_size": page_size}
    for k, v in (("brand_id", brand_id), ("state", state), ("origin", origin),
                 ("article_type", article_type), ("q", q), ("owner", owner)):
        if v:
            params[k] = v
    return _request("GET", "/articles", params=params)


@mcp.tool()
def answerbit_article_get(article_id: str) -> dict:
    """按 ID 读取一篇文章（含完整正文与状态）。"""
    return _request("GET", f"/articles/{article_id}")


@mcp.tool()
def answerbit_article_create(
    brand_id: str,
    title: str,
    content: str = "",
    tags: Optional[Any] = None,
    article_state: str = "draft",
    summary: str = "",
    publish_url: str = "",
    query_id: str = "",
    profile_id: str = "",
    article_type: str = "normal",
) -> dict:
    """在内容管理新建文章（归属当前令牌管理员）。query_id 关联提问，profile_id 关联风格画像。"""
    body = {
        "brand_id": brand_id,
        "title": title,
        "content": content,
        "tags": _json_arg(tags) or [],
        "article_state": article_state,
        "summary": summary,
        "publish_url": publish_url,
        "query_id": query_id,
        "profile_id": profile_id,
        "article_type": article_type,
    }
    return _request("POST", "/articles", body=body)


@mcp.tool()
def answerbit_article_update(
    article_id: str,
    title: Optional[str] = None,
    content: Optional[str] = None,
    tags: Optional[Any] = None,
    article_state: Optional[str] = None,
    summary: Optional[str] = None,
    publish_url: Optional[str] = None,
    query_id: Optional[str] = None,
    profile_id: Optional[str] = None,
    article_type: Optional[str] = None,
    quality_score: Optional[int] = None,
    quality_reason: Optional[str] = None,
) -> dict:
    """局部更新文章：只改传入字段（可用来改正文、标记已发布、登记发布链接、写质检分数）。"""
    body = _compact(
        title=title, content=content, tags=_json_arg(tags), article_state=article_state,
        summary=summary, publish_url=publish_url, query_id=query_id, profile_id=profile_id,
        article_type=article_type, quality_score=quality_score, quality_reason=quality_reason,
    )
    return _request("PUT", f"/articles/{article_id}", body=body)


@mcp.tool()
def answerbit_article_delete(article_id: str) -> dict:
    """删除文章（仅本人或超级管理员可删，删除前请与用户确认）。"""
    return _request("DELETE", f"/articles/{article_id}")


# --------------------------------------------------------------------------
# 回答记录
# --------------------------------------------------------------------------
@mcp.tool()
def answerbit_record_list(
    brand_id: str = "",
    platform: str = "",
    prompt_id: str = "",
    start: str = "",
    end: str = "",
    owner: str = "",
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """分页查询大模型回答记录（正文/分享链接/信源/标题/平台）。start/end 为 YYYY-MM-DD，end 含当日。"""
    params = {"page": page, "page_size": page_size}
    for k, v in (("brand_id", brand_id), ("platform", platform), ("prompt_id", prompt_id),
                 ("start", start), ("end", end), ("owner", owner)):
        if v:
            params[k] = v
    return _request("GET", "/records", params=params)


@mcp.tool()
def answerbit_record_get(answer_id: str) -> dict:
    """按 ID 读取一条回答记录（完整正文、引用信源，以及 positive_rate / accuracy_rate）。"""
    return _request("GET", f"/records/{answer_id}")


@mcp.tool()
def answerbit_record_import(
    prompt_id: str,
    answer_text: str,
    platform_code: str = "manual",
    citations: Optional[Any] = None,
    collected_at: str = "",
) -> dict:
    """把一条外部 AI 回答导入回答记录（归属当前令牌管理员）。

    与采集器一致，只写正文/分享链接/信源/标题/平台，不做品牌提及/情感/准确率打标。
    citations 传数组或 JSON 字符串：[{"domain":"","url":"","title":""}]；
    collected_at 可选，ISO 时间，如 2026-11-03T10:00:00。
    """
    body = {
        "prompt_id": prompt_id,
        "answer_text": answer_text,
        "platform_code": platform_code,
        "citations": _json_arg(citations) or [],
    }
    if collected_at:
        body["collected_at"] = collected_at
    return _request("POST", "/records/import", body=body)


@mcp.tool()
def answerbit_record_update(
    answer_id: str,
    answer_text: str = "",
    answer_html: str = "",
    platform_code: str = "",
    collected_at: str = "",
    prompt_id: str = "",
    citations: Optional[Any] = None,
    share_url: str = "",
    share_thumb: str = "",
    profile_id: str = "",
    login_state: str = "",
    region: str = "",
    proxy_id: str = "",
    model_version: str = "",
    surface: str = "",
    parser_version: str = "",
    positive_rate: Optional[float] = None,
    accuracy_rate: Optional[float] = None,
) -> dict:
    """更新一条回答记录：整条数据的所有字段均可操作，不按归属限制（改动前建议先 record_get 给用户确认）。

    - answer_text：传新正文（只更新正文，不重新打标）；
    - citations：传数组即整体替换引用信源 [{"domain":"","url":"","title":""}]，不传保持不变；
    - platform_code / collected_at（ISO 时间，如 2026-11-03T10:00:00）/ prompt_id：可选修改，
      prompt 只能迁移到同品牌下的其他提问；
    - share_url / share_thumb：补填或修改分享链接与分享页截图地址；补填 share_url 后
      如需重新截图生成缩略图，再调用 answerbit_record_share_shot；
    - answer_html / profile_id / login_state / region / proxy_id / model_version：
      回答 HTML、浏览器 profile、登录态、采集地区、出口代理、模型版本等通道元数据，均可直接补填；
    - surface：采集通道标识，只允许 api / browser / demo / mcp（传空串 = 历史数据/清空）；
    - parser_version：解析器版本（如 "1"）。
    - positive_rate：正面情况百分率，范围 0~100；accuracy_rate：准确百分率，范围 0~100。
      两者存为 DOUBLE，NULL 表示未判定。
    只传需要修改的字段，其余留空即不动。返回更新后的完整记录。
    """
    body = {}
    if answer_text:
        body["answer_text"] = answer_text
    if answer_html:
        body["answer_html"] = answer_html
    if platform_code:
        body["platform_code"] = platform_code
    if collected_at:
        body["collected_at"] = collected_at
    if prompt_id:
        body["prompt_id"] = prompt_id
    if citations is not None:
        body["citations"] = _json_arg(citations) or []
    for _k in ("share_url", "share_thumb", "profile_id", "login_state",
               "region", "proxy_id", "model_version", "surface", "parser_version"):
        _v = locals()[_k]
        if _v:
            body[_k] = _v
    if positive_rate is not None:
        body["positive_rate"] = positive_rate
    if accuracy_rate is not None:
        body["accuracy_rate"] = accuracy_rate
    if not body:
        raise ValueError("没有要修改的字段：至少传 answer_text / share_url 等任一要改的字段")
    return _request("PUT", f"/records/{answer_id}", body=body)


@mcp.tool()
def answerbit_record_judgement_update(answer_id: str, judgement: Any) -> dict:
    """原子写入一条回答的 AI 判定结果和完整依据。

    judgement 支持 JSON 对象或 JSON 字符串，推荐字段：
    - mention_rate: 0 或 1
    - rank: 品牌在 AI 回答中的展示排名；0 表示未入榜
    - positive_rate / accuracy_rate: 0~100 的百分率；accuracy_rate 可为 null
    - positive_reason: 正面情况判定理由
    - negative_quotes: 负面信息原话数组
    - accuracy_reason: 准确判定理由
    - inaccurate_items: [{"quote":"不准确原话","reason":"错误原因"}]
    """
    data = _json_arg(judgement)
    if not isinstance(data, dict):
        raise ValueError("judgement 必须是 JSON 对象或 JSON 字符串")
    return _request("PUT", f"/records/{answer_id}/judgement", body={"judgement": data})


@mcp.tool()
def answerbit_record_delete(answer_id: str) -> dict:
    """删除一条回答记录（有回答记录权限的令牌即可操作；删除前必须与用户确认）。

    会一并删除该回答的引用信源与商品卡快照。
    属高风险操作：先向用户说明影响范围并取得明确确认后再调用。"""
    return _request("DELETE", f"/records/{answer_id}")


@mcp.tool()
def answerbit_record_share_shot(answer_id: str) -> dict:
    """为分享链接回答重新生成整页截图（约 10~25 秒，接口同步阻塞，客户端超时请设 ≥60 秒）。

    - 有回答记录权限的令牌即可操作，不按归属限制；记录没有分享链接时返回 400；
    - 分享页打不开/被拦截时返回 502，已有截图与 share_thumb 保持不变；
    - 不要在批量循环里无脑调用：一次只传一条 answer_id；
    - 成功后返回 share_thumb（后台地址）与 image_url（可用 MCP 令牌 Bearer 头 GET 的图片地址）。"""
    return _request("POST", f"/records/{answer_id}/share-shot")


@mcp.tool()
def answerbit_record_share_collect(
    answer_id: str = "",
    prompt_id: str = "",
    share_url: str = "",
    platform_code: str = "",
) -> dict:
    """从公开分享链接采集问答正文、信源并截分享页整页图。

    模式一：传 answer_id，处理后台已创建的分享记录。
      - 只传 answer_id：使用记录已有分享链接；没有时立即终止，不新建、不修改、不截图；
      - 同时传 answer_id + share_url：用传入的新链接采集，成功后自动修正记录的
        分享链接和平台；新链接无效返回 422，采集失败不修改原记录；
      - 可附带 prompt_id，确认并修正该记录归属的真实提问。
      - 返回 share_url_updated / previous_share_url 标识是否发生链接修正。
    模式二：传 prompt_id + share_url，新建回答记录。
      - 相同品牌和分享链接已存在时，自动更新已有记录，避免重复。
    分享页成功提取正文后会标记 is_complete=true；信源收集全部可识别链接，不使用普通采集的 3 条上限。
    自动展开“共参考 N 篇资料 / N 篇来源”折叠来源，优先从页面 XHR/fetch 接口 JSON
    提取信源，DOM 兜底，并解析千问中转链接里的真实目标地址。
    返回 citation_status：complete / partial / empty / extract_failed；
    页面声明有来源但提取为 0 时 citation_status=extract_failed 并附 citation_warning，
    不再静默当作普通成功，调用方应检查该字段。
    信源按增量升级：新提取数量大于已入库数量时才整体替换，否则保留原列表。
    只自动生成分享页整页截图；问答对话长图仍由用户在后台手动生成。
    一次调用可能耗时 10~30 秒，客户端超时建议 ≥60 秒。
    """
    body = {}
    for key, value in (
        ("answer_id", answer_id), ("prompt_id", prompt_id),
        ("share_url", share_url), ("platform_code", platform_code),
    ):
        if value:
            body[key] = value
    if not body.get("answer_id") and not body.get("share_url"):
        raise ValueError("answer_id 和 share_url 至少提供一个")
    return _request("POST", "/records/share-collect", body=body)


# --------------------------------------------------------------------------
# 采集规则（只读查看，MCP 无修改权限）
# --------------------------------------------------------------------------
@mcp.tool()
def answerbit_collect_rule_get(admin_id: str = "") -> dict:
    """查看采集规则（只读，MCP 无修改权限）。

    分配采集：问答正文、分享链接、信源。
    AI采集 / 单条AI抓取：问答正文为主；接口返回分享链接或信源时一并采集。
    MCP分享链接采集：从分享页提取问答和可用信源，并额外保存分享页整页截图。
    问答对话长图不自动生成，由用户按需手动一键生成。
    标题与平台是所有记录的结构字段。
    旧的每管理员采集参数、当天跳过开关、自定义备注已全部删除；admin_id 仅保留兼容，忽略。
    """
    return _request("GET", "/collect-rules")


# --------------------------------------------------------------------------
# AI判定（指标口径 / 达标标准，按品牌 + 管理员隔离）
# --------------------------------------------------------------------------
@mcp.tool()
def answerbit_metric_def_list(
    brand_id: str,
    admin_id: int = 0,
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """分页查看后台「AI判定」里的指标定义与达标标准（普通令牌只看自己那套）。"""
    params = {"brand_id": brand_id, "page": page, "page_size": page_size}
    if admin_id:
        params["admin_id"] = admin_id
    return _request("GET", "/metric-defs", params=params)


@mcp.tool()
def answerbit_metric_def_get(def_id: str) -> dict:
    """按 ID 查看一条「AI判定」指标定义。"""
    return _request("GET", f"/metric-defs/{def_id}")


@mcp.tool()
def answerbit_metric_def_create(
    brand_id: str,
    name: str,
    definition: str = "",
    target: str = "",
    sort_order: int = 0,
    admin_id: int = 0,
) -> dict:
    """新增一条「AI判定」指标定义；默认归属当前令牌管理员，仅超管可为他人新增。"""
    body = {
        "brand_id": brand_id,
        "name": name,
        "definition": definition,
        "target": target,
        "sort_order": sort_order,
    }
    if admin_id:
        body["admin_id"] = admin_id
    return _request("POST", "/metric-defs", body=body)


@mcp.tool()
def answerbit_metric_def_update(
    def_id: str,
    name: Optional[str] = None,
    definition: Optional[str] = None,
    target: Optional[str] = None,
    sort_order: Optional[int] = None,
) -> dict:
    """修改一条「AI判定」指标定义，只传要改的字段。"""
    body = _compact(
        name=name,
        definition=definition,
        target=target,
        sort_order=sort_order,
    )
    if not body:
        raise ValueError("没有要修改的字段")
    return _request("PUT", f"/metric-defs/{def_id}", body=body)


@mcp.tool()
def answerbit_metric_def_delete(def_id: str) -> dict:
    """删除一条「AI判定」指标定义（删除前请与用户确认）。"""
    return _request("DELETE", f"/metric-defs/{def_id}")


# --------------------------------------------------------------------------
# 商品卡 / 商品GEO（提问分组 → 商品卡 → 商品 → 店铺）
# --------------------------------------------------------------------------
@mcp.tool()
def answerbit_product_card_list(
    brand_id: str = "",
    prompt_id: str = "",
    group_id: str = "",
    answer_id: str = "",
    platform: str = "",
    card_type: str = "",
    q: str = "",
    start: str = "",
    end: str = "",
    owner: str = "",
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """分页查询 AI 回答里的商品卡快照（本品牌卡 / 竞品卡）。

    card_type: own（本品牌）/ competitor（竞品）；
    q 模糊匹配商品名、卡上品牌名、店铺名；start/end 为 YYYY-MM-DD（按卡片时间）；
    owner=mine 只看当前令牌管理员写入的卡片，none 看历史未归属。
    """
    params = {"page": page, "page_size": page_size}
    for k, v in (("brand_id", brand_id), ("prompt_id", prompt_id), ("group_id", group_id),
                 ("answer_id", answer_id), ("platform", platform), ("card_type", card_type),
                 ("q", q), ("start", start), ("end", end), ("owner", owner)):
        if v:
            params[k] = v
    return _request("GET", "/product-cards", params=params)


@mcp.tool()
def answerbit_product_card_get(card_id: str) -> dict:
    """按 ID 读取一张商品卡，附所属提问、分组与对应回答记录摘要。"""
    return _request("GET", f"/product-cards/{card_id}")


@mcp.tool()
def answerbit_product_card_stats(brand_id: str, start: str = "", end: str = "", top: int = 20) -> dict:
    """商品卡层统计（商品 GEO 漏斗）：分组分布、本品牌/竞品占比、商品榜、竞品榜、店铺榜。

    口径提示：商品卡是快照，exposure = 该卡覆盖的提问数。
    回答运行层（runs_* / answer_runs）：按窗口内 answer_records 逐条判定是否挂卡，
    输出 runs_without_card / no_card_rate（即「不含商品卡」），需商品卡挂了 answer_id。
    summary 里的卡片质量口径：priced_count（有价卡）、avg_price（均价）、
    coupon_count（带促销/券的卡）、image_count（有主图的卡）、product_count（去重商品数）、
    stored_count（带店铺 ID 的卡）——用来判断采到的卡能不能复用成商品实体。
    start/end 为 YYYY-MM-DD；top 控制各榜单返回条数（1~100，默认 20）。
    """
    params = {"brand_id": brand_id, "top": top}
    if start:
        params["start"] = start
    if end:
        params["end"] = end
    return _request("GET", "/product-cards/stats", params=params)


@mcp.tool()
def answerbit_product_card_create(
    brand_id: str,
    product_name: str,
    card_type: str = "own",
    brand_name: str = "",
    shop_name: str = "",
    price: float = 0,
    position: int = 1,
    exposure_count: int = 0,
    platform_code: str = "doubao",
    prompt_id: str = "",
    answer_id: str = "",
    pid: str = "",
    sku_id: str = "",
    shop_id: str = "",
    image_url: str = "",
    price_label: str = "",
    sales_text: str = "",
    promo_tags: str = "",
    shop_label: str = "",
    coupon_text: str = "",
) -> dict:
    """新建一张商品卡（归属当前令牌管理员）。

    card_type: own（本品牌）/ competitor（竞品）；
    传 prompt_id 或 answer_id 会自动归位到提问分组；shop_name 会参与店铺层曝光聚合。
    平台原始字段（强烈建议从卡片里原样带过来，否则后续无法跨会话追踪同一商品）：
      pid=平台商品 ID、sku_id、shop_id、image_url=主图、price_label=券后价/原价、
      sales_text=已售3万+、promo_tags=促销标签（多个用、连接）、shop_label=官方正品、
      coupon_text=券卡信息。
    """
    body = {
        "brand_id": brand_id,
        "product_name": product_name,
        "card_type": card_type,
        "brand_name": brand_name,
        "shop_name": shop_name,
        "price": price,
        "position": position,
        "exposure_count": exposure_count,
        "platform_code": platform_code,
        "prompt_id": prompt_id,
        "answer_id": answer_id,
        "pid": pid,
        "sku_id": sku_id,
        "shop_id": shop_id,
        "image_url": image_url,
        "price_label": price_label,
        "sales_text": sales_text,
        "promo_tags": promo_tags,
        "shop_label": shop_label,
        "coupon_text": coupon_text,
    }
    return _request("POST", "/product-cards", body=body)


@mcp.tool()
def answerbit_product_card_update(
    card_id: str,
    product_name: Optional[str] = None,
    card_type: Optional[str] = None,
    brand_name: Optional[str] = None,
    shop_name: Optional[str] = None,
    price: Optional[float] = None,
    position: Optional[int] = None,
    exposure_count: Optional[int] = None,
    platform_code: Optional[str] = None,
    prompt_id: Optional[str] = None,
    answer_id: Optional[str] = None,
    pid: Optional[str] = None,
    sku_id: Optional[str] = None,
    shop_id: Optional[str] = None,
    image_url: Optional[str] = None,
    price_label: Optional[str] = None,
    sales_text: Optional[str] = None,
    promo_tags: Optional[str] = None,
    shop_label: Optional[str] = None,
    coupon_text: Optional[str] = None,
) -> dict:
    """局部更新商品卡：只改传入字段；card_type 仅 own/competitor。"""
    body = _compact(
        product_name=product_name, card_type=card_type, brand_name=brand_name,
        shop_name=shop_name, price=price, position=position,
        exposure_count=exposure_count, platform_code=platform_code,
        prompt_id=prompt_id, answer_id=answer_id,
        pid=pid, sku_id=sku_id, shop_id=shop_id, image_url=image_url,
        price_label=price_label, sales_text=sales_text, promo_tags=promo_tags,
        shop_label=shop_label, coupon_text=coupon_text,
    )
    return _request("PUT", f"/product-cards/{card_id}", body=body)


@mcp.tool()
def answerbit_product_card_delete(card_id: str) -> dict:
    """删除商品卡（仅本人或超级管理员；删除前请与用户确认）。"""
    return _request("DELETE", f"/product-cards/{card_id}")


@mcp.tool()
def answerbit_product_card_import(
    brand_id: str,
    cards: Any,
    platform_code: str = "doubao",
    prompt_id: str = "",
    answer_id: str = "",
    replace: bool = False,
) -> dict:
    """批量导入商品卡（1~100 张），用于把一条 AI 回答里识别到的商品卡落库。

    cards 为数组或 JSON 字符串，每项：
      {"product_name":"必填","brand_name":"","shop_name":"","price":0,
       "position":1,"card_type":"own|competitor","exposure_count":1,
       "pid":"平台商品ID","sku_id":"","shop_id":"","image_url":"",
       "price_label":"券后价/原价","sales_text":"已售3万+",
       "promo_tags":"满250减42、券·满300减40","shop_label":"官方正品",
       "sku_detail":"颜色/规格","coupon_text":"豆包惊喜补贴券42元满250可用",
       "widget":"render_ecom_card_widget"}
    去重口径：**有 pid 时按 平台+pid**，否则按 平台+商品名+卡上品牌名+店铺名，重复则覆盖更新；
    replace=True 表示先清掉该回答（或该提问）下的旧卡再整体替换。
    导入后会自动归属到提问分组、刷新店铺层曝光。
    """
    body = {
        "brand_id": brand_id,
        "cards": _json_arg(cards) or [],
        "platform_code": platform_code,
        "prompt_id": prompt_id,
        "answer_id": answer_id,
        "replace": bool(replace),
    }
    return _request("POST", "/product-cards/import", body=body)


@mcp.tool()
def answerbit_verification_get(brand_id: str, admin_id: int = 0) -> dict:
    """读取核验标准（生文评分标准，满分 100 目标 90+）。按「品牌 + 管理员」一人一套：
    默认读当前令牌管理员自己那套；超管令牌可传 admin_id 查看别人的。

    返回 verification_standard 全文、字数、admin_name、updated_at。
    brand_id 用 answerbit_meta 的品牌列表获取。
    """
    params = {"brand_id": brand_id}
    if admin_id:
        params["admin_id"] = admin_id
    return _request("GET", "/verification", params=params)


@mcp.tool()
def answerbit_verification_update(brand_id: str, content: str, admin_id: int = 0) -> dict:
    """保存核验标准。按「品牌 + 管理员」一人一套：只能写当前令牌管理员自己那条，
    不影响其他管理员的标准；超管令牌可传 admin_id 查看别人的，但不能代改（会 403）。

    content 为核验标准全文（覆盖式保存，不是追加）；建议先 verification_get 拿到现文再改。
    保存后后台 AI 生文按「执行人」自己那套标准执行。
    """
    params = {"brand_id": brand_id}
    if admin_id:
        params["admin_id"] = admin_id
    return _request("PUT", "/verification", params=params, body={"content": content})


@mcp.tool()
def answerbit_verification_owners(brand_id: str) -> dict:
    """（仅超管令牌）查看该品牌下每个管理员的核验标准填写情况：字数、最后更新时间。"""
    return _request("GET", "/verification/owners", params={"brand_id": brand_id})


@mcp.tool()
def answerbit_article_format_get(brand_id: str, admin_id: int = 0) -> dict:
    """读取参考格式（文章交付格式底线）。按「品牌 + 管理员」一人一套：
    默认读当前令牌管理员自己那套；超管令牌可传 admin_id 查看别人的。
    """
    params = {"brand_id": brand_id}
    if admin_id:
        params["admin_id"] = admin_id
    return _request("GET", "/article-format", params=params)


@mcp.tool()
def answerbit_article_format_update(brand_id: str, content: str, admin_id: int = 0) -> dict:
    """保存参考格式。按「品牌 + 管理员」一人一套：只能写当前令牌管理员自己那条，
    不影响其他管理员；超管令牌可传 admin_id 查看别人的，但不能代改（会 403）。

    content 为参考格式全文（覆盖式保存，不是追加）；建议先 article_format_get 拿到现文再改。
    """
    params = {"brand_id": brand_id}
    if admin_id:
        params["admin_id"] = admin_id
    return _request("PUT", "/article-format", params=params, body={"content": content})


@mcp.tool()
def answerbit_article_format_owners(brand_id: str) -> dict:
    """（仅超管令牌）查看该品牌下每个管理员的参考格式填写情况：字数、最后更新时间。"""
    return _request("GET", "/article-format/owners", params={"brand_id": brand_id})


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------
def _selftest() -> int:
    print(f"BASE_URL = {BASE_URL}")
    print(f"TOKEN    = {TOKEN[:10] + '…' if TOKEN else '(未配置)'}")
    try:
        info = answerbit_ping()
        print("ping OK:", json.dumps(info, ensure_ascii=False, indent=2))
        meta = answerbit_meta()
        print("brands:", [(b["id"], b["name"]) for b in meta.get("brands", [])])
        return 0
    except Exception as exc:  # noqa: BLE001
        print("selftest FAILED:", exc)
        return 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    mcp.run()
